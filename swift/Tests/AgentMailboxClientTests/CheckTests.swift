import Foundation
import XCTest
@testable import AgentMailboxClient

final class CheckTests: FakeCase {
    private let label: [String: Any] = ["check": "sensitive", "check_id": "fixture-check"]

    func testOutcomesAndRequestBody() async throws {
        let mailbox = try await box()
        let parent = try await mailbox.send(to: ["one"], text: "First message")
        let outcomes: [CheckOutcome?] = [.ordinary, .outside, .sensitive, .unchecked,
                                         CheckOutcome(rawValue: " future-label "), nil]
        for outcome in outcomes {
            let response = outcome.map { outcome -> [String: Any] in
                ["check": outcome.rawValue, "check_id": "fixture-check"]
            } ?? ["check": NSNull()]
            try fake.command("check_next", ["response": response])
            let result = try await mailbox.check(to: ["one"], text: " Draft ", re: parent.id)
            XCTAssertEqual(result.check, outcome)
            XCTAssertEqual(result.checkID, outcome == nil ? nil : "fixture-check")
        }
        let result = try await mailbox.check(to: ["one"], text: "Draft")
        XCTAssertNil(result.check)
        XCTAssertNil(result.checkID)
        let replyBody: NSDictionary = ["to": ["one"], "text": " Draft ", "re": parent.id]
        let plainBody: NSDictionary = ["to": ["one"], "text": "Draft"]
        XCTAssertEqual(try fake.bodies("check").map { $0 as NSDictionary },
                       Array(repeating: replyBody, count: outcomes.count) + [plainBody])
        XCTAssertEqual(try fake.calls("send"), 1)
        XCTAssertEqual(try fake.calls("list"), 0)
    }

    func testUnsupportedIsPerCall() async throws {
        let mailbox = try await box()
        // Seed the positive capability cache through a send that uses urgency.
        _ = try await mailbox.send(to: ["one"], text: "First message", urgency: .urgent)
        let probes = try fake.calls("list")
        try fake.set("old_server", true)
        try fake.command("check_next", ["response": label])
        let error = await assertKind(.unsupported) {
            _ = try await mailbox.check(to: ["one"], text: "Draft")
        }
        XCTAssertEqual(error?.status, 400)
        XCTAssertEqual(error?.code, "invalid")
        try fake.set("old_server", false)
        let switchedOff = try await mailbox.check(to: ["one"], text: "Draft")
        XCTAssertNil(switchedOff.check)
        XCTAssertNil(switchedOff.checkID)
        try fake.command("check_next", ["response": label])
        let result = try await mailbox.check(to: ["one"], text: "Draft")
        XCTAssertEqual(result.check, .sensitive)
        _ = try await mailbox.send(to: ["one"], text: "Second message", urgency: .urgent)
        XCTAssertEqual(try fake.calls("check"), 2)
        XCTAssertEqual(try fake.calls("list"), probes)
    }

    func testHTTPErrorMappingMakesOneAttempt() async throws {
        let mailbox = try await box()
        let failures: [(Int, String, String, MailboxError.Kind)] = [
            (400, "invalid", "Unknown API path", .unsupported),
            (400, "invalid", "Unknown API path.", .invalid),
            (400, "invalid", "Invalid text", .invalid),
            (400, "other", "Unknown API path", .invalid),
            (401, "unauthorized", "Unauthorized", .revoked),
            (403, "refused", "Refused", .refused),
            (404, "unknown_address", "Unknown address", .refused),
            (413, "too_large", "Too large", .refused),
            (429, "daily_limit", "Daily limit", .refused),
            (429, "recipient_full", "Recipient full", .refused),
            (507, "storage_full", "Storage full", .refused),
            (503, "updating", "Updating", .updating),
            (503, "unavailable", "Unavailable", .offline),
            (500, "internal", "Internal", .offline),
        ]
        for (index, (status, code, message, kind)) in failures.enumerated() {
            try fake.command("check_next", ["status": status, "code": code, "message": message])
            let error = await assertKind(kind) { _ = try await mailbox.check(to: ["one"], text: "Draft") }
            XCTAssertEqual(error?.status, status)
            XCTAssertEqual(error?.code, code)
            XCTAssertNil(error?.clientID)
            XCTAssertEqual(try fake.calls("check"), index + 1)
        }
    }

