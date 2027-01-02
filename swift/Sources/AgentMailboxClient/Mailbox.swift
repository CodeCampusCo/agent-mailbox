import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

let maxTextBytes = 16 * 1024
let maxRecipients = 20
let ackChunkBytes = 64 * 1024  // ids per mark_read body; the server refuses bodies over 128 KiB

/// Seams for the tests. The public initializer uses the defaults.
struct Hooks: Sendable {
    var random: @Sendable () -> Double = { Double.random(in: 0..<1) }
    /// Seconds on a clock that counts sleep, and on one that does not; their gap grows while
    /// the machine sleeps.
    var continuousNow: @Sendable () -> Double
    var suspendingNow: @Sendable () -> Double
    /// Runs before and after each request, with its route. `before` may throw in its place.
    var before: (@Sendable (String) async throws -> Void)?
    var after: (@Sendable (String) async -> Void)?
    /// Runs after the drain that follows a wait with pending ids, before it is settled.
    var afterWait: (@Sendable () async -> Void)?
    /// Sees each receive-loop backoff: its state, failure count, bound and delay.
    var backoff: (@Sendable (ConnectionState, Int, Double, Double) -> Void)?
    var log: (@Sendable (LogLevel, String) -> Void)?

    init() {
        let continuous = ContinuousClock.now
        let suspending = SuspendingClock.now
        continuousNow = { seconds(ContinuousClock.now - continuous) }
        suspendingNow = { seconds(SuspendingClock.now - suspending) }
    }
}

func seconds(_ duration: Duration) -> Double {
    let parts = duration.components
    return Double(parts.seconds) + Double(parts.attoseconds) / 1e18
}

/// The parts of one receive loop that other tasks reach: its inbox and its backoff's wake-up.
final class Run: Sendable {
    let id: Int
    let inbox: Inbox
    let session: String
    let onWithdrawn: (@Sendable (String) async throws -> Void)?
    let onSwitch: (@Sendable (SwitchState) -> Void)?
    let kick = Event()

    init(id: Int, inbox: Inbox, session: String, onWithdrawn: (@Sendable (String) async throws -> Void)?,
         onSwitch: (@Sendable (SwitchState) -> Void)?) {
        self.id = id
        self.inbox = inbox
        self.session = session
        self.onWithdrawn = onWithdrawn
        self.onSwitch = onSwitch
    }
}

struct RunState {
    let run: Run
    var stopped = false
    var interrupted = false  // a drain was asked for: a wait about to start must not
    var wake = false  // a drain was asked for since the last one
    var retry = false  // retryNow(): the next failure does not count and the backoff restarts
    // Run.kick is set only with `retry` (or on stop) and cleared only with it, by takeRetry().
    var tracked: RequestHandle?
    var joined = false
    var rejoin = false
    var switches: SwitchState?  // what onSwitch was last told
    var readOff = false  // the last read found the mailbox switched off, so it says nothing of unread mail
}

struct Core {
    var closed = false
    var delivered: Set<String> = []  // handed on, not acked
    var queued: Set<String> = []  // fetched and queued for the consumer, not handed on yet
    var acked: Set<String> = []  // acked ids a read may still return; pruned by a complete read
    var hidden: Set<String> = []
    var incomplete = false  // the last drain left unread mail it could not fetch
    var acks = 0  // acks so far, so a drain can tell that one landed during its read
    var unreachable: Unreachable?
    var setOpens = 0  // setOpen calls so far, so the loop can tell that one ended since it asked
    var current: RunState?
    var runs = 0
    var featuresSupported = false
    var featureGeneration = 0
    var withdrawalsSupported = false
    var withdrawalWarningAt = -Double.infinity
    var activity: ActivitySetting?
}

enum LoopSignal: Error {
    case stopped
    case interrupted
}

/// The client for one address. Safe to use from any task or thread.
///
/// Mail stays unread until you `ack` it, by id, at any later time. Delivery is at least once:
/// a new process hands on again everything not acked, with `seenBefore` true.
public final class Mailbox: Sendable {
    /// The client's version.
    public static let version = "0.5.0"

