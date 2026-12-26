import Foundation
import XCTest
@testable import AgentMailboxClient

final class FeatureTests: FakeCase {
    func testUrgencyReplyWithdrawalAndDelivery() async throws {
        let robot = try await box()
        let lead = try await box("lead@owner")
        let parent = try await lead.send(to: ["robot"], text: "question")
        let mail = try await robot.read().messages
        XCTAssertEqual(mail.first?.urgency, .normal)
        XCTAssertNil(mail.first?.re)
        let sent = try await robot.send(to: ["lead", "one"], text: "answer", urgency: .urgent, re: parent.id)
        let reply = try await lead.read().messages
        XCTAssertEqual(reply.first?.urgency, .urgent)
        XCTAssertEqual(reply.first?.re, parent.id)
        try await lead.ack([sent.id])

        let state = try await robot.delivery(id: sent.id)
        XCTAssertEqual(state.id, sent.id)
        XCTAssertEqual(state.recipients.map(\.address), ["lead@owner", "one@owner"])
        XCTAssertNotNil(state.recipients[0].fetchedAt)
        XCTAssertNotNil(state.recipients[0].ackedAt)
        XCTAssertNil(state.recipients[0].withdrawnAt)
        XCTAssertNil(state.recipients[1].fetchedAt)

        let withdrawn = try await robot.withdraw(id: sent.id)
        XCTAssertEqual(withdrawn.id, sent.id)
        XCTAssertEqual(withdrawn.recipients.map(\.outcome), [.noticeOwed, .removed])
        let repeated = try await robot.withdraw(id: sent.id)
        XCTAssertEqual(repeated, withdrawn)
        let updated = try await robot.delivery(id: sent.id)
        XCTAssertEqual(updated.recipients[0].ackedAt, state.recipients[0].ackedAt)
        XCTAssertEqual(updated.recipients.map(\.withdrawnAt), [withdrawn.withdrawnAt, withdrawn.withdrawnAt])
        XCTAssertNil(updated.recipients[0].noticeConfirmedAt)
        XCTAssertEqual(try fake.unread("one@owner"), 0)
    }

    func testOldServerProbesAgainAndUnknownPathInvalidatesSupport() async throws {
        let mailbox = try await box()
        try fake.set("old_server", true)
        let plain = try await mailbox.send(to: ["lead"], text: "plain")
        XCTAssertEqual(try fake.calls("list"), 0)
        _ = await assertKind(.unsupported) {
            _ = try await mailbox.send(to: ["lead"], text: "urgent", urgency: .urgent)
        }
        _ = await assertKind(.unsupported) { _ = try await mailbox.withdraw(id: plain.id) }
        _ = await assertKind(.unsupported) { _ = try await mailbox.delivery(id: plain.id) }
        _ = await assertKind(.unsupported) { try await mailbox.setActivity("idle") }
        XCTAssertEqual(try fake.calls("list"), 4)
        XCTAssertEqual(try fake.calls("send"), 1)

        try fake.set("old_server", false)
        _ = try await mailbox.delivery(id: plain.id)
        try fake.set("unknown_paths", ["withdraw"])
        let error = await assertKind(.unsupported) { _ = try await mailbox.withdraw(id: plain.id) }
        XCTAssertEqual(error?.status, 400)
        XCTAssertEqual(try fake.calls("list"), 5)

        try fake.set("unknown_paths", [])
        _ = try await mailbox.withdraw(id: plain.id)
        XCTAssertEqual(try fake.calls("list"), 6)
        _ = await assertKind(.invalid) { _ = try await mailbox.delivery(id: "invalid") }
        _ = try await mailbox.delivery(id: plain.id)
        XCTAssertEqual(try fake.calls("list"), 6)
    }

    func testOldServerReadWaitAndListDecodeWithFeatureDefaults() async throws {
        try fake.set("old_server", true)
        let robot = try await box()
        let directory = try await robot.list()
        let agent = try XCTUnwrap(directory.agents.first { $0.address == robot.address })
        XCTAssertNil(agent.activity)

        let consumer = try consume(robot)
        let waiting = try await until { try fake.waiters() > 0 }
        XCTAssertTrue(waiting)
        let id = try send("lead@owner", "robot@owner", "old server")
        let received = await until { consumer.ids == [id] }
        XCTAssertTrue(received)
        let delivered = try XCTUnwrap(consumer.messages.all.first)
        XCTAssertEqual(delivered.urgency, .normal)
        XCTAssertNil(delivered.re)

        let read = try await robot.read()
        let message = try XCTUnwrap(read.messages.first)
        XCTAssertEqual(message.id, id)
        XCTAssertEqual(message.urgency, .normal)
        XCTAssertNil(message.re)
    }

