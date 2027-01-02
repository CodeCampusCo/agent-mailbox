import Foundation
import CoreFoundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// The messages of a receive loop, as an AsyncSequence. Iterate it from one task.
///
/// The loop runs from the moment `messages(session:onState:)` returns. It stops when the
/// iteration ends early (break, or cancelling the task that iterates), when this value and its
/// iterator are gone, or on `close()`. `revoked`, `inUse` and other errors that end the loop are
/// thrown from the iteration.
public struct Messages: AsyncSequence, Sendable {
    public typealias Element = Message

    let receiver: Receiver

    public func makeAsyncIterator() -> Iterator {
        Iterator(receiver: receiver)
    }

    public struct Iterator: AsyncIteratorProtocol, Sendable {
        let receiver: Receiver

        public mutating func next() async throws -> Message? {
            try await receiver.next()
        }
    }
}

/// Owned by a Messages value and its iterators: when the last of them goes, the loop stops.
final class Receiver: Sendable {
    let mailbox: Mailbox
    let run: Run

    init(mailbox: Mailbox, run: Run) {
        self.mailbox = mailbox
        self.run = run
    }

    deinit {
        mailbox.stop(run)
    }

    func next() async throws -> Message? {
        try await withTaskCancellationHandler {
            while let item = try await run.inbox.next() {
                switch item {
                case .message(let message):
                    return message
                case .withdrawn(let id):
                    await applyWithdrawal(id)
                }
            }
            return nil
        } onCancel: {
            mailbox.stop(run)
        }
    }

    private func applyWithdrawal(_ id: String) async {
        defer { run.inbox.releaseWithdrawal(id) }
        guard !mailbox.isStopped(run), let callback = run.onWithdrawn else { return }
        do {
            try await callback(id)
        } catch {
            mailbox.log(.error, "onWithdrawn failed for \(id)")
            return
        }
        if !mailbox.isStopped(run) && !Task.isCancelled {
            await mailbox.confirmWithdrawal(id, run: run)
        }
    }
}

enum InboxItem: Sendable {
    case message(Message)
    case withdrawn(String)

    var message: Message? {
        if case .message(let message) = self { return message }
        return nil
    }
}

/// Messages the loop fetched, queued for the consumer. A message counts as handed on only when
/// `next()` returns it. Lock order: the inbox lock, then the Mailbox's core lock, never the reverse.
final class Inbox: @unchecked Sendable {
    private let lock = NSLock()
    private var buffer: [InboxItem] = []
    private var withdrawals: Set<String> = []
    private var waiter: CheckedContinuation<InboxItem?, Error>?
    private var ended = false  // the loop ended: what is queued is still handed on, then `failure`
    private var cancelled = false  // the consumer stopped or close() ran: nothing more is handed on
    private var failure: MailboxError?
    private unowned let mailbox: Mailbox

    init(mailbox: Mailbox) {
        self.mailbox = mailbox
    }

    func deliver(_ message: Message) {
        lock.lock()
        if cancelled || ended {
            lock.unlock()
            mailbox.notHanded([message])
            return
        }
        if let waiter {
            self.waiter = nil
            // Under the inbox lock, so cancel() cannot pass between the check and the hand-on.
            if mailbox.handingOn(message) {
                lock.unlock()
                waiter.resume(returning: .message(message))
                return
            }
            let left = cancelLocked()  // close() ran and has not reached cancel() yet: end as it will
            lock.unlock()
            mailbox.notHanded([message] + left)
            waiter.resume(returning: nil)
            return
        }
        buffer.append(.message(message))
        lock.unlock()
    }

    /// Marks the inbox cancelled and returns what was queued. Call with the lock held.
    private func cancelLocked() -> [Message] {
        cancelled = true
        let left = buffer.compactMap(\.message)
        withdrawals.removeAll()
        buffer = []
        failure = nil
        return left
    }

    /// Whether the consumer waits in `next()`, for the tests.
    var isWaiting: Bool {
        lock.lock()
        defer { lock.unlock() }
        return waiter != nil
    }

    /// The loop ended, with an error or not.
    func end(_ error: MailboxError?) {
        lock.lock()
        if ended || cancelled {
            lock.unlock()
            return
        }
        ended = true
        failure = error
        let waiter = buffer.isEmpty ? self.waiter : nil
        if waiter != nil {
            self.waiter = nil
            failure = nil
        }
        lock.unlock()
        if let waiter {
            if let error {
                waiter.resume(throwing: error)
            } else {
                waiter.resume(returning: nil)
            }
        }
    }

