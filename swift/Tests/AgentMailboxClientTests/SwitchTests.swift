import Foundation
import XCTest
@testable import AgentMailboxClient

final class SwitchTests: FakeCase {
    private let open = SwitchState(mail: .open, closed: false)
    private let closed = SwitchState(mail: .closed, closed: true)

    private func flip(_ off: [String: Bool]) throws {
        try fake.command("switch", ["address": "robot@owner", "off": off])
    }

    private func consumeSwitches(_ mailbox: Mailbox) throws -> (Consumer, Collected<SwitchState>) {
        let told = Collected<SwitchState>()
        let consumer = Consumer(try mailbox.messages(session: "robot", onSwitch: { told.append($0) }))
        consumers.append(consumer)
        return (consumer, told)
    }

    func testSetOpenListAndRead() async throws {
        let robot = try await box()
        let lead = try await box("lead@owner")
        let first = try await robot.setOpen(false)
        XCTAssertEqual(first, closed)
        let listed = try await robot.list().switches
        XCTAssertEqual(listed, closed)
        let read = try await robot.read()
        XCTAssertEqual(read, ReadResult(messages: [], remaining: 0, mail: .closed))
        let agents = try await lead.list().agents
        XCTAssertEqual(agents.first { $0.address == robot.address }?.mail, .closed)
        XCTAssertEqual(agents.first { $0.address == lead.address }?.mail, .open)
        try flip(["paused": true])
        let paused = try await robot.setOpen(true)
        XCTAssertEqual(paused, SwitchState(mail: .paused, closed: false))
        try flip(["paused": false])
        let last = try await robot.setOpen(true)
        XCTAssertEqual(last, open)
    }

    func testRefusalsCarryTheReason() async throws {
        let robot = try await box()
        let lead = try await box("lead@owner")
        for off in ["paused", "closed"] {
            try flip([off: true])
            let sent = await assertKind(.refused) { _ = try await robot.send(to: ["lead"], text: "x") }
            XCTAssertEqual(sent?.code, "refused")
            XCTAssertEqual(sent?.reason, "sender_\(off)")
            let received = await assertKind(.refused) { _ = try await lead.send(to: ["robot"], text: "x") }
            XCTAssertEqual(received?.reason, "recipient_\(off)")
            try flip([off: false])
        }
        for body in [["error": "refused"], ["error": "refused", "reason": "Not plain"], ["error": "refused", "reason": "token"]] {
            XCTAssertNil(mailboxError(status: 403, body: body, route: "send", secrets: ["token"]).reason)
        }
    }

    func testOldServerIsUnsupportedAndNeverCallsOnSwitch() async throws {
        try fake.set("old_server", true)
        let robot = try await box()
        _ = await assertKind(.unsupported) { try await robot.setOpen(false) }
        let directory = try await robot.list()
        XCTAssertNil(directory.switches)
        XCTAssertNil(directory.agents.first?.mail)
        let read = try await robot.read()
        XCTAssertNil(read.mail)
        let (consumer, told) = try consumeSwitches(robot)
        let id = try send("lead@owner", "robot@owner", "hello")
        let received = await until { consumer.ids == [id] }
        XCTAssertTrue(received)
        XCTAssertEqual(told.all, [])
        try fake.set("old_server", false)
        let state = try await robot.setOpen(true)
        XCTAssertEqual(state, open)
    }

    func testOnSwitchAtTheStartAndOnEachChange() async throws {
        let first = try send("lead@owner", "robot@owner", "first")
        try flip(["paused": true, "closed": true])
        let robot = try await box()
        let (consumer, told) = try consumeSwitches(robot)
        var expected = [SwitchState(mail: .paused, closed: true)]
        var reported = await until { told.all == expected }
        XCTAssertTrue(reported)
        try flip(["closed": false])
        expected.append(SwitchState(mail: .paused, closed: false))
        reported = await until { told.all == expected }
        XCTAssertTrue(reported)
        XCTAssertEqual(consumer.ids, [])
        try flip(["paused": false])
        expected.append(open)
        reported = await until { told.all == expected && consumer.ids == [first] }
        XCTAssertTrue(reported)

        // Each change is told without waiting for the held wait to end.
        try fake.set("hold", 20)
        let waits = try fake.calls("wait")
        let waiting = try await until { try fake.calls("wait") > waits }
        XCTAssertTrue(waiting)
        for state in [closed, open] {
            let answer = try await robot.setOpen(state == open)
            XCTAssertEqual(answer, state)
            expected.append(state)
            reported = await until { told.all == expected }
            XCTAssertTrue(reported)
        }
        let second = try send("lead@owner", "robot@owner", "second")
        let received = await until { consumer.ids == [first, second] }
        XCTAssertTrue(received)
        XCTAssertFalse(consumer.isFinished)
    }

    func testAChangeMadeJustAfterSetOpenIsTold() async throws {
        var hooks = Hooks()
        let fake = self.fake!
        hooks.after = { route in
            if route == "mailbox" {
                _ = try? fake.command("switch", ["address": "robot@owner", "off": ["closed": false]])
            }
        }
        let robot = try await box(hooks: hooks)
        let (_, told) = try consumeSwitches(robot)
        var reported = await until { told.all == [self.open] }
        XCTAssertTrue(reported)
        let answer = try await robot.setOpen(false)
        XCTAssertEqual(answer, closed)
        reported = await until { told.all == [self.open, self.open] }
        XCTAssertTrue(reported)
    }

