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

    func testOutboxResendsEntriesWithAndWithoutFeatures() async throws {
        let credentials = try await creds()
        var timing = fastTiming()
        timing.sendAttempts = 1
        var hooks = Hooks()
        hooks.before = { route in
            if route == "send" { throw MailboxError.offline }
        }
        let original = try Mailbox(credentials: credentials, kind: "robot", displayName: nil, timing: timing,
                                   hooks: hooks, stateDirectory: tmp)
        let lead = try await box("lead@owner")
        let parent = try await lead.send(to: ["robot"], text: "question")
        _ = await assertKind(.offline) { _ = try await original.send(to: ["lead"], text: "plain", clientID: "old") }
        _ = await assertKind(.offline) {
            _ = try await original.send(to: ["lead"], text: "urgent", clientID: "new", urgency: .urgent, re: parent.id)
        }
        original.close()
        let restarted = try Mailbox(credentials: credentials, timing: timing, stateDirectory: tmp)
        defer { restarted.close() }
        try fake.set("old_server", true)
        _ = await assertKind(.unsupported) { _ = try await restarted.resendOutbox() }
        _ = await assertKind(.unsupported) {
            _ = try await restarted.send(to: ["lead"], text: "rejected", clientID: "fresh", urgency: .normal)
        }
        try fake.set("old_server", false)
        let resent = try await restarted.resendOutbox()
        XCTAssertEqual(resent.count, 1)
        let empty = try await restarted.resendOutbox()
        XCTAssertTrue(empty.isEmpty)
        let bodies = try fake.bodies("send").filter { ["old", "new", "fresh"].contains($0["client_id"] as? String ?? "") }
        XCTAssertEqual(bodies.compactMap { $0["client_id"] as? String }, ["old", "new"])
        XCTAssertNil(bodies.first?["urgency"])
        XCTAssertNil(bodies.first?["re"])
        XCTAssertEqual(bodies.last?["urgency"] as? String, "urgent")
        XCTAssertEqual(bodies.last?["re"] as? String, parent.id)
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

    func testStateFileWriteFailureDuringConfirmationDoesNotEndIteration() async throws {
        let lead = try await box("lead@owner")
        let credentials = try await creds()
        let warnings = Collected<String>()
        var hooks = Hooks()
        hooks.log = { level, line in
            if level == .warning { warnings.append(line) }
        }
        let robot = try Mailbox(credentials: credentials, kind: "robot", displayName: nil, timing: fastTiming(),
                                hooks: hooks, stateDirectory: tmp)
        mailboxes.append(robot)
        let consumer = Consumer(try robot.messages(session: "robot", onWithdrawn: { _ in }))
        consumers.append(consumer)
        let id = try await lead.send(to: ["robot"], text: "first").id
        let received = await until { consumer.ids == [id] }
        XCTAssertTrue(received)
        let file = tmp.appendingPathComponent("state.json")
        try FileManager.default.removeItem(at: file)
        try FileManager.default.createDirectory(at: file, withIntermediateDirectories: false)

        _ = try await lead.withdraw(id: id)
        let warned = await until { warnings.all.contains { $0.contains("after confirming withdrawal") } }
        XCTAssertTrue(warned)
        XCTAssertTrue(robot.unacked().isEmpty)
        let next = try await lead.send(to: ["robot"], text: "second").id
        let continued = await until { consumer.ids == [id, next] }
        XCTAssertTrue(continued)
        let state = try await lead.delivery(id: id)
        XCTAssertNotNil(state.recipients.first?.noticeConfirmedAt)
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