    /// The consumer stopped or close() ran: give back what is queued and end the iteration.
    func cancel() {
        lock.lock()
        if cancelled {
            lock.unlock()
            return
        }
        let left = cancelLocked()
        let waiter = self.waiter
        self.waiter = nil
        lock.unlock()
        mailbox.notHanded(left)
        waiter?.resume(returning: nil)
    }

    func offerWithdrawals(_ ids: [String]) {
        lock.lock()
        guard !cancelled && !ended else {
            lock.unlock()
            return
        }
        let idsSet = Set(ids)
        buffer.removeAll { $0.message.map { idsSet.contains($0.id) } ?? false }
        mailbox.core.withLock { c in
            c.queued.subtract(idsSet)
            c.hidden.subtract(idsSet)
        }
        for id in ids where withdrawals.insert(id).inserted {
            buffer.append(.withdrawn(id))
        }
        let waiter = buffer.isEmpty ? nil : self.waiter
        let item = waiter.map { _ in buffer.removeFirst() }
        if waiter != nil {
            self.waiter = nil
        }
        lock.unlock()
        waiter?.resume(returning: item)
    }

    func releaseWithdrawal(_ id: String) {
        lock.lock()
        withdrawals.remove(id)
        lock.unlock()
    }

    func next() async throws -> InboxItem? {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<InboxItem?, Error>) in
            lock.lock()
            if !cancelled && !buffer.isEmpty {
                let item = buffer[0]
                // Under the inbox lock, so cancel() cannot pass between the check and the hand-on.
                if item.message.map(mailbox.handingOn) ?? true {
                    buffer.removeFirst()
                    lock.unlock()
                    continuation.resume(returning: item)
                    return
                }
                let left = cancelLocked()  // close() ran and has not reached cancel() yet
                lock.unlock()
                mailbox.notHanded(left)
                continuation.resume(returning: nil)
                return
            }
            if cancelled || ended {
                let error = failure
                failure = nil
                lock.unlock()
                if let error {
                    continuation.resume(throwing: error)
                } else {
                    continuation.resume(returning: nil)
                }
                return
            }
            if waiter != nil {
                lock.unlock()
                continuation.resume(throwing: MailboxError(.invalid, "iterate the messages from one task at a time"))
                return
            }
            waiter = continuation
            lock.unlock()
        }
    }
}

extension Mailbox {
    /// Starts the receive loop and returns its messages.
    ///
    /// `session` is a fixed key, one per install (1 to 128 characters from A-Z a-z 0-9 _ -), so
    /// a restart rejoins its own lease at once. The client never forces a join: another receiver
    /// holding the address ends the loop with `inUse`. `onState` is called on the loop's own task
    /// with each change to ok, offline or updating. One loop per Mailbox at a time.
    public func messages(session: String,
                         onState: (@Sendable (ConnectionState) -> Void)? = nil) throws -> Messages {
        try messages(session: session, onState: onState, onWithdrawn: nil)
    }

    /// Opts in to withdrawal notices when a callback is supplied. The callback runs during
    /// iteration, after the consumer asks for another message. Throw to leave a notice owed.
    public func messages(session: String, onState: (@Sendable (ConnectionState) -> Void)? = nil,
                         onWithdrawn: (@Sendable (String) async throws -> Void)?) throws -> Messages {
        try messages(session: session, onState: onState, onWithdrawn: onWithdrawn, onSwitch: nil)
    }

    /// Also tells the mailbox's switches: `onSwitch` is called on the loop's own task at the start,
    /// on each change and after each `setOpen(_:)`. An older server has no switches, and it is never called.
    public func messages(session: String, onState: (@Sendable (ConnectionState) -> Void)? = nil,
                         onWithdrawn: (@Sendable (String) async throws -> Void)? = nil,
                         onSwitch: (@Sendable (SwitchState) -> Void)?) throws -> Messages {
        let scalars = session.unicodeScalars
        let allowed = (1...128).contains(scalars.count) && scalars.allSatisfy {
            ("A"..."Z").contains($0) || ("a"..."z").contains($0) || ("0"..."9").contains($0) || $0 == "_" || $0 == "-"
        }
        if !allowed {
            throw MailboxError(.invalid, "session is 1 to 128 characters from A-Z a-z 0-9 _ -")
        }
        let run = try core.withLock { c -> Run in
            if c.closed {
                throw MailboxError.closed
            }
            if c.current?.stopped == false {
                throw MailboxError(.invalid, "this Mailbox already has a receive loop")
            }
            c.runs += 1
            let run = Run(id: c.runs, inbox: Inbox(mailbox: self), session: session, onWithdrawn: onWithdrawn,
                          onSwitch: onSwitch)
            c.withdrawalsSupported = false
            c.current = RunState(run: run)
            return run
        }
        Task.detached { [self] in
            await self.receive(run, onState: onState)
        }
        return Messages(receiver: Receiver(mailbox: self, run: run))
    }

