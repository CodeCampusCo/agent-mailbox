import Foundation
import XCTest
@testable import AgentMailboxClient

final class ReceiveTests: FakeCase {
    func testMessagesDeliversOnceAndAckMarksRead() async throws {
        let mailbox = try await box()
        let consumer = try consume(mailbox)
        let waiting = try await until { try self.fake.waiters() >= 1 }
        XCTAssertTrue(waiting)
        let sent = try send("lead@owner", "robot", "hello")
        let got = await until { consumer.ids == [sent] }
        XCTAssertTrue(got)
        guard let message = consumer.messages.all.first else {
            return
        }
        XCTAssertEqual(message.sender, "lead@owner")
        XCTAssertEqual(message.to, ["robot@owner"])
        XCTAssertEqual(message.text, "hello")
        XCTAssertFalse(message.seenBefore)
        XCTAssertFalse(String(describing: message).contains("hello"))
        XCTAssertFalse(String(reflecting: message).contains("hello"))
        XCTAssertEqual(mailbox.unacked(), [sent])
        let marked = try await mailbox.ack([message.id])
        XCTAssertEqual(marked, 1)
        XCTAssertEqual(try fake.unread(), 0)
        XCTAssertEqual(mailbox.unacked(), [])
        let waits = try fake.calls("wait")
        let more = try await until { try self.fake.calls("wait") >= waits + 2 }
        XCTAssertTrue(more)
        XCTAssertEqual(consumer.ids, [sent])
    }

    func testSeveralBatchesSentWhileDownAllArrive() async throws {
        var sent: [String] = []
        for index in 0..<80 {
            sent.append(try send("lead@owner", "robot", "a\(index)"))
        }
        for index in 0..<80 {
            sent.append(try send("one@owner", "robot", "b\(index)"))
        }
        let mailbox = try await box()
        let consumer = try consume(mailbox)
        let all = await until(10) { consumer.ids.count == 160 }
        XCTAssertTrue(all)
        sent.append(try send("lead@owner", "robot", "late"))
        let late = await until { consumer.ids.count == 161 }
        XCTAssertTrue(late)
        XCTAssertEqual(consumer.ids.sorted(), sent)
        try await mailbox.ack(consumer.ids)
        XCTAssertEqual(try fake.unread(), 0)
    }

    func testAckByIDAfterARestart() async throws {
        let credentials = try await creds()
        var ids: [String] = []
        for index in 0..<3 {
            ids.append(try send("lead@owner", "robot", "m\(index)"))
        }
        let first = try await box(credentials: credentials)
        let consumer = try consume(first)
        let got = await until { consumer.ids.count == 3 }
        XCTAssertTrue(got)
        try await first.ack([ids[0]])
        first.close()
        let restarted = try await box(credentials: credentials)
        let again = try consume(restarted)
        let redelivered = await until { again.ids.count == 2 }
        XCTAssertTrue(redelivered)
        XCTAssertEqual(again.ids, Array(ids[1...]))
        XCTAssertTrue(again.messages.all.allSatisfy(\.seenBefore))
        let marked = try await restarted.ack(Array(ids[1...]))
        XCTAssertEqual(marked, 2)
        XCTAssertEqual(try fake.unread(), 0)
    }