    func testFutureWireValuesArePreserved() async throws {
        try fake.set("future_values", true)
        let robot = try await box()
        let lead = try await box("lead@owner")
        let consumer = try consume(robot)
        let waiting = try await until { try fake.waiters() > 0 }
        XCTAssertTrue(waiting)
        let sent = try await lead.send(to: ["robot"], text: "future values")
        let received = await until { consumer.ids == [sent.id] }
        XCTAssertTrue(received)
        XCTAssertEqual(consumer.messages.all.first?.urgency.rawValue, "critical")

        let read = try await robot.read()
        XCTAssertEqual(read.messages.first?.urgency.rawValue, "critical")
        let directory = try await robot.list()
        let agent = try XCTUnwrap(directory.agents.first { $0.address == robot.address })
        XCTAssertEqual(agent.activity, "reviewing")
        let withdrawn = try await lead.withdraw(id: sent.id)
        XCTAssertEqual(withdrawn.recipients.first?.outcome.rawValue, "notice_deferred")
        let delivered = try await lead.delivery(id: sent.id)
        XCTAssertEqual(delivered.id, sent.id)
    }

    func testUnknownUrgencyAndActivityAreRejectedBeforeRequests() async throws {
        let robot = try await box()
        _ = await assertKind(.invalid) {
            _ = try await robot.send(to: ["lead"], text: "unknown", urgency: Urgency(rawValue: "critical"))
        }
        _ = await assertKind(.invalid) { try await robot.setActivity("reviewing") }
        XCTAssertEqual(try fake.calls("list"), 0)
        XCTAssertEqual(try fake.calls("send"), 0)
        XCTAssertEqual(try fake.calls("activity"), 0)
    }

    func testFeatureSendRetryKeepsClientIDAndFields() async throws {
        let lead = try await box("lead@owner")
        let robot = try await box()
        let parent = try await lead.send(to: ["robot"], text: "question")
        try fake.set("drop_send", true)
        let reply = try await robot.send(to: ["lead"], text: "urgent", urgency: .urgent, re: parent.id)

        let attempts = try fake.bodies("send").filter { $0["urgency"] as? String == "urgent" }
        XCTAssertEqual(attempts.count, 2)
        let clientIDs = attempts.compactMap { $0["client_id"] as? String }
        XCTAssertEqual(clientIDs.count, 2)
        XCTAssertEqual(Set(clientIDs).count, 1)
        XCTAssertEqual(attempts.compactMap { $0["re"] as? String }, [parent.id, parent.id])
        XCTAssertEqual(try fake.calls("list"), 1)
        let received = try await lead.read().messages
        XCTAssertEqual(received.map(\.id), [reply.id])
    }

    func testWithdrawalDropsQueuedMailAndWaitsForNextPullAndCallbackSuccess() async throws {
        let lead = try await box("lead@owner")
        let robot = try await box()
        let shown = try await lead.send(to: ["robot"], text: "shown").id
        let queued = try await lead.send(to: ["robot"], text: "queued").id
        let callbackIDs = Collected<String>()
        let allowConfirm = Event()
        let sequence = try robot.messages(session: "robot", onWithdrawn: { id in
            callbackIDs.append(id)
            _ = await allowConfirm.wait(seconds: 10)
        })
        var iterator = sequence.makeAsyncIterator()
        let first = try await iterator.next()
        XCTAssertEqual(first?.id, shown)
        let queuedLocally = await until { robot.core.withLock { $0.queued.contains(queued) } }
        XCTAssertTrue(queuedLocally)
        let shownResult = try await lead.withdraw(id: shown)
        let queuedResult = try await lead.withdraw(id: queued)
        XCTAssertEqual(shownResult.recipients[0].outcome, .noticeOwed)
        XCTAssertEqual(queuedResult.recipients[0].outcome, .noticeOwed)
        let removed = await until { robot.core.withLock { !$0.queued.contains(queued) } }
        XCTAssertTrue(removed)
        XCTAssertTrue(callbackIDs.all.isEmpty)
        XCTAssertEqual(try fake.calls("mark_read"), 0)
        let next = try await lead.send(to: ["robot"], text: "next").id
        let consumer = Consumer(sequence)
        consumers.append(consumer)
        let began = await until { !callbackIDs.all.isEmpty }
        XCTAssertTrue(began)
        XCTAssertEqual(try fake.calls("mark_read"), 0)
        XCTAssertTrue(consumer.ids.isEmpty)

        allowConfirm.set()
        let finished = try await until { try fake.calls("mark_read") == 3 && consumer.ids == [next] }
        XCTAssertTrue(finished)
        XCTAssertEqual(callbackIDs.all, [shown, queued])
        let marks = try fake.bodies("mark_read")
        XCTAssertEqual(marks[0]["withdrawn"] as? [String], [shown])
        XCTAssertEqual(marks[1]["ids"] as? [String], [shown])
        XCTAssertEqual(marks[2]["withdrawn"] as? [String], [queued])
        XCTAssertEqual(robot.unacked(), [next])
        let state = try await lead.delivery(id: shown)
        XCTAssertNotNil(state.recipients[0].noticeConfirmedAt)
        XCTAssertNil(state.recipients[0].ackedAt)
    }