    /// Stops this run's loop without waiting; what is queued goes back.
    func stop(_ run: Run) {
        let tracked = core.withLock { c -> RequestHandle? in
            guard c.current?.run === run else {
                return nil
            }
            c.current?.stopped = true
            return c.current?.tracked
        }
        tracked?.cancel()
        run.kick.set()
        run.inbox.cancel()
    }

    func isStopped(_ run: Run) -> Bool {
        core.withLock { c in
            c.closed || c.current?.run !== run || c.current?.stopped != false
        }
    }

    /// Record `message` as handed on, just before the consumer gets it, unless close() ran: then
    /// it returns false and records nothing. The inbox calls it with its own lock held.
    func handingOn(_ message: Message) -> Bool {
        core.withLock { c in
            if c.closed {
                return false
            }
            c.queued.remove(message.id)
            if !c.acked.contains(message.id) {
                c.delivered.insert(message.id)
            }
            return true
        }
    }

    /// Forget messages queued that never reached the consumer, and ask a running loop to read
    /// them again: it skipped them while they were queued.
    func notHanded(_ messages: [Message]) {
        if messages.isEmpty {
            return
        }
        let ids = Set(messages.map(\.id))
        core.withLock { c in
            c.queued.subtract(ids)
            c.delivered.subtract(ids)
        }
        requestDrain()
    }

    func requestDrain() {
        let tracked = core.withLock { c -> RequestHandle? in
            c.current?.interrupted = true
            c.current?.wake = true
            return c.current?.tracked
        }
        tracked?.cancel()
    }

    /// A Tracker for the loop's requests: it refuses a request once the run is stopped, and with
    /// `interruptible` (the wait) once a drain was asked for, in the same critical section that
    /// registers the request, so a drain request never misses it.
    func tracker(_ run: Run, interruptible: Bool) -> Tracker {
        { [core] handle in
            try core.withLock { c in
                guard let current = c.current, current.run === run, !current.stopped, !c.closed else {
                    if handle != nil {
                        throw LoopSignal.stopped
                    }
                    return
                }
                if handle != nil && interruptible && current.interrupted {
                    throw LoopSignal.interrupted
                }
                c.current?.tracked = handle
            }
        }
    }

    /// Consumes a retryNow() of this run, if there is one, and clears the kick that came with it,
    /// in one critical section with retryNow(), so a kick never outlives its retry: a later backoff
    /// is ended only by a later retryNow(). A stopped run keeps its kick, which ends its backoff.
    func takeRetry(_ run: Run) -> Bool {
        core.withLock { c in
            guard c.current?.run === run, let current = c.current, !current.stopped, !c.closed else {
                return false
            }
            c.current?.retry = false
            run.kick.clear()
            return current.retry
        }
    }

    private func takeWake(_ run: Run) -> Bool {
        core.withLock { c in c.current?.run === run && c.current?.wake == true }
    }

    private func wasReadOff(_ run: Run) -> Bool {
        core.withLock { c in c.current?.run === run && c.current?.readOff == true }
    }

    private func needsActivityRejoin(_ run: Run, leaseAt: Double) -> Bool {
        let expired = hooks.continuousNow() - leaseAt >= 60
        return core.withLock { c in
            c.current?.run === run && c.activity != nil && (c.current?.rejoin == true || expired)
        }
    }