    func testTheLeaseIsKeptWhileTheConsumerBlocksAndASecondReceiverGetsInUse() async throws {
        let credentials = try await creds()
        let release = Event()
        let started = Event()
        let mailbox = try await box(credentials: credentials)
        _ = try consume(mailbox, session: "robot-1", handle: { _ in
            started.set()
            _ = await release.wait(seconds: 20)
        })
        _ = try send("lead@owner", "robot", "slow")
        let blocked = await started.wait(seconds: 5)
        XCTAssertTrue(blocked)
        for _ in 0..<3 {  // 210 s of server time while the consumer blocks
            try fake.command("advance", ["seconds": 70])
            let waits = try fake.calls("wait")
            let renewed = try await until { try self.fake.calls("wait") >= waits + 2 }
            XCTAssertTrue(renewed)
        }
        let other = try await box()
        let second = try consume(other, session: "robot-2")
        let refused = await until { second.isFinished }
        XCTAssertTrue(refused)
        XCTAssertEqual((second.error as? MailboxError)?.kind, .inUse)
        XCTAssertEqual(try fake.command("forced_joins") as? Int, 0)
        release.set()
        mailbox.close()
        let restarted = try await box(credentials: credentials)
        let states = Collected<ConnectionState>()
        let again = try consume(restarted, session: "robot-1", onState: { states.append($0) })
        let ok = await until(2) { states.all == [.ok] }
        XCTAssertTrue(ok)
        XCTAssertNil(again.error)
    }

    func testCloseEndsAHeldWaitPromptly() async throws {
        try fake.set("hold", 30)
        let mailbox = try await box()
        let consumer = try consume(mailbox)
        let waiting = try await until { try self.fake.waiters() >= 1 }
        XCTAssertTrue(waiting)
        let started = Date()
        mailbox.close()
        let ended = await until(1) { consumer.isFinished }
        XCTAssertTrue(ended)
        XCTAssertLessThan(Date().timeIntervalSince(started), 1)
        XCTAssertNil(consumer.error)
    }

    func testCloseFromAnotherTaskEndsAStalledWait() async throws {
        try fake.set("stall_wait", true)
        let mailbox = try await box()
        let consumer = try consume(mailbox)
        let stalled = try await until { try self.fake.command("stalled") as? Bool == true }
        XCTAssertTrue(stalled)
        let started = Date()
        Task.detached { mailbox.close() }
        let ended = await until(2) { consumer.isFinished }
        XCTAssertTrue(ended)
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
    }

    func testOnStateReportsOfflineOkAndUpdating() async throws {
        let mailbox = try await box()
        let states = Collected<ConnectionState>()
        _ = try consume(mailbox, onState: { states.append($0) })
        let ok = await until { states.all == [.ok] }
        XCTAssertTrue(ok)
        // Drop three held waits. The fake drops only waits, so each retry's drain read succeeds;
        // a drain does not report ok after a failure, so the state stays offline until a wait
        // completes, and then reports ok once.
        try fake.set("drop_wait", 3)
        let back = await until { states.all == [.ok, .offline, .ok] }
        XCTAssertTrue(back, "\(states.all)")
        XCTAssertEqual(try fake.get("drop_wait") as? Int, 0)
        try fake.set("updating", true)
        let updating = await until { states.all.last == .updating }
        XCTAssertTrue(updating)
        try fake.set("updating", false)
        let again = await until { states.all.last == .ok }
        XCTAssertTrue(again)
        XCTAssertEqual(states.all, [.ok, .offline, .ok, .updating, .ok])
        let sent = try send("lead@owner", "robot", "after")
        let delivered = await until { mailbox.unacked() == [sent] }
        XCTAssertTrue(delivered)
    }