    func testFailedWithdrawalAckDrainsMailBehindWaitCursor() async throws {
        try await assertWithdrawalDrainsMailBehindWaitCursor(queued: false)
    }

    func testQueuedWithdrawalDrainsMailBehindWaitCursor() async throws {
        try await assertWithdrawalDrainsMailBehindWaitCursor(queued: true)
    }

    private func assertWithdrawalDrainsMailBehindWaitCursor(queued: Bool) async throws {
        let lead = try await box("lead@owner")
        var timing = fastTiming()
        timing.sendAttempts = 1
        let robot = try await box(timing: timing)
        try fake.set("hold", 4)
        try fake.set("fail_plain_ack", !queued)
        var sent: [String] = []
        for index in 0..<100 {
            sent.append(try send("lead@owner", "robot", "mail \(index)"))
        }
        let hidden = try send("one@owner", "robot", "hidden")
        try fake.markSeen()
        let withdrawn = sent[queued ? 1 : 0]
        let notices = Collected<String>()
        let sequence = try robot.messages(session: "robot", onWithdrawn: { notices.append($0) })
        var iterator = sequence.makeAsyncIterator()
        let first = try await iterator.next()
        XCTAssertEqual(first?.id, sent[0])

        let parked = try await until {
            guard robot.unreachable == Unreachable(count: 1, highestID: hidden),
                  try fake.bodies("wait").last?["after"] as? String == hidden else { return false }
            return try fake.waiters() == 1
        }
        XCTAssertTrue(parked)
        XCTAssertEqual(robot.core.withLock { $0.queued.contains(withdrawn) }, queued)
        let waits = try fake.calls("wait")
        let result = try await lead.withdraw(id: withdrawn)
        XCTAssertEqual(result.recipients.first?.outcome, .noticeOwed)
        let parkedAfterWithdrawal = try await until {
            guard try fake.calls("wait") > waits,
                  try fake.bodies("wait").last?["after"] as? String == hidden else { return false }
            return try fake.waiters() == 1
        }
        XCTAssertTrue(parkedAfterWithdrawal)

        let consumer = Consumer(sequence)
        consumers.append(consumer)
        let confirmed = try await until {
            guard try fake.calls("mark_read") == (queued ? 1 : 2) else { return false }
            return !robot.unacked().contains(withdrawn)
        }
        XCTAssertTrue(confirmed)
        let delivery = try await lead.delivery(id: withdrawn)
        XCTAssertNotNil(delivery.recipients.first?.noticeConfirmedAt)
        XCTAssertEqual(notices.all, [withdrawn])
        let marks = try fake.bodies("mark_read")
        XCTAssertEqual(marks.first?["withdrawn"] as? [String], [withdrawn])
        XCTAssertEqual(marks.dropFirst().first?["ids"] as? [String], queued ? nil : [withdrawn])

        let received = await until(2) { consumer.ids.contains(hidden) }
        XCTAssertTrue(received, queued
                      ? "mail behind the wait cursor stayed unread after confirming queued withdrawal"
                      : "mail behind the wait cursor stayed unread after the failed plain ack")
        XCTAssertFalse(consumer.ids.contains(withdrawn))
    }

