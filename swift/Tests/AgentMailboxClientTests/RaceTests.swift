import Foundation
import XCTest
@testable import AgentMailboxClient

/// Counts calls per route for the hooks.
final class RouteCounter: @unchecked Sendable {
    private let counts = Locked([String: Int]())

    func bump(_ route: String) -> Int {
        counts.withLock { c in
            c[route, default: 0] += 1
            return c[route]!
        }
    }

    func count(_ route: String) -> Int {
        counts.withLock { $0[route] ?? 0 }
    }
}

final class RaceTests: FakeCase {
    /// `count` messages to robot, all fetched before (seen) and unread.
    func fillFetched(_ count: Int) throws -> [String] {
        var sent: [String] = []
        for index in 0..<count {
            sent.append(try send(index % 2 == 0 ? "lead@owner" : "one@owner", "robot", "m\(index)"))
        }
        try fake.markSeen()
        return sent
    }

    func testAnAckBeforeAWaitConnectsStillDrainsAtOnce() async throws {
        let sent = try fillFetched(101)
        try fake.set("hold", 5)
        let counter = RouteCounter()
        let connecting = Event()
        let go = Event()
        var hooks = Hooks()
        hooks.before = { route in
            if route == "wait" && counter.bump(route) == 2 {  // the wait after the newest became unreachable
                connecting.set()
                _ = await go.wait(seconds: 5)
            }
        }
        let mailbox = try await box(hooks: hooks)
        let consumer = try consume(mailbox)
        let reached = await connecting.wait(seconds: 5)
        XCTAssertTrue(reached)
        XCTAssertEqual(mailbox.unreachable, Unreachable(count: 1, highestID: sent[100]))
        try await mailbox.ack([sent[0]])
        go.set()
        let started = Date()
        let newest = await until(4) { consumer.ids.contains(sent[100]) }
        XCTAssertTrue(newest)
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
    }

    func testAnAckAfterTheDrainAndBeforeTheWaitIsSettledStillDrains() async throws {
        let sent = try fillFetched(101)  // the read returns 1..100; 101 stays hidden behind them
        let inside = Event()
        let go = Event()
        var hooks = Hooks()
        hooks.afterWait = {
            inside.set()
            _ = await go.wait(seconds: 5)  // the drain after the wait has read; not settled yet
        }
        let mailbox = try await box(hooks: hooks)
        let consumer = try consume(mailbox)
        let reached = await inside.wait(seconds: 5)
        XCTAssertTrue(reached)
        let first = await until { consumer.ids.count == 100 }
        XCTAssertTrue(first)
        XCTAssertEqual(consumer.ids, Array(sent[..<100]))
        try await mailbox.ack(Array(sent[..<100]))
        go.set()
        let newest = await until(3) { consumer.ids.contains(sent[100]) }
        XCTAssertTrue(newest)
    }

    func testAnAckDuringAReadAfterACompleteDrainStillDrains() async throws {
        let sent = try fillFetched(100)
        let counter = RouteCounter()
        let reading = Event()
        let goRead = Event()
        let answered = Event()
        let goOn = Event()
        var hooks = Hooks()
        hooks.before = { route in
            if route == "read" && counter.bump(route) == 2 {  // the read after the wait for the new message
                reading.set()
                _ = await goRead.wait(seconds: 5)
            }
        }
        hooks.after = { route in
            if route == "read" && counter.count(route) == 2 && !answered.isSet {
                answered.set()
                _ = await goOn.wait(seconds: 5)
            }
        }
        let mailbox = try await box(hooks: hooks)
        let consumer = try consume(mailbox)
        let all = await until { consumer.ids == sent }  // the first drain read everything
        XCTAssertTrue(all)
        let newest = try send("one@owner", "robot", "newest")
        let reached = await reading.wait(seconds: 5)
        XCTAssertTrue(reached)
        try fake.markSeen()  // fetched before, so it sorts after 1..100
        goRead.set()
        let gotAnswer = await answered.wait(seconds: 5)  // the server answered 1..100 with one remaining
        XCTAssertTrue(gotAnswer)
        try await mailbox.ack(sent)  // lands before the client handles that answer
        goOn.set()
        let arrived = await until(3) { consumer.ids.contains(newest) }
        XCTAssertTrue(arrived)
    }