    private func join(_ run: Run) async throws {
        await activityGate.acquire()
        do {
            let track = tracker(run, interruptible: false)
            core.withLock { c in
                if c.current?.run === run {
                    c.current?.rejoin = false
                    c.current?.joined = false
                }
            }
            var body: [String: Any] = ["session": run.session, "kind": kind]
            if let displayName {
                body["display_name"] = displayName
            }
            _ = try await call("POST", "join", body: body, track: track)
            if let activity = core.withLock({ $0.activity }) {
                do {
                    try await postActivity(activity, session: run.session, track: track)
                } catch let error as MailboxError where error.kind == .unsupported {
                    log(.warning, "could not restore mailbox activity on this server")
                }
            }
            core.withLock { c in
                if c.current?.run === run {
                    c.current?.joined = true
                }
            }
        } catch {
            await activityGate.release()
            throw error
        }
        await activityGate.release()
    }

    /// Tells `onSwitch` what `answer` says, unless a `setOpen(_:)` ended since it was asked for:
    /// `setOpens` is the count from before the request.
    func reportSwitches(_ answer: [String: Any], run: Run, setOpens: Int) async throws {
        guard let onSwitch = run.onSwitch, let mail = MailState(json: answer["mail"]) else { return }
        var state = SwitchState(json: answer)
        if state == nil {  // a read has no `closed`, and only `paused` leaves it open
            if mail == .open || mail == .closed {
                state = SwitchState(mail: mail, closed: mail == .closed)
            } else {
                state = SwitchState(json: try await call("GET", "list", track: tracker(run, interruptible: false)))
            }
        }
        guard let state else { return }
        let changed = core.withLock { c -> Bool in
            guard !c.closed, c.current?.run === run, c.current?.stopped == false,
                  c.setOpens == setOpens, c.current?.switches != state else { return false }
            c.current?.switches = state
            return true
        }
        if changed {
            let known = [.open, .paused, .closed].contains(state.mail)
            log(.info, "mailbox switches: mail \(known ? state.mail.rawValue : "unknown"), closed \(state.closed)")
            onSwitch(state)
        }
    }

    private func offerWithdrawals(_ answer: [String: Any], run: Run) throws -> Set<String> {
        guard run.onWithdrawn != nil, !isStopped(run) else { return [] }
        guard let value = answer["withdrawn"] else {
            let now = hooks.continuousNow()
            let shouldWarn = core.withLock { c in
                guard c.current?.run === run else { return false }
                c.withdrawalsSupported = false
                guard now - c.withdrawalWarningAt >= 60 else { return false }
                c.withdrawalWarningAt = now
                return true
            }
            if shouldWarn {
                log(.warning, "opted-in mailbox answer missing withdrawn notices")
            }
            return []
        }
        guard let notices = value as? [[String: Any]] else {
            throw MailboxError.unreadable
        }
        let ids = try notices.map { notice in
            guard let id = notice["id"] as? String, isMessageID(id) else {
                throw MailboxError.unreadable
            }
            return id
        }
        core.withLock { c in
            if c.current?.run === run {
                c.withdrawalsSupported = true
            }
        }
        if !ids.isEmpty {
            run.inbox.offerWithdrawals(ids)
            updateUnreachable()
        }
        return Set(ids)
    }

    func confirmWithdrawal(_ id: String, run: Run) async {
        do {
            try await retrying {
                if isStopped(run) { throw LoopSignal.stopped }
                let answer = try await call("POST", "mark_read", body: ["withdrawn": [id]])
                guard ["marked", "confirmed"].allSatisfy({ key in
                    guard let number = answer[key] as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
                          let count = jsonInt(number) else { return false }
                    return count >= 0
                }) else {
                    throw MailboxError.unreadable
                }
            }
        } catch {
            log(.warning, "could not confirm withdrawal \(id)")
            return
        }
        guard core.withLock({ $0.delivered.contains(id) }) else {
            requestDrain()
            return
        }
        do {
            try await ack([id])
        } catch {
            log(.warning, "could not ack withdrawn message \(id)")
            _ = core.withLock { $0.delivered.remove(id) }
            requestDrain()
        }
    }