    func testThrowingWithdrawalCallbackLeavesNoticeOwed() async throws {
        let lead = try await box("lead@owner")
        let robot = try await box()
        let sent = try await lead.send(to: ["robot"], text: "take back").id
        let attempts = Collected<String>()
        let second = Event()
        let sequence = try robot.messages(session: "robot", onWithdrawn: { id in
            attempts.append(id)
            if attempts.all.count == 1 { throw MailboxError(.invalid, "test callback failure") }
            _ = await second.wait(seconds: 10)
        })
        let consumer = Consumer(sequence)
        consumers.append(consumer)
        let received = await until { consumer.ids == [sent] }
        XCTAssertTrue(received)
        _ = try await lead.withdraw(id: sent)
        let repeated = await until { attempts.all.count == 2 }
        XCTAssertTrue(repeated)
        XCTAssertEqual(try fake.calls("mark_read"), 0)
        let owed = try await lead.withdraw(id: sent)
        XCTAssertEqual(owed.recipients.first?.outcome, .noticeOwed)
        second.set()
        let confirmed = try await until { try fake.calls("mark_read") == 2 }
        XCTAssertTrue(confirmed)
        XCTAssertEqual(attempts.all, [sent, sent])
        XCTAssertEqual(consumer.ids, [sent])
    }

    func testCloseWhileWithdrawalCallbackRunsLeavesNoticeOwed() async throws {
        try await assertStoppedWithdrawal(closing: true, duringConfirm: false)
    }

    func testCancelWhileWithdrawalCallbackRunsLeavesNoticeOwed() async throws {
        try await assertStoppedWithdrawal(closing: false, duringConfirm: false)
    }

    func testCloseDuringWithdrawalConfirmationLeavesNoticeOwed() async throws {
        try await assertStoppedWithdrawal(closing: true, duringConfirm: true)
    }

    func testCancelDuringWithdrawalConfirmationLeavesNoticeOwed() async throws {
        try await assertStoppedWithdrawal(closing: false, duringConfirm: true)
    }

    private func assertStoppedWithdrawal(closing: Bool, duringConfirm: Bool) async throws {
        let entered = Event()
        let release = Event()
        defer { release.set() }
        if duringConfirm {
            try fake.set("stall_mark", true)
        }
        let robot = try await box()
        let lead = try await box("lead@owner")
        let id = try await lead.send(to: ["robot"], text: "withdraw me").id
        let sequence = try robot.messages(session: "robot", onWithdrawn: { _ in
            if !duringConfirm {
                entered.set()
                _ = await release.wait(seconds: 10)
            }
        })
        let consumer = Consumer(sequence)
        consumers.append(consumer)
        let received = await until { consumer.ids == [id] }
        XCTAssertTrue(received)
        _ = try await lead.withdraw(id: id)
        if duringConfirm {
            let stalled = try await until { try fake.command("stalled") as? Bool == true }
            XCTAssertTrue(stalled)
            let bodies = try fake.bodies("mark_read")
            XCTAssertEqual(bodies.first?["withdrawn"] as? [String], [id])
        } else {
            let reached = await entered.wait(seconds: 5)
            XCTAssertTrue(reached)
        }
        let marksBeforeStop = duringConfirm ? 1 : 0
        XCTAssertEqual(try fake.calls("mark_read"), marksBeforeStop)

        if closing {
            robot.close()
        } else {
            consumer.task.cancel()
        }
        release.set()
        let ended = await until { consumer.isFinished }
        XCTAssertTrue(ended)
        XCTAssertNil(consumer.error)
        XCTAssertEqual(consumer.ids, [id])
        XCTAssertEqual(try fake.calls("mark_read"), marksBeforeStop)
        XCTAssertEqual(robot.unacked(), [id])

        let probe = try await box(credentials: robot.credentials)
        let reply = try await probe.call("POST", "read", body: ["withdrawals": true])
        let notices = try XCTUnwrap(reply["withdrawn"] as? [[String: String]])
        XCTAssertEqual(notices, [["id": id]])
    }