    func testEndingTheIterationEarlyLeavesOnlyConsumedIDsUnacked() async throws {
        var sent: [String] = []
        for index in 0..<3 {
            sent.append(try send("lead@owner", "robot", "m\(index)"))
        }
        let mailbox = try await box()
        let sequence = try mailbox.messages(session: "robot")
        var iterator = sequence.makeAsyncIterator()
        let first = try await iterator.next()
        XCTAssertEqual(first?.id, sent[0])
        let queued = await until { mailbox.core.withLock { $0.queued.count == 2 } }
        XCTAssertTrue(queued)
        mailbox.close()
        let after = try await iterator.next()
        XCTAssertNil(after)
        XCTAssertEqual(mailbox.unacked(), [sent[0]])
    }

    func testStoppingWithABacklogGivesItBackToTheNextLoop() async throws {
        var sent: [String] = []
        for index in 0..<3 {
            sent.append(try send("lead@owner", "robot", "m\(index)"))
        }
        let mailbox = try await box()
        let release = Event()
        let consumer = try consume(mailbox, handle: { _ in
            _ = await release.wait(seconds: 10)
        })
        let blocked = await until { consumer.ids.count == 1 && mailbox.core.withLock { $0.queued.count == 2 } }
        XCTAssertTrue(blocked)
        consumer.task.cancel()
        release.set()
        let ended = await until { consumer.isFinished }
        XCTAssertTrue(ended)
        XCTAssertEqual(consumer.ids, [sent[0]])
        XCTAssertEqual(mailbox.unacked(), [sent[0]])
        let again = try consume(mailbox)
        let rest = await until { again.ids == Array(sent[1...]) }
        XCTAssertTrue(rest, "\(again.ids)")
    }

    func testTwoConcurrentMessagesCallsGiveOneLoop() async throws {
        let mailbox = try await box()
        let outcomes = Collected<Bool>()
        let holders = Collected<Messages>()
        await withTaskGroup(of: Void.self) { group in
            for _ in 0..<8 {
                group.addTask {
                    do {
                        holders.append(try mailbox.messages(session: "robot"))
                        outcomes.append(true)
                    } catch {
                        outcomes.append(false)
                    }
                }
            }
        }
        XCTAssertEqual(outcomes.all.filter { $0 }.count, 1)
        mailbox.close()
    }
}

final class WakeTests: FakeCase {
    func testRetryNowEndsADeadHeldWaitAndMailArrivesPromptly() async throws {
        try fake.set("stall_wait", true)  // the wait never answers, like one cut by sleep
        var timing = fastTiming()
        timing.waitTimeout = 30
        let mailbox = try await box(timing: timing)
        let states = Collected<ConnectionState>()
        let consumer = try consume(mailbox, onState: { states.append($0) })
        let stalled = try await until { try self.fake.command("stalled") as? Bool == true }
        XCTAssertTrue(stalled)
        let sent = try send("lead@owner", "robot", "while asleep")
        mailbox.retryNow()
        let started = Date()
        let arrived = await until(3) { consumer.ids == [sent] }
        XCTAssertTrue(arrived)
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
        XCTAssertEqual(states.all, [.ok])
        XCTAssertNil(consumer.error)
    }

    func testRetryNowEndsABackoffAndResetsIt() async throws {
        var timing = fastTiming()
        timing.offlineBase = 30
        timing.offlineCap = 30
        let backoffs = Collected<Int>()
        var hooks = Hooks()
        hooks.random = { 1 }  // every backoff is the full 30 s
        hooks.backoff = { _, failures, _, _ in backoffs.append(failures) }
        let mailbox = try await box(timing: timing, hooks: hooks)
        let states = Collected<ConnectionState>()
        let consumer = try consume(mailbox, onState: { states.append($0) })
        let waiting = try await until { try self.fake.waiters() >= 1 }
        XCTAssertTrue(waiting)
        try fake.set("drop_wait", 1)
        let backingOff = await until { backoffs.all == [1] }
        XCTAssertTrue(backingOff)
        let sent = try send("lead@owner", "robot", "while backing off")
        mailbox.retryNow()
        let started = Date()
        let arrived = await until(3) { consumer.ids == [sent] }
        XCTAssertTrue(arrived)
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
        let ok = await until { states.all == [.ok, .offline, .ok] }
        XCTAssertTrue(ok, "\(states.all)")
        try fake.set("drop_wait", 1)  // the backoff starts again from the first step
        let next = await until { backoffs.all.count == 2 }
        XCTAssertTrue(next)
        XCTAssertEqual(backoffs.all, [1, 1])
    }