    func receive(_ run: Run, onState: (@Sendable (ConnectionState) -> Void)?) async {
        let watcher = Task.detached { [weak self, timing, hooks] in
            var continuous = hooks.continuousNow()
            var suspending = hooks.suspendingNow()
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(timing.wakeCheck))
                let nowContinuous = hooks.continuousNow()
                let nowSuspending = hooks.suspendingNow()
                let slept = (nowContinuous - continuous) - (nowSuspending - suspending)
                continuous = nowContinuous
                suspending = nowSuspending
                if slept > max(2, timing.wakeCheck) && !Task.isCancelled {
                    self?.log(.info, "the machine slept for about \(Int(slept)) s; reconnecting")
                    self?.retryNow()
                }
            }
        }
        defer { watcher.cancel() }

        var state: ConnectionState?
        var failures = 0
        var degraded = false  // a failure was reported and no wait has completed since
        var cursor = firstID
        var joined = false
        var leaseAt = 0.0
        var needDrain = true

        func report(_ new: ConnectionState) throws {
            if isStopped(run) {
                throw LoopSignal.stopped
            }
            if new != state {
                state = new
                log(.info, "mailbox state \(new.rawValue)")
                onState?(new)
            }
        }

        var failure: MailboxError?
        do {
            while !isStopped(run) {
                do {
                    if needsActivityRejoin(run, leaseAt: leaseAt) {
                        joined = false
                    }
                    if !joined {
                        leaseAt = hooks.continuousNow()
                        try await join(run)
                        joined = true
                        if !degraded {
                            try report(.ok)
                        }
                    }
                    if needDrain || takeWake(run) {
                        core.withLock { c in
                            if c.current?.run === run {
                                c.current?.interrupted = false
                                c.current?.wake = false
                            }
                        }
                        let (highest, _, _) = try await drain(run)
                        cursor = max(cursor, highest)
                        needDrain = false
                        if !degraded {  // after a failure only a completed wait says ok
                            try report(.ok)
                        }
                    }
                    if takeWake(run) || needsActivityRejoin(run, leaseAt: leaseAt) {
                        continue
                    }
                    let started = hooks.continuousNow()
                    let (pending, mail) = try await wait(run, cursor: cursor)
                    leaseAt = started
                    // Only a wait that completes resets the backoff and reports ok. A drain can
                    // pass where a proxy cuts every long poll, so it must not reset either one.
                    try report(.ok)
                    failures = 0
                    degraded = false
                    _ = takeRetry(run)
                    if !pending.isEmpty || (wasReadOff(run) && mail == .open) {
                        let (highest, seen, complete) = try await drain(run)
                        await hooks.afterWait?()
                        if !wasReadOff(run) {
                            afterWait(pending, seen: seen, complete: complete)
                            cursor = max(cursor, highest, pending.last ?? firstID)
                        }
                    }
                } catch LoopSignal.interrupted {
                    needDrain = true
                } catch let error as MailboxError
                            where error.kind == .offline || error.kind == .updating
                            || (error.kind == .refused && [408, 429].contains(error.status ?? 0)) {
                    if isStopped(run) {
                        break
                    }
                    needDrain = true
                    let interrupted = core.withLock { c -> Bool in
                        let interrupted = c.current?.run === run && c.current?.interrupted == true
                        if interrupted {
                            c.current?.interrupted = false
                        }
                        return interrupted
                    }
                    let retry = takeRetry(run)
                    if retry || !interrupted || error.kind != .offline {
                        if core.withLock({ $0.activity != nil }) {
                            joined = false
                        }
                    }
                    if retry {
                        failures = 0
                        continue
                    }
                    if interrupted && error.kind == .offline {
                        continue
                    }
                    failures += 1
                    degraded = true
                    let delay: Double
                    let bound: Double
                    if error.kind == .updating {
                        try report(.updating)
                        delay = timing.updatingDelay(failures, random: hooks.random())
                        bound = delay
                        hooks.backoff?(.updating, failures, bound, delay)
                    } else {
                        try report(.offline)
                        bound = timing.offlineBound(failures)
                        delay = timing.offlineDelay(failures, random: hooks.random())
                        hooks.backoff?(.offline, failures, bound, delay)
                    }
                    log(.info, "retrying in \(String(format: "%.1f", delay)) s")
                    if await run.kick.wait(seconds: delay) && takeRetry(run) {
                        failures = 0
                    }
                }
            }
        } catch LoopSignal.stopped {
        } catch let error as MailboxError {
            if !isStopped(run) {
                failure = error
                log(.error, "receive loop ended: \(error.kind.rawValue)")
            }
        } catch {
            if !isStopped(run) {
                failure = MailboxError(.offline, "the receive loop failed")
                log(.error, "receive loop failed")
            }
        }
        core.withLock { c in
            if c.current?.run === run {
                c.current = nil
            }
        }
        run.inbox.end(failure)
    }

    func wait(_ run: Run, cursor: String) async throws -> ([String], MailState?) {
        var query = [URLQueryItem(name: "session", value: run.session), URLQueryItem(name: "after", value: cursor),
                     URLQueryItem(name: "hold", value: timing.holdText)]
        if run.onWithdrawn != nil {
            query.append(URLQueryItem(name: "withdrawals", value: "1"))
        }
        let setOpens = core.withLock { $0.setOpens }
        let answer = try await call("GET", "wait", query: query, timeout: timing.waitTimeout,
                                    track: tracker(run, interruptible: true))
        guard let pending = answer["pending"] as? [Any] else {
            throw MailboxError.unreadable
        }
        var ids: [String] = []
        for item in pending {
            guard let id = (item as? [String: Any])?["id"] as? String, isMessageID(id) else {
                throw MailboxError.unreadable
            }
            ids.append(id)
        }
        let withdrawn = try offerWithdrawals(answer, run: run)
        try await reportSwitches(answer, run: run, setOpens: setOpens)
        return (ids.filter { !withdrawn.contains($0) }.sorted(), MailState(json: answer["mail"]))
    }

    /// Reads until a batch holds nothing new and hands on each new message. Returns the highest
    /// id read, the ids read, and whether the last read left nothing unread.
    func drain(_ run: Run) async throws -> (String, Set<String>, Bool) {
        var highest = firstID
        var seen = Set<String>()
        var complete = false
        while !isStopped(run) {
            let (acks, setOpens) = core.withLock { ($0.acks, $0.setOpens) }
            var body: [String: Any] = ["limit": timing.readBatch]
            if run.onWithdrawn != nil {
                body["withdrawals"] = true
            }
            let answer = try await call("POST", "read", body: body,
                                        track: tracker(run, interruptible: false))
            let batch = try parseRead(answer)
            let withdrawn = try offerWithdrawals(answer, run: run)
            try await reportSwitches(answer, run: run, setOpens: setOpens)
            let off = batch.messages.isEmpty && batch.mail != nil && batch.mail != .open
            core.withLock { c in
                if c.current?.run === run {
                    c.current?.readOff = off
                }
            }
            if off {
                break
            }
            seen.formUnion(withdrawn)
            complete = batch.remaining == 0
            var fresh: [Message] = []
            core.withLock { c in
                for message in batch.messages where !withdrawn.contains(message.id) {
                    highest = max(highest, message.id)
                    seen.insert(message.id)
                    if !c.delivered.contains(message.id) && !c.queued.contains(message.id)
                        && !c.acked.contains(message.id) {
                        c.queued.insert(message.id)
                        fresh.append(message)
                    }
                }
                c.hidden.subtract(seen)
                c.incomplete = !complete
                if !complete && c.acks != acks {  // an ack may have made more mail readable
                    c.current?.wake = true
                }
                if complete {
                    c.hidden.removeAll()
                    c.acked.formIntersection(seen)
                }
            }
            for (index, message) in fresh.enumerated() {
                if isStopped(run) {
                    notHanded(Array(fresh[index...]))
                    throw LoopSignal.stopped
                }
                log(.info, "delivering \(message.id)")
                log(.debug, "message \(message.id) is from \(message.sender)")
                run.inbox.deliver(message)
            }
            if fresh.isEmpty || complete {
                break
            }
        }
        updateUnreachable()
        return (highest, seen, complete)
    }

    func afterWait(_ pending: [String], seen: Set<String>, complete: Bool) {
        core.withLock { c in
            if !complete {
                c.hidden.formUnion(Set(pending).subtracting(seen).subtracting(c.delivered).subtracting(c.queued)
                    .subtracting(c.acked))
            }
        }
        updateUnreachable()
    }

    func updateUnreachable() {
        let (changed, value) = core.withLock { c -> (Bool, Unreachable?) in
            let hidden = c.hidden.subtracting(c.delivered).subtracting(c.queued).subtracting(c.acked)
            c.hidden = hidden
            let value = hidden.max().map { Unreachable(count: hidden.count, highestID: $0) }
            let changed = value != c.unreachable
            c.unreachable = value
            return (changed, value)
        }
        if changed, let value {
            log(.warning, "\(value.count) newer messages up to \(value.highestID) cannot be fetched until some fetched mail is acked")
        }
    }
}