    func testWithdrawalRemovesAnUnreachableID() async throws {
        let lead = try await box("lead@owner")
        let first = try await lead.send(to: ["robot"], text: "first").id
        let hidden = try await lead.send(to: ["robot"], text: "hidden").id
        try fake.markSeen()
        var timing = fastTiming()
        timing.readBatch = 1
        let robot = try await box(timing: timing)
        let notices = Collected<String>()
        let consumer = Consumer(try robot.messages(session: "robot", onWithdrawn: { notices.append($0) }))
        consumers.append(consumer)
        let blocked = await until { robot.unreachable?.highestID == hidden && consumer.ids == [first] }
        XCTAssertTrue(blocked)
        _ = try await lead.withdraw(id: hidden)
        let removed = await until { robot.unreachable == nil && notices.all == [hidden] }
        XCTAssertTrue(removed)
        XCTAssertEqual(consumer.ids, [first])
    }

    func testMissingWithdrawnWarnsOncePerMinuteAndKeepsReceiving() async throws {
        let clock = Locked(0.0)
        let warnings = Collected<String>()
        var hooks = Hooks()
        hooks.continuousNow = { clock.withLock { $0 } }
        hooks.log = { level, line in
            if level == .warning && line.contains("missing withdrawn") { warnings.append(line) }
        }
        try fake.set("old_server", true)
        let robot = try await box(hooks: hooks)
        let sequence = try robot.messages(session: "robot", onWithdrawn: { _ in })
        let consumer = Consumer(sequence)
        consumers.append(consumer)
        let first = try send("lead@owner", "robot@owner", "first")
        let initiallyReceived = await until { consumer.ids == [first] }
        XCTAssertTrue(initiallyReceived)
        XCTAssertEqual(warnings.all.count, 1)
        XCTAssertFalse(robot.withdrawalsSupported)

        clock.withLock { $0 = 59 }
        let second = try send("lead@owner", "robot@owner", "second")
        let stillReceiving = await until { consumer.ids == [first, second] }
        XCTAssertTrue(stillReceiving)
        XCTAssertEqual(warnings.all.count, 1)

        clock.withLock { $0 = 60 }
        let warnedAgain = await until { warnings.all.count == 2 }
        XCTAssertTrue(warnedAgain)
        try fake.set("old_server", false)
        let restored = await until { robot.withdrawalsSupported }
        XCTAssertTrue(restored)
        XCTAssertEqual(warnings.all.count, 2)
    }

    func testActivityRestoredAfterOutageAndLostLeaseAndCleared() async throws {
        let robot = try await box()
        try await robot.setActivity("working")
        XCTAssertEqual(try fake.calls("activity"), 0)
        _ = try consume(robot)
        let initial = try await until { try fake.waiters() > 0 }
        XCTAssertTrue(initial)
        let directory = try await robot.list()
        XCTAssertEqual(directory.agents.first { $0.address == robot.address }?.activity, "working")

        try fake.set("drop_wait", 1)
        let restored = try await until { try fake.calls("activity") >= 2 && fake.waiters() > 0 }
        XCTAssertTrue(restored)
        XCTAssertGreaterThanOrEqual(try fake.calls("join"), 2)
        try fake.command("expire_session", ["address": robot.address, "session": "robot"])
        try await robot.setActivity("waiting")
        let rejoined = try await until { try fake.calls("activity") >= 4 && fake.waiters() > 0 }
        XCTAssertTrue(rejoined)
        let active = try await robot.list()
        XCTAssertEqual(active.agents.first { $0.address == robot.address }?.activity, "waiting")
        try await robot.setActivity(nil)
        let cleared = try await robot.list()
        XCTAssertNil(cleared.agents.first { $0.address == robot.address }?.activity)
        XCTAssertTrue(try fake.bodies("activity").last?["activity"] is NSNull)
    }

    func testActivityRestoredWhenAWaitStartedSixtySecondsAgo() async throws {
        let clock = Locked(0.0)
        var hooks = Hooks()
        hooks.continuousNow = { clock.withLock { $0 } }
        let robot = try await box(hooks: hooks)
        try await robot.setActivity("idle")
        _ = try consume(robot)
        let waiting = try await until { try fake.waiters() > 0 }
        XCTAssertTrue(waiting)
        clock.withLock { $0 = 60 }
        let restored = try await until { try fake.calls("activity") == 2 && fake.waiters() > 0 }
        XCTAssertTrue(restored)
        XCTAssertEqual(try fake.calls("join"), 2)
        XCTAssertEqual(try fake.bodies("activity").last?["activity"] as? String, "idle")
    }
}