    func testUnreadableAnswersThrowOffline() async throws {
        let mailbox = try await box()
        let responses: [[String: Any]] = [
            [:], ["check": 1], ["check": "ordinary"], ["check": "ordinary", "check_id": 1],
            ["check": "", "check_id": "fixture-check"], ["check": "ordinary", "check_id": ""],
        ]
        for response in responses {
            try fake.command("check_next", ["response": response])
            let error = await assertKind(.offline) { _ = try await mailbox.check(to: ["one"], text: "Draft") }
            XCTAssertEqual(error?.message, MailboxError.unreadable.message, "\(response)")
        }
        XCTAssertEqual(try fake.calls("check"), responses.count)
    }

    func testInvalidDraftsMakeNoRequest() async throws {
        let mailbox = try await box()
        let drafts: [([String], String, String?)] = [
            ([], "Draft", nil), (Array(repeating: "one", count: 21), "Draft", nil),
            (["one@@group"], "Draft", nil), (["one"], " ", nil),
            (["one"], String(repeating: "x", count: 16_385), nil), (["one"], "Draft", "short"),
        ]
        for (to, text, re) in drafts {
            _ = await assertKind(.invalid) { _ = try await mailbox.check(to: to, text: text, re: re) }
        }
        XCTAssertEqual(try fake.calls("check"), 0)
    }

    func testNetworkFailureAndTimeoutThrowOfflineWithoutRetry() async throws {
        var timing = fastTiming()
        timing.requestTimeout = 0.5
        let mailbox = try await box(timing: timing)
        try fake.command("check_next", ["disconnect": true])
        _ = await assertKind(.offline) { _ = try await mailbox.check(to: ["one"], text: "Draft") }
        XCTAssertEqual(try fake.calls("check"), 1)
        try fake.command("check_next", ["response": label, "delay": 5])
        _ = await assertKind(.offline) { _ = try await mailbox.check(to: ["one"], text: "Draft") }
        XCTAssertEqual(try fake.calls("check"), 2)
        XCTAssertEqual(try fake.calls("send"), 0)
    }

    func testCancellingDelayedCheckEndsPromptly() async throws {
        let mailbox = try await box()
        try fake.command("check_next", ["response": label, "delay": 10])
        let task = Task { try await mailbox.check(to: ["one"], text: "Draft") }
        defer { task.cancel() }
        let started = try await until { try fake.calls("check") == 1 }
        XCTAssertTrue(started)
        let before = ContinuousClock.now
        task.cancel()
        do {
            _ = try await task.value
            XCTFail("expected CancellationError")
        } catch is CancellationError {
            XCTAssertLessThan(ContinuousClock.now - before, .seconds(2))
        }
        XCTAssertEqual(try fake.calls("check"), 1)
    }

    func testSlowCheckLeavesReceiveAckAndSendAvailable() async throws {
        var timing = fastTiming()
        timing.requestTimeout = 20
        let mailbox = try await box(timing: timing)
        let sender = try await box("one@owner")
        try fake.command("check_next", ["response": label, "delay": 15])
        let task = Task { try await mailbox.check(to: ["one"], text: "Draft") }
        defer { task.cancel() }
        let started = try await until { try fake.calls("check") == 1 }
        XCTAssertTrue(started)
        let consumer = try consume(mailbox)
        let incoming = try await sender.send(to: [mailbox.credentials.address], text: "Incoming")
        let received = await until { consumer.ids == [incoming.id] }
        XCTAssertTrue(received)
        let marked = try await mailbox.ack([incoming.id])
        XCTAssertEqual(marked, 1)
        _ = try await mailbox.send(to: ["one"], text: "Outgoing")
        task.cancel()
        do {
            _ = try await task.value
            XCTFail("the check should still be pending after receive, ack and send")
        } catch is CancellationError {}
        XCTAssertEqual(try fake.calls("check"), 1)
    }

    func testSendAndReceivedCheckFields() async throws {
        let sender = try await box()
        let receiver = try await box("one@owner")
        let inputs: [(Any, Any, CheckOutcome?, String?)] = [
            (NSNull(), NSNull(), nil, nil),
            ("future-label", "fixture-check", CheckOutcome(rawValue: "future-label"), "fixture-check"),
            ("", "", nil, nil),
            (42, 42, nil, nil),
        ]
        let consumer = try consume(receiver)
        for (index, (label, id, expected, expectedID)) in inputs.enumerated() {
            try fake.set("send_check", index == 0 ? NSNull() as Any : [label, id])
            let sent = try await sender.send(to: ["one"], text: "Message \(index)")
            XCTAssertEqual(sent.check, expected)
            XCTAssertEqual(sent.checkID, expectedID)
            let received = await until { consumer.messages.all.contains { $0.id == sent.id } }
            XCTAssertTrue(received)
            let message = try XCTUnwrap(consumer.messages.all.first { $0.id == sent.id })
            XCTAssertEqual(message.check, expected)
            _ = try await receiver.ack([sent.id])
        }
    }
}