    func testAProxyThatCutsEveryWaitBacksOffToTheCapWithoutFlapping() async throws {
        var timing = fastTiming()
        timing.offlineBase = 0.01
        timing.offlineCap = 0.08
        let bounds = Collected<Double>()
        var hooks = Hooks()
        hooks.backoff = { state, _, bound, _ in
            if state == .offline {
                bounds.append(bound)
            }
        }
        let mailbox = try await box(timing: timing, hooks: hooks)
        let states = Collected<ConnectionState>()
        let consumer = try consume(mailbox, onState: { states.append($0) })
        let ready = try await until { try states.all == [.ok] && self.fake.waiters() >= 1 }
        XCTAssertTrue(ready)
        try fake.set("cut_waits", true)
        let sent = try send("lead@owner", "robot", "during the cuts")
        let capped = await until { bounds.all.filter { $0 == 0.08 }.count >= 3 }
        XCTAssertTrue(capped)
        let delivered = await until { consumer.ids == [sent] }  // by a drain
        XCTAssertTrue(delivered)
        XCTAssertEqual(states.all, [.ok, .offline])
        XCTAssertEqual(Array(bounds.all.prefix(4)), [0.01, 0.02, 0.04, 0.08])
        try fake.set("cut_waits", false)
        let ok = await until { states.all == [.ok, .offline, .ok] }
        XCTAssertTrue(ok)
        let steps = bounds.all.count
        try fake.set("drop_wait", 1)  // the first failure after a completed wait starts at the base
        let next = await until { bounds.all.count > steps }
        XCTAssertTrue(next)
        guard next else {
            return
        }
        XCTAssertEqual(bounds.all[steps], 0.01)
        XCTAssertLessThanOrEqual(states.all.count - 1, bounds.all.count)
        XCTAssertNil(consumer.error)
    }

    func testRevocationDuringAWaitThrowsRevoked() async throws {
        let credentials = try await creds()
        let mailbox = try await box(credentials: credentials)
        let consumer = try consume(mailbox)
        let waiting = try await until { try self.fake.waiters() >= 1 }
        XCTAssertTrue(waiting)
        try fake.command("revoke", ["token": credentials.token])
        let ended = await until(3) { consumer.isFinished }
        XCTAssertTrue(ended)
        XCTAssertEqual((consumer.error as? MailboxError)?.kind, .revoked)
        XCTAssertFalse(String(describing: consumer.error as Any).contains(credentials.token))
    }

    func test101FetchedUnreadMessagesDoNotSpinAndTheNewestArrivesAfterOneAck() async throws {
        var sent: [String] = []
        for index in 0..<60 {
            sent.append(try send("lead@owner", "robot", "a\(index)"))
        }
        for index in 0..<41 {
            sent.append(try send("one@owner", "robot", "b\(index)"))
        }
        try fake.markSeen()
        let mailbox = try await box()
        let consumer = try consume(mailbox)
        let stuck = await until { mailbox.unreachable != nil }
        XCTAssertTrue(stuck)
        XCTAssertEqual(mailbox.unreachable, Unreachable(count: 1, highestID: sent[100]))
        let first = await until { consumer.ids.count == 100 }
        XCTAssertTrue(first)
        XCTAssertEqual(consumer.ids.sorted(), Array(sent[..<100]))
        let waits = try fake.calls("wait")
        let reads = try fake.calls("read")
        try await Task.sleep(nanoseconds: 3_000_000_000)  // the fake holds a wait 0.3 s
        XCTAssertLessThanOrEqual(try fake.calls("wait") - waits, 12)
        XCTAssertLessThanOrEqual(try fake.calls("read") - reads, 2)
        XCTAssertEqual(consumer.ids.count, 100)
        try await mailbox.ack([sent[0]])
        let newest = await until { consumer.ids.contains(sent[100]) }
        XCTAssertTrue(newest)
        XCTAssertNil(mailbox.unreachable)
        XCTAssertEqual(consumer.ids.count, 101)
    }

    func testOneReceiveLoopPerMailboxAndSessionKeysAreChecked() async throws {
        let mailbox = try await box()
        _ = try consume(mailbox)
        XCTAssertThrowsError(try mailbox.messages(session: "robot")) { error in
            XCTAssertEqual((error as? MailboxError)?.kind, .invalid)
        }
        let other = try await box()
        for session in ["bad key", "", String(repeating: "a", count: 129), "é"] {
            XCTAssertThrowsError(try other.messages(session: session)) { error in
                XCTAssertEqual((error as? MailboxError)?.kind, .invalid)
            }
        }
    }

