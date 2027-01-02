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