    func testAnAnsweredSetOpenEndsABackoffAndAFailedOneDoesNot() async throws {
        var timing = fastTiming()
        timing.updatingBase = 30
        timing.updatingCap = 30
        let backoffs = Collected<Int>()
        var hooks = Hooks()
        hooks.backoff = { _, failures, _, _ in backoffs.append(failures) }
        let robot = try await box(timing: timing, hooks: hooks)
        let (_, told) = try consumeSwitches(robot)
        var reached = await until { told.all == [self.open] }
        XCTAssertTrue(reached)
        try fake.set("updating", true)
        reached = await until { backoffs.all == [1] }
        XCTAssertTrue(reached)
        _ = await assertKind(.updating) { try await robot.setOpen(false) }
        try fake.set("updating", false)
        let reads = try fake.calls("read")
        let retried = try await until(0.5) { try self.fake.calls("read") > reads }
        XCTAssertFalse(retried)
        let answer = try await robot.setOpen(false)
        XCTAssertEqual(answer, closed)
        reached = await until { told.all == [self.open, self.closed] }
        XCTAssertTrue(reached)
    }

    func testAnAnswerFromBeforeSetOpenIsNotTold() async throws {
        for held in ["read", "wait"] {
            let armed = Event(), asked = Event(), release = Event()
            var hooks = Hooks()
            hooks.after = { route in
                if route == held, armed.isSet {
                    asked.set()
                    _ = await release.wait(seconds: 5)
                }
            }
            let robot = try await box(hooks: hooks)
            let (_, told) = try consumeSwitches(robot)
            var reported = await until { told.all == [self.open] }
            XCTAssertTrue(reported)
            armed.set()
            if held == "read" {
                robot.requestDrain()
            }
            let reached = await asked.wait(seconds: 5)
            XCTAssertTrue(reached)
            let answer = try await robot.setOpen(false)
            XCTAssertEqual(answer, closed)
            release.set()
            reported = await until { told.all.count == 2 }
            XCTAssertTrue(reported)
            XCTAssertEqual(told.all, [open, closed], held)
            robot.close()
            try flip(["closed": false])
        }
    }

    func testAReadWhileOffSaysNothingOfUnreadMail() async throws {
        let sent = try (0..<4).map { try send("lead@owner", "robot", "\($0)") }
        try fake.markSeen()
        var timing = fastTiming()
        timing.readBatch = 2
        let robot = try await box(timing: timing)
        let other = try await box()
        let consumer = try consume(robot)
        var stuck = Unreachable(count: 2, highestID: sent[3])
        var reached = await until { robot.unreachable == stuck && consumer.ids.count == 2 }
        XCTAssertTrue(reached)
        for last in [false, true] {
            let reads = try fake.calls("read")
            try flip(["paused": true])
            robot.requestDrain()
            reached = try await until { try self.fake.calls("read") > reads && self.fake.waiters() > 0 }
            XCTAssertTrue(reached)
            XCTAssertEqual(robot.unreachable, stuck)
            if last {
                try await other.ack(sent)
            } else {
                try await robot.ack([sent[3]])
                stuck = Unreachable(count: 1, highestID: sent[2])  // only the acked id is gone
                reached = await until { robot.unreachable == stuck }
                XCTAssertTrue(reached)
            }
            try flip(["paused": false])
            let expected = last ? nil : stuck
            reached = await until { robot.unreachable == expected }
            XCTAssertTrue(reached)
        }
        XCTAssertEqual(consumer.ids, Array(sent[..<2]))
    }

    func testAnUnknownMailValueIsToldButNotLogged() async throws {
        let logged = Collected<String>()
        let told = Collected<SwitchState>()
        var hooks = Hooks()
        hooks.log = { logged.append($1) }
        let robot = try await box(hooks: hooks)
        let messages = try robot.messages(session: "robot", onSwitch: { told.append($0) })
        try await robot.reportSwitches(["mail": "on\nholiday", "closed": false], run: messages.receiver.run, setOpens: 0)
        XCTAssertTrue(told.all.contains { $0.mail.rawValue == "on\nholiday" })
        XCTAssertTrue(logged.all.contains("mailbox switches: mail unknown, closed false"))
        XCTAssertFalse(logged.all.contains { $0.contains("holiday") })
        withExtendedLifetime(messages) {}
    }

    func testMailStatePreservesUnknownValues() {
        let state = SwitchState(json: ["mail": "resting", "closed": false])
        XCTAssertEqual(state?.mail.rawValue, "resting")
        XCTAssertNil(SwitchState(json: ["mail": "open"]))
        XCTAssertNil(MailState(json: ""))
    }

    /// Compiles only while an unlabelled trailing closure still means onState.
    func testTrailingClosureStaysOnState() async throws {
        let states = Collected<ConnectionState>()
        let sequence = try await box().messages(session: "robot") { states.append($0) }
        consumers.append(Consumer(sequence))
        let inferred = try await box("lead@owner").messages(session: "lead") { state in print(state) }
        consumers.append(Consumer(inferred))
        let reported = await until { states.all == [.ok] }
        XCTAssertTrue(reported)
    }
}