    func testAProxy408Or429InTheLoopBacksOffInsteadOfEndingIt() async throws {
        let refusals = Locked([408, 429])
        var hooks = Hooks()
        hooks.before = { route in
            guard route == "wait" else {
                return
            }
            if let status = refusals.withLock({ $0.isEmpty ? nil : $0.removeFirst() }) {
                throw MailboxError(.refused, "refused", status: status)
            }
        }
        let mailbox = try await box(hooks: hooks)
        let states = Collected<ConnectionState>()
        let consumer = try consume(mailbox, onState: { states.append($0) })
        let passed = try await until { try refusals.withLock({ $0.isEmpty }) && self.fake.calls("wait") >= 1 }
        XCTAssertTrue(passed)
        let sent = try send("lead@owner", "robot", "after the refusals")
        let delivered = await until { consumer.ids == [sent] }
        XCTAssertTrue(delivered)
        XCTAssertNil(consumer.error)
        XCTAssertTrue(states.all.contains(.offline))
    }

    func testBreakingOutOfTheIterationStopsTheLoop() async throws {
        try fake.set("hold", 30)
        _ = try send("lead@owner", "robot", "one")
        let mailbox = try await box()
        var got: [String] = []
        for try await message in try mailbox.messages(session: "robot") {
            got.append(message.id)
            break
        }
        XCTAssertEqual(got.count, 1)
        let calls = try fake.calls("wait") + fake.calls("read")
        try await Task.sleep(nanoseconds: 500_000_000)
        XCTAssertEqual(try fake.calls("wait") + fake.calls("read"), calls)
        let again = try consume(mailbox)  // stopped, so a new loop may start
        let waiting = try await until { try self.fake.calls("wait") > 0 }
        XCTAssertTrue(waiting)
        XCTAssertNil(again.error)
    }

    func testCancellingTheTaskThatIteratesStopsTheLoop() async throws {
        try fake.set("hold", 30)
        let mailbox = try await box()
        let consumer = try consume(mailbox)
        let waiting = try await until { try self.fake.waiters() >= 1 }
        XCTAssertTrue(waiting)
        consumer.task.cancel()
        let ended = await until(1) { consumer.isFinished }
        XCTAssertTrue(ended)
        XCTAssertNil(consumer.error)
        _ = try send("lead@owner", "robot", "after")
        let calls = try fake.calls("wait") + fake.calls("read")
        try await Task.sleep(nanoseconds: 500_000_000)
        XCTAssertEqual(try fake.calls("wait") + fake.calls("read"), calls)
        XCTAssertEqual(mailbox.unacked(), [])
    }

    func testAServerIDThatIsNotSixteenDigitsMakesTheResponseUnreadable() async throws {
        let read = try fake.reply(200, "{\"messages\": [{\"id\": \"12\", \"from\": \"a@b\", \"text\": \"t\"}], \"remaining\": 0}")
        let reader = try Mailbox(credentials: Credentials(url: read, address: "robot@owner", token: "t"), timing: fastTiming())
        mailboxes.append(reader)
        _ = await assertKind(.offline) { _ = try await reader.read() }
        let lines = Collected<String>()
        var hooks = Hooks()
        hooks.log = { _, line in lines.append(line) }
        let body = "{\"address\": \"robot@owner\", \"messages\": [], \"remaining\": 0, \"pending\": [{\"id\": \"evil text\"}]}"
        let wait = try fake.reply(200, body)
        let waiter = try Mailbox(credentials: Credentials(url: wait, address: "robot@owner", token: "t"), kind: "robot",
                                 displayName: nil, timing: fastTiming(), hooks: hooks)
        mailboxes.append(waiter)
        let states = Collected<ConnectionState>()
        let consumer = try consume(waiter, onState: { states.append($0) })
        let offline = await until { states.all == [.ok, .offline] }
        XCTAssertTrue(offline, "\(states.all)")
        XCTAssertFalse(consumer.isFinished)
        XCTAssertFalse(lines.all.contains { $0.contains("evil") })
    }
}