    public let credentials: Credentials
    public let kind: String
    public let displayName: String?
    public let timing: Timing
    let hooks: Hooks
    let transport: Transport
    let core = Locked(Core())
    let activityGate = ActivityGate()
    let closing = Event()  // set by close(): ends the backoff of a send or ack at once

    public var address: String {
        credentials.address
    }

    /// `kind` and `displayName` go to the server when the receive loop joins. Throws `invalid`
    /// for a bad `timing`.
    public convenience init(credentials: Credentials, kind: String = "custom", displayName: String? = nil,
                            timing: Timing = Timing()) throws {
        try self.init(credentials: credentials, kind: kind, displayName: displayName, timing: timing, hooks: Hooks())
    }

    init(credentials: Credentials, kind: String, displayName: String?, timing: Timing, hooks: Hooks) throws {
        try timing.validate()
        if kind.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            throw MailboxError(.invalid, "kind must be a nonblank label")
        }
        self.credentials = credentials
        self.kind = kind
        self.displayName = displayName
        self.timing = timing
        self.hooks = hooks
        self.transport = Transport(origin: credentials.url)
    }

    deinit {
        close()
    }

    func log(_ level: LogLevel, _ line: String) {
        emit(level, line, sink: hooks.log)
    }

    // MARK: Calls

    func checkOpen() throws {
        if core.withLock({ $0.closed }) {
            throw MailboxError.closed
        }
    }

    func call(_ method: String, _ route: String, body: [String: Any]? = nil, query: [URLQueryItem] = [],
              timeout: Double? = nil, track: Tracker? = nil, secrets: [String] = []) async throws -> [String: Any] {
        try checkOpen()
        let data = try body.map(jsonBody)
        try await hooks.before?(route)
        let request = Request(method: method, route: route, token: credentials.token, body: data, query: query,
                              timeout: timeout ?? timing.requestTimeout, secrets: [credentials.token] + secrets)
        let result: [String: Any]
        do {
            result = try await transport.call(request, track: track)
        } catch {
            await hooks.after?(route)
            throw error
        }
        await hooks.after?(route)
        return result
    }

    /// Retries Offline up to `timing.sendAttempts` attempts. close() ends a backoff with
    /// `closed`; cancelling the calling task ends it with CancellationError.
    func retrying<T>(_ attempt: () async throws -> T) async throws -> T {
        try checkOpen()
        var failures = 0
        while true {
            do {
                return try await attempt()
            } catch let error as MailboxError where error.kind == .offline {
                try checkOpen()
                try Task.checkCancellation()
                failures += 1
                if failures >= timing.sendAttempts {
                    throw error
                }
                _ = await closing.wait(seconds: timing.offlineDelay(failures, random: hooks.random()))
                try checkOpen()
                try Task.checkCancellation()
            }
        }
    }

    /// `POST /api/send` to 1 to 20 addresses (`name` or `name@handle`). Retries Offline with the
    /// same client ID, so a retried send arrives once. An error carries `clientID`: pass it back to
    /// retry once more. Pass your own `clientID`, kept across restarts, if a send must survive one.
    public func send(to recipients: [String], text: String, clientID: String? = nil) async throws -> SendResult {
        try await send(to: recipients, text: text, clientID: clientID, urgency: nil)
    }

    /// Sends with optional urgency and the ID of the message this answers.
    public func send(to recipients: [String], text: String, clientID: String? = nil,
                     urgency: Urgency? = nil, re: String? = nil) async throws -> SendResult {
        try await send(to: recipients, text: text, clientID: clientID, urgency: urgency, re: re, confirmation: nil)
    }

    /// Repeats the original send with its confirmation and the same client ID.
    public func send(to recipients: [String], text: String, clientID: String? = nil,
                     urgency: Urgency? = nil, re: String? = nil,
                     confirmation: SendConfirmation?) async throws -> SendResult {
        try validateDraft(to: recipients, text: text, action: "send")
        if confirmation != nil && clientID == nil {
            throw MailboxError(.invalid, "a confirmed send requires the original clientID")
        }
        let clientID = clientID ?? UUID().uuidString.lowercased()
        try validateSendFields(clientID: clientID, urgency: urgency, re: re)
        var body: [String: Any] = ["to": recipients, "text": text, "client_id": clientID]
        body["confirmation"] = confirmation?.json
        body["urgency"] = urgency?.rawValue
        body["re"] = re
        do {
            let result = try await retrying { () async throws -> SendResult in
                if urgency != nil || re != nil {
                    try await requireFeatures()
                }
                let answer = try await call("POST", "send", body: body,
                                            secrets: confirmation.map { [$0.signature] } ?? [])
                guard let id = answer["id"] as? String, let recipients = answer["recipients"] as? [Any] else {
                    throw MailboxError(.offline, "could not read the mailbox server's answer to a send")
                }
                let checkID = answer["check_id"] as? String
                return SendResult(id: id, recipients: try recipients.map { try Presence(json: $0) },
                                  check: CheckOutcome(json: answer["check"]),
                                  checkID: checkID.flatMap { $0.isEmpty ? nil : $0 })
            }
            log(.info, "sent \(result.id)")
            return result
        } catch var error as ConfirmationError {
            error.clientID = clientID
            throw error
        } catch var error as MailboxError {
            error.clientID = clientID
            throw error
        }
    }

    /// Checks a draft once. This request can be cancelled and has no effect on delivery.
    public func check(to: [String], text: String, re: String? = nil) async throws -> CheckResult {
        try Task.checkCancellation()
        try validateDraft(to: to, text: text, action: "check")
        if let re, !isMessageID(re) {
            throw MailboxError(.invalid, "Invalid message id")
        }
        var body: [String: Any] = ["to": to, "text": text]
        body["re"] = re
        let answer = try await call("POST", "check", body: body)
        try Task.checkCancellation()
        if answer["check"] is NSNull {
            return CheckResult(check: nil, checkID: nil)
        }
        guard let check = CheckOutcome(json: answer["check"]),
              let checkID = answer["check_id"] as? String, !checkID.isEmpty else {
            throw MailboxError.unreadable
        }
        return CheckResult(check: check, checkID: checkID)
    }

    /// `GET /api/list`: the caller and their owner's other agents, and the caller's unread count.
    public func list() async throws -> Directory {
        let answer = try await call("GET", "list")
        guard let agents = answer["agents"] as? [Any], let unread = jsonInt(answer["unread"]) else {
            throw MailboxError.unreadable
        }
        return Directory(agents: try agents.map { value in
            guard let item = value as? [String: Any] else {
                throw MailboxError.unreadable
            }
            return Agent(presence: try Presence(json: item), displayName: item["display_name"] as? String,
                         kind: item["kind"] as? String, card: item["card"] as? String,
                         activity: item["activity"] as? String, mail: MailState(json: item["mail"]))
        }, unread: unread, switches: SwitchState(json: answer))
    }

    /// `POST /api/read` once. Marks nothing read. Beside a running receive loop this is rarely
    /// what you want: the loop reads for you.
    public func read(limit: Int = 100) async throws -> ReadResult {
        let answer = try await call("POST", "read", body: ["limit": limit])
        return try parseRead(answer)
    }

    func parseRead(_ answer: [String: Any]) throws -> ReadResult {
        guard let batch = answer["messages"] as? [Any], let remaining = jsonInt(answer["remaining"]) else {
            throw MailboxError.unreadable
        }
        return ReadResult(messages: try batch.map { try Message(json: $0) }, remaining: remaining,
                          mail: MailState(json: answer["mail"]))
    }

    /// `POST /api/mark_read` for these ids, at any later time, also after a restart. A long list
    /// goes in chunks below the server's body limit. Retries Offline. Returns how many deliveries
    /// were newly marked.
    @discardableResult
    public func ack(_ ids: [String]) async throws -> Int {
        var seen = Set<String>()
        let unique = ids.filter { seen.insert($0).inserted }
        var marked = 0
        var blocked = false
        defer {
            if blocked {
                requestDrain()
            }
        }
        for chunk in ackChunks(unique) {
            let answer = try await retrying { () async throws -> Int in
                let answer = try await call("POST", "mark_read", body: ["ids": chunk])
                guard let count = jsonInt(answer["marked"]) else {
                    throw MailboxError.unreadable
                }
                return count
            }
            core.withLock { c in
                c.acked.formUnion(chunk)
                c.delivered.subtract(chunk)
                c.acks += 1
                blocked = blocked || !c.hidden.isEmpty || c.incomplete
            }
            log(.info, "acked \(chunk.count) ids")
            marked += answer
        }
        return marked
    }

    /// Ids handed on in this process and not yet acked.
    public func unacked() -> [String] {
        core.withLock { $0.delivered.sorted() }
    }

    /// Newer mail that cannot be fetched until some fetched mail is acked, or nil.
    public var unreachable: Unreachable? {
        core.withLock { $0.unreachable }
    }

    /// Stops the receive loop and ends every request under way, from any thread, at once. Final:
    /// after it no request leaves, and every call that would make one throws `closed`. It does
    /// not suspend, so cancelling the caller cannot cut it short.
    public func close() {
        let current = core.withLock { c -> RunState? in
            c.closed = true
            c.current?.stopped = true
            return c.current
        }
        transport.close()
        closing.set()
        current?.tracked?.cancel()
        current?.run.kick.set()
        current?.run.inbox.cancel()
    }

    /// Ends a backoff or a held wait that may be dead and reconnects at once, with the backoff
    /// reset. Call it on the system's wake notification; the loop also notices a sleep by itself.
    public func retryNow() {
        let current = core.withLock { c -> RunState? in
            guard c.current?.stopped == false else {
                return nil
            }
            c.current?.retry = true
            c.current?.interrupted = true
            c.current?.run.kick.set()  // under the lock, so takeRetry() clears it with the retry
            return c.current
        }
        guard let current else {
            return
        }
        log(.info, "retrying now")
        current.tracked?.cancel()
    }
}