    func testARetryNowBetweenAReadAndItsDeliveryDoesNotEndALaterBackoff() async throws {
        var timing = fastTiming()
        timing.offlineBase = 30
        timing.offlineCap = 30
        let backoffs = Collected<Int>()
        let target = Locked<Mailbox?>(nil)
        let counter = RouteCounter()
        var hooks = Hooks()
        hooks.random = { 1 }  // every backoff is the full 30 s
        hooks.backoff = { _, failures, _, _ in backoffs.append(failures) }
        hooks.after = { route in
            // After the first read answered and before its messages are delivered: no request
            // is tracked, so the retry can end nothing until the loop's next wait.
            if route == "read" && counter.bump(route) == 1 {
                target.withLock { $0 }?.retryNow()
            }
        }
        let mailbox = try await box(timing: timing, hooks: hooks)
        target.withLock { $0 = mailbox }
        let consumer = try consume(mailbox)
        let waiting = try await until { try self.fake.waiters() >= 1 }
        XCTAssertTrue(waiting)
        let sent = try send("lead@owner", "robot", "the wait completes and takes the retry")
        let arrived = await until { consumer.ids == [sent] }
        XCTAssertTrue(arrived)
        let waitingAgain = try await until { try self.fake.waiters() >= 1 }
        XCTAssertTrue(waitingAgain)
        let reads = try fake.calls("read")
        try fake.set("drop_wait", 1)
        let backingOff = await until { backoffs.all == [1] }
        XCTAssertTrue(backingOff, "\(backoffs.all)")
        // The backoff is 30 s: no read may follow it now, and no second failure.
        let ended = await until(1) { (try? self.fake.calls("read")) != reads || backoffs.all.count > 1 }
        XCTAssertFalse(ended, "the old retryNow ended this backoff: \(backoffs.all)")
        XCTAssertEqual(backoffs.all, [1])
    }

    func testTheLoopNoticesASleepByItselfAndReconnects() async throws {
        try fake.set("stall_wait", true)
        let slept = Locked(0.0)
        var timing = fastTiming()
        timing.waitTimeout = 30
        timing.wakeCheck = 0.05
        var hooks = Hooks()
        hooks.continuousNow = { Date().timeIntervalSinceReferenceDate + slept.withLock { $0 } }
        hooks.suspendingNow = { Date().timeIntervalSinceReferenceDate }
        let mailbox = try await box(timing: timing, hooks: hooks)
        let consumer = try consume(mailbox)
        let stalled = try await until { try self.fake.command("stalled") as? Bool == true }
        XCTAssertTrue(stalled)
        let sent = try send("lead@owner", "robot", "while asleep")
        try await Task.sleep(nanoseconds: 300_000_000)
        XCTAssertEqual(consumer.ids, [])  // no wake, no mail: the wait is dead
        slept.withLock { $0 += 600 }  // ten minutes asleep, seen by the clock that counts sleep
        let started = Date()
        let arrived = await until(3) { consumer.ids == [sent] }
        XCTAssertTrue(arrived)
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
    }
}

final class SecretTests: FakeCase {
    func testTokenCodeAndTextAreAbsentFromLogsAndErrors() async throws {
        let lines = Collected<String>()
        var hooks = Hooks()
        hooks.log = { _, line in lines.append(line) }
        let code = try fake.code("robot@owner")
        let credentials = try await redeem(url: fake.url, code: code, kind: "robot")
        let texts = ["the secret plan 42", "second secret 43"]
        var errors: [Error] = []
        do {
            _ = try await redeem(url: fake.url, code: code, kind: "robot")
        } catch {
            errors.append(error)
        }
        let mailbox = try await box(credentials: credentials, hooks: hooks)
        let states = Collected<ConnectionState>()
        let consumer = try consume(mailbox, onState: { states.append($0) })
        _ = try send("lead@owner", "robot", texts[0])
        let got = await until { consumer.ids.count == 1 }
        XCTAssertTrue(got)
        for (to, text) in [(["nobody"], texts[1]), (["one"], String(repeating: "x", count: 20000))] {
            do {
                _ = try await mailbox.send(to: to, text: text)
            } catch {
                errors.append(error)
            }
        }
        try fake.set("drop_wait", 3)
        let offline = await until { states.all.contains(.offline) }
        XCTAssertTrue(offline)
        try await mailbox.ack(consumer.ids)
        try fake.command("revoke", ["token": credentials.token])
        let ended = await until(3) { consumer.isFinished }
        XCTAssertTrue(ended)
        guard let error = consumer.error else {
            return XCTFail("the loop ended without an error")
        }
        errors.append(error)
        var output = lines.all.joined(separator: "\n")
        output += errors.map { "\($0)\(String(reflecting: $0))\($0.localizedDescription)" }.joined()
        output += String(describing: credentials) + String(reflecting: credentials)
        output += consumer.messages.all.map { "\($0)\(String(reflecting: $0))" }.joined()
        XCTAssertGreaterThan(errors.count, 3)
        XCTAssertTrue(lines.all.contains { $0.hasPrefix("delivering") })
        for secret in [credentials.token, code] + texts {
            XCTAssertFalse(output.contains(secret), secret)
        }
    }

    func testInfoLogsNameNoSenderAndDebugLogsNameTheSender() async throws {
        let lines = Collected<(LogLevel, String)>()
        var hooks = Hooks()
        hooks.log = { level, line in lines.append((level, line)) }
        let mailbox = try await box(hooks: hooks)
        let consumer = try consume(mailbox)
        let sent = try send("lead@owner", "robot", "a private note")
        let got = await until { consumer.ids == [sent] }
        XCTAssertTrue(got)
        try await mailbox.ack(consumer.ids)
        mailbox.close()
        let info = lines.all.filter { $0.0 >= .info }.map(\.1)
        let debug = lines.all.filter { $0.0 < .info }.map(\.1)
        XCTAssertTrue(info.contains("delivering \(sent)"))
        for line in info {
            XCTAssertFalse(line.contains("lead"), line)
            XCTAssertFalse(line.contains("private note"), line)
        }
        XCTAssertTrue(debug.contains { $0.contains("lead@owner") })
        for line in debug {
            XCTAssertFalse(line.contains("private note"), line)
        }
    }
}

/// close() sets `closed` first and reaches the inbox later. These tests stop it in between, by
/// setting `closed` alone, and check that no message is handed on from that point.
final class InboxTests: XCTestCase {
    let id = "0000000000000001"

    func parts() throws -> (Mailbox, Inbox, Message) {
        let credentials = try Credentials(url: URL(string: "http://127.0.0.1:9")!, address: "robot@owner", token: "t")
        let mailbox = try Mailbox(credentials: credentials)
        let message = try Message(json: ["id": id, "from": "lead@owner", "text": "t"])
        _ = mailbox.core.withLock { $0.queued.insert(id) }  // as the drain does before it delivers
        return (mailbox, Inbox(mailbox: mailbox), message)
    }

    func testADeliveryToAWaitingConsumerAfterCloseBeganIsNotHandedOn() async throws {
        let (mailbox, inbox, message) = try parts()
        let task = Task { try await inbox.next() }
        let waiting = await until { inbox.isWaiting }
        XCTAssertTrue(waiting)
        mailbox.core.withLock { $0.closed = true }
        inbox.deliver(message)
        let got = try await task.value
        XCTAssertNil(got)
        XCTAssertEqual(mailbox.unacked(), [])
        XCTAssertFalse(mailbox.core.withLock { $0.queued.contains(id) })
    }

    func testAQueuedMessageIsNotHandedOnAfterCloseBegan() async throws {
        let (mailbox, inbox, message) = try parts()
        inbox.deliver(message)  // nobody waits: it is queued
        mailbox.core.withLock { $0.closed = true }
        let got = try await inbox.next()
        XCTAssertNil(got)
        XCTAssertEqual(mailbox.unacked(), [])
        XCTAssertFalse(mailbox.core.withLock { $0.queued.contains(id) })
    }
}