/// A JSON integer as an Int, or nil. A number written with a fraction or an exponent, such as
/// 1.0, is not an integer, as in the Python client. true and false count as 1 and 0 there too.
func jsonInt(_ value: Any?) -> Int? {
    guard let number = value as? NSNumber else {
        return nil
    }
    let type = String(cString: number.objCType)
    if type == "d" || type == "f" {
        return nil
    }
    return value as? Int
}

/// Splits ids into lists whose mark_read body stays near ackChunkBytes. Always at least one list.
func ackChunks(_ ids: [String]) -> [[String]] {
    var chunks: [[String]] = []
    var chunk: [String] = []
    var size = 0
    for id in ids {
        // The id as a JSON array element: its encoded bytes, less the brackets, plus a comma.
        let length = ((try? JSONSerialization.data(withJSONObject: [id]).count) ?? 6 * id.utf8.count + 4) - 1
        if !chunk.isEmpty && size + length > ackChunkBytes {
            chunks.append(chunk)
            chunk = []
            size = 0
        }
        chunk.append(id)
        size += length
    }
    chunks.append(chunk)
    return chunks
}

func validateDraft(to recipients: [String], text: String, action: String) throws {
    if !(1...maxRecipients).contains(recipients.count) {
        throw MailboxError(.invalid, "\(action) to 1 to \(maxRecipients) addresses")
    }
    for address in recipients
    where address.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || address.filter({ $0 == "@" }).count > 1 {
        throw MailboxError(.invalid, "each recipient is a name or name@handle")
    }
    if text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
        throw MailboxError(.invalid, "the text must be nonblank")
    }
    if text.utf8.count > maxTextBytes {
        throw MailboxError(.invalid, "the text is over \(maxTextBytes) UTF-8 bytes")
    }
}

func validateSendFields(clientID: String, urgency: Urgency?, re: String?) throws {
    if clientID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || clientID.utf16.count > 256 {
        throw MailboxError(.invalid, "clientID must be nonblank and at most 256 UTF-16 code units")
    }
    if let urgency, urgency != .normal && urgency != .urgent {
        throw MailboxError(.invalid, "urgency must be urgent or normal")
    }
    if let re, !isMessageID(re) {
        throw MailboxError(.invalid, "Invalid message id")
    }
}
