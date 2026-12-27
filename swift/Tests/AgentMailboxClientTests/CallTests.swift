import Foundation
import XCTest
@testable import AgentMailboxClient

final class ErrorTests: FakeCase {
    func testEachStatusMapsToItsError() async throws {
        let cases: [(Int, String?, MailboxError.Kind)] = [
            (400, "invalid", .invalid), (401, "unauthorized", .revoked), (403, "refused", .refused),
            (404, "unknown_address", .refused), (409, "in_use", .inUse), (413, "too_large", .refused),
            (429, "recipient_full", .refused), (429, "daily_limit", .refused), (503, "updating", .updating),
            (503, "unavailable", .offline), (500, "internal", .offline), (502, nil, .offline),
            (507, "storage_full", .refused), (418, nil, .refused),
        ]
        for (status, code, kind) in cases {
            var body = "<html>"
            if let code {
                body = String(data: try JSONSerialization.data(withJSONObject: ["error": code, "message": "\(code) for secret-token"]),
                              encoding: .utf8)!
            }
            let server = try fake.reply(status, body)
            let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "secret-token"),
                                      timing: fastTiming())
            mailboxes.append(mailbox)
            let error = await assertKind(kind) {
                _ = try await mailbox.list()
            }
            XCTAssertEqual(error?.status, status)
            XCTAssertFalse(String(describing: error).contains("secret-token"))
            XCTAssertFalse((error?.message ?? "").contains("secret-token"))
            if kind == .refused, let code {
                XCTAssertEqual(error?.code, code)
                XCTAssertTrue(error?.message.contains(code) == true)
            }
        }
        for body in ["[]", "{", "\u{FFFD}"] {
            let server = try fake.reply(200, body)
            let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "t"),
                                      timing: fastTiming())
            mailboxes.append(mailbox)
            _ = await assertKind(.offline) {
                _ = try await mailbox.list()
            }
        }
    }

    func testAnErrorCodeCarryingASecretOrOddCharactersIsDropped() async throws {
        for code in ["plainsecret", "token plainsecret", "Bearer plainsecret", String(repeating: "x", count: 65), "bad\ncode"] {
            let body = String(data: try JSONSerialization.data(withJSONObject: ["error": code]), encoding: .utf8)!
            let server = try fake.reply(418, body)
            let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "plainsecret"),
                                      timing: fastTiming())
            mailboxes.append(mailbox)
            let error = await assertKind(.refused) {
                _ = try await mailbox.list()
            }
            XCTAssertNil(error?.code, code)
            XCTAssertFalse(String(describing: error).contains("plainsecret"))
            XCTAssertTrue(error?.message.contains("HTTP 418") == true)
        }
    }

    func testTimingIsCheckedAndTheHoldIsSentAsPlainDecimals() async throws {
        let credentials = try await creds()
        let edits: [(inout Timing) -> Void] = [
            { $0.hold = 0 }, { $0.hold = -1 }, { $0.hold = .nan }, { $0.hold = .infinity }, { $0.waitTimeout = 0 },
            { $0.offlineCap = -0.5 }, { $0.readBatch = 0 }, { $0.readBatch = 101 }, { $0.sendAttempts = 0 },
            { $0.wakeCheck = 0 },
        ]
        for edit in edits {
            var timing = Timing()
            edit(&timing)
            XCTAssertThrowsError(try Mailbox(credentials: credentials, timing: timing)) { error in
                XCTAssertEqual((error as? MailboxError)?.kind, .invalid)
            }
        }
        var timing = fastTiming()
        timing.hold = 1e-05
        XCTAssertEqual(timing.holdText, "0.00001")
        timing.hold = 50
        XCTAssertEqual(timing.holdText, "50")
        timing.hold = 0.3
        XCTAssertEqual(timing.holdText, "0.3")
        timing.hold = 1e-05
        let mailbox = try await box(credentials: credentials, timing: timing)
        let consumer = try consume(mailbox)
        let waited = try await until { try self.fake.calls("wait") >= 2 }
        XCTAssertTrue(waited)
        let holds = Set(try fake.bodies("wait").compactMap { $0["hold"] as? String })
        XCTAssertEqual(holds, ["0.00001"])
        XCTAssertNil(consumer.error)
    }

    func testBackoffStaysWithinItsCaps() {
        let timing = Timing()
        XCTAssertEqual(timing.hold, 50)
        XCTAssertEqual(timing.waitTimeout, 55)
        XCTAssertEqual(timing.readBatch, 100)
        for failures in 1..<30 {
            let cap = min(60, pow(2, Double(failures - 1)))
            XCTAssertEqual(timing.offlineDelay(failures, random: 1), cap)
            XCTAssertEqual(timing.offlineDelay(failures, random: 0), 0)
            let low = min(300, 60 * pow(2, Double(failures - 1)))
            let delay = timing.updatingDelay(failures, random: Double.random(in: 0..<1))
            XCTAssertTrue(low <= delay && delay <= low * 1.2 && low * 1.2 <= 360)
        }
        XCTAssertEqual(timing.updatingDelay(1, random: 0), 60)
    }
}

final class SendTests: FakeCase {
    func testSendListAndClientChecks() async throws {
        let mailbox = try await box()
        let result = try await mailbox.send(to: ["one", "lead@owner"], text: "hello")
        XCTAssertEqual(result.recipients.map(\.address), ["one@owner", "lead@owner"])
        let long = try await mailbox.send(to: ["one"], text: String(repeating: "x", count: 16384))
        XCTAssertEqual(long.id, "0000000000000002")
        let listing = try await mailbox.list()
        XCTAssertEqual(listing.unread, 0)
        XCTAssertTrue(listing.agents.map(\.address).contains("one@owner"))
        let bad: [([String], String)] = [([], "t"), (Array(repeating: "a", count: 21), "t"), (["a@b@c"], "t"), ([""], "t"),
                                         (["one"], " \n"), (["one"], String(repeating: "x", count: 16385))]
        for (to, text) in bad {
            _ = await assertKind(.invalid) {
                _ = try await mailbox.send(to: to, text: text)
            }
        }
        _ = await assertKind(.invalid) {
            _ = try await mailbox.send(to: ["one"], text: "t", clientID: " ")
        }
        XCTAssertEqual(try fake.calls("send"), 2)
        let unknown = await assertKind(.refused) {
            _ = try await mailbox.send(to: ["nobody"], text: "t")
        }
        XCTAssertEqual(unknown?.code, "unknown_address")
        XCTAssertNotNil(unknown?.clientID)
    }

    func testALostSendResponseIsRetriedWithTheSameClientID() async throws {
        let mailbox = try await box()
        try fake.set("drop_send", true)
        let result = try await mailbox.send(to: ["one"], text: "hello")
        XCTAssertEqual(result.id, "0000000000000001")
        let ids = Set(try fake.bodies("send").compactMap { $0["client_id"] as? String })
        XCTAssertEqual(ids.count, 1)
        XCTAssertEqual(try fake.calls("send"), 2)
        XCTAssertEqual(try fake.unread("one@owner"), 1)
    }

    func testASendAnswerWithoutAnIDIsAnErrorThatCarriesTheClientID() async throws {
        for body in ["{}", "{\"id\": 7, \"recipients\": []}", "{\"id\": \"0000000000000001\"}"] {
            let server = try fake.reply(200, body)
            let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "t"),
                                      timing: fastTiming())
            mailboxes.append(mailbox)
            let error = await assertKind(.offline) {
                _ = try await mailbox.send(to: ["one"], text: "hello", clientID: "mine")
            }
            XCTAssertEqual(error?.clientID, "mine")
            let requests = try fake.command("reply_requests", ["url": server.absoluteString]) as! [String]
            XCTAssertEqual(requests.count, mailbox.timing.sendAttempts)
        }
    }

    func testAHugeAckIsSplitBelowTheBodyLimit() async throws {
        let mailbox = try await box()
        var sent: [String] = []
        for index in 0..<3 {
            sent.append(try send("lead@owner", "robot", "m\(index)"))
        }
        _ = try await mailbox.read()
        let ids = (100..<20100).map { String(format: "%016ld", $0) } + sent + sent  // about 400 KB as one body
        let marked = try await mailbox.ack(ids)
        XCTAssertEqual(marked, 3)
        XCTAssertEqual(try fake.unread(), 0)
        let bodies = try fake.bodies("mark_read").map { $0["ids"] as! [String] }
        XCTAssertGreaterThan(bodies.count, 1)
        XCTAssertEqual(bodies.flatMap { $0 }.sorted(), Array(Set(ids)).sorted())
        for body in bodies {
            XCTAssertLessThan(try JSONSerialization.data(withJSONObject: ["ids": body]).count, 128 * 1024)
        }
        let none = try await mailbox.ack([])
        XCTAssertEqual(none, 0)
    }

    func testAnAckAnsweredWithoutAnIntegerMarkedIsOfflineAndRetried() async throws {
        for body in ["{}", "{\"marked\": \"1\"}"] {
            let server = try fake.reply(200, body)
            let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "t"),
                                      timing: fastTiming())
            mailboxes.append(mailbox)
            _ = await assertKind(.offline) {
                _ = try await mailbox.ack(["0000000000000001"])
            }
            let requests = try fake.command("reply_requests", ["url": server.absoluteString]) as! [String]
            XCTAssertEqual(requests.count, mailbox.timing.sendAttempts)
        }
    }

    func testAJSONNumberWithAFractionIsNotAnInteger() async throws {
        let answers: [(String, @Sendable (Mailbox) async throws -> Void)] = [
            ("{\"marked\": 1.0}", { _ = try await $0.ack(["0000000000000001"]) }),
            ("{\"messages\": [], \"remaining\": 0.0}", { _ = try await $0.read() }),
            ("{\"agents\": [], \"unread\": 2.0}", { _ = try await $0.list() }),
            ("{\"agents\": [], \"unread\": 1e0}", { _ = try await $0.list() }),
        ]
        for (body, call) in answers {
            let server = try fake.reply(200, body)
            let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "t"),
                                      timing: fastTiming())
            mailboxes.append(mailbox)
            let error = await assertKind(.offline) { try await call(mailbox) }
            XCTAssertEqual(error?.message, MailboxError.unreadable.message, body)
        }
        XCTAssertEqual(jsonInt(NSNumber(value: 3)), 3)
        XCTAssertNil(jsonInt(NSNumber(value: 3.0)))
        XCTAssertNil(jsonInt("3"))
    }

    func testALostAckResponseIsRetried() async throws {
        let mailbox = try await box()
        let consumer = try consume(mailbox)
        _ = try send("lead@owner", "robot", "hi")
        let got = await until { consumer.ids.count == 1 }
        XCTAssertTrue(got)
        try fake.set("drop_mark", true)
        try await mailbox.ack(consumer.ids)
        XCTAssertEqual(try fake.unread(), 0)
        XCTAssertEqual(try fake.calls("mark_read"), 2)
        XCTAssertEqual(mailbox.unacked(), [])
    }
}

final class CloseTests: FakeCase {
    func testEveryCallThatWouldMakeARequestThrowsClosedAfterClose() async throws {
        let mailbox = try await box()
        mailbox.close()
        _ = await assertKind(.closed) { _ = try await mailbox.send(to: ["one"], text: "t") }
        _ = await assertKind(.closed) { _ = try await mailbox.check(to: ["one"], text: "t") }
        _ = await assertKind(.closed) { _ = try await mailbox.list() }
        _ = await assertKind(.closed) { _ = try await mailbox.read() }
        _ = await assertKind(.closed) { _ = try await mailbox.ack(["0000000000000001"]) }
        _ = await assertKind(.closed) { _ = try mailbox.messages(session: "robot") }
        XCTAssertEqual(try fake.calls("send") + fake.calls("list") + fake.calls("read") + fake.calls("mark_read"), 0)
        XCTAssertEqual(try fake.calls("check"), 0)
    }

    func testCloseInterruptsCheckInFlight() async throws {
        var timing = fastTiming()
        timing.requestTimeout = 20
        let mailbox = try await box(timing: timing)
        try fake.command("check_next", ["delay": 15])
        let task = Task { try await mailbox.check(to: ["one"], text: "Draft") }
        defer { task.cancel() }
        let started = try await until { try fake.calls("check") == 1 }
        XCTAssertTrue(started)
        let before = ContinuousClock.now
        mailbox.close()
        _ = await assertKind(.closed) { _ = try await task.value }
        XCTAssertLessThan(ContinuousClock.now - before, .seconds(2))
        XCTAssertEqual(try fake.calls("check"), 1)
    }

    func testCloseEndsAnAckOnAHangingServerAndNoRequestLeavesAfterIt() async throws {
        let server = try fake.silent()
        var timing = fastTiming()
        timing.requestTimeout = 30
        let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "t"), timing: timing)
        mailboxes.append(mailbox)
        let outcome = Collected<MailboxError.Kind>()
        let task = Task {
            do {
                try await mailbox.ack(["0000000000000001"])
            } catch let error as MailboxError {
                outcome.append(error.kind)
            } catch {}
        }
        let connected = try await until { try (self.fake.command("silent_count", ["url": server.absoluteString]) as! Int) >= 1 }
        XCTAssertTrue(connected)
        let started = Date()
        mailbox.close()
        await task.value
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
        XCTAssertEqual(outcome.all, [.closed])
        try await Task.sleep(nanoseconds: 300_000_000)
        XCTAssertEqual(try fake.command("silent_count", ["url": server.absoluteString]) as! Int, 1)
    }

    func testCloseEndsASendBackoffWithClosedAndKeepsTheClientID() async throws {
        let credentials = try await creds()
        var timing = fastTiming()
        timing.offlineBase = 30
        timing.offlineCap = 30
        var hooks = Hooks()
        hooks.random = { 1 }
        let mailbox = try await box(credentials: credentials, timing: timing, hooks: hooks)
        try fake.set("send_responses", [500, 500, 500])
        let outcome = Collected<MailboxError>()
        let task = Task {
            do {
                _ = try await mailbox.send(to: ["one"], text: "hello", clientID: "kept")
            } catch let error as MailboxError {
                outcome.append(error)
            } catch {}
        }
        let first = try await until { try self.fake.calls("send") >= 1 }
        XCTAssertTrue(first)
        let started = Date()
        mailbox.close()
        await task.value
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
        XCTAssertEqual(outcome.all.map(\.kind), [.closed])
        XCTAssertEqual(outcome.all.first?.clientID, "kept")
        XCTAssertEqual(try fake.calls("send"), 1)
    }

    func testCloseFromACancelledTaskStillEndsTheLoopAndEveryRequest() async throws {
        try fake.set("hold", 30)
        let mailbox = try await box()
        let consumer = try consume(mailbox)
        let waiting = try await until { try self.fake.waiters() >= 1 }
        XCTAssertTrue(waiting)
        let closer = Task {
            withUnsafeCurrentTask { $0?.cancel() }
            mailbox.close()
        }
        closer.cancel()
        await closer.value
        let ended = await until(2) { consumer.isFinished }
        XCTAssertTrue(ended)
        let calls = try fake.calls("wait") + fake.calls("read")
        try await Task.sleep(nanoseconds: 500_000_000)
        XCTAssertEqual(try fake.calls("wait") + fake.calls("read"), calls)
        _ = await assertKind(.closed) { _ = try await mailbox.list() }
    }
}

final class CancelTests: FakeCase {
    /// Runs `body` on a task, cancels it once its request reached the hanging server, and
    /// returns what the task threw.
    func cancelInFlight(_ server: URL, _ body: @escaping @Sendable () async throws -> Void) async throws -> Error? {
        let before = try fake.command("silent_count", ["url": server.absoluteString]) as! Int
        let task = Task { () -> Error? in
            do {
                try await body()
                return nil
            } catch {
                return error
            }
        }
        let connected = try await until {
            try (self.fake.command("silent_count", ["url": server.absoluteString]) as! Int) > before
        }
        XCTAssertTrue(connected)
        let started = Date()
        task.cancel()
        let error = await task.value
        XCTAssertLessThan(Date().timeIntervalSince(started), 2)
        return error
    }

    func testCancellingTheCallerOfEveryCallThrowsCancellationError() async throws {
        let server = try fake.silent()
        var timing = fastTiming()
        timing.requestTimeout = 30
        let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "t"), timing: timing)
        mailboxes.append(mailbox)
        let calls: [(String, @Sendable () async throws -> Void)] = [
            ("list", { _ = try await mailbox.list() }),
            ("read", { _ = try await mailbox.read() }),
            ("send", { _ = try await mailbox.send(to: ["one"], text: "t") }),
            ("ack", { _ = try await mailbox.ack(["0000000000000001"]) }),
            ("redeem", { _ = try await redeem(url: server, code: "c", kind: "robot") }),
        ]
        for (name, call) in calls {
            let error = try await cancelInFlight(server, call)
            XCTAssertTrue(error is CancellationError, "\(name) threw \(String(describing: error))")
        }
    }

    func testACallFromAnAlreadyCancelledTaskThrowsCancellationError() async throws {
        let mailbox = try await box()
        let calls: [(String, @Sendable () async throws -> Void)] = [
            ("read", { _ = try await mailbox.read() }),
            ("check", { _ = try await mailbox.check(to: ["one"], text: "Draft") }),
        ]
        for (name, call) in calls {
            let task = Task { () -> Error? in
                withUnsafeCurrentTask { $0?.cancel() }
                do {
                    try await call()
                    return nil
                } catch {
                    return error
                }
            }
            let error = await task.value
            XCTAssertTrue(error is CancellationError, "\(name) threw \(String(describing: error))")
        }
        XCTAssertEqual(try fake.calls("check"), 0)
    }
}

final class ResponseLimitTests: FakeCase {
    /// A list() against a server whose 200 body never ends: the call must end promptly once
    /// the limit is passed, long before the request timeout.
    func assertStopsPromptly(size: Int, length: Int?, file: StaticString = #filePath, line: UInt = #line) async throws {
        var arguments: [String: Any] = ["size": size]
        if let length {
            arguments["length"] = length
        }
        let server = URL(string: try fake.command("flood", arguments) as! String)!
        var timing = fastTiming()
        timing.requestTimeout = 10
        let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "t"), timing: timing)
        mailboxes.append(mailbox)
        let started = Date()
        let error = await assertKind(.offline, { _ = try await mailbox.list() }, file: file, line: line)
        XCTAssertLessThan(Date().timeIntervalSince(started), 5, file: file, line: line)
        XCTAssertEqual(error?.message, "the mailbox server's response is too large", file: file, line: line)
    }

    func testABodyOverTheLimitIsStoppedWhileItArrives() async throws {
        try await assertStopsPromptly(size: maxResponseBytes + 1, length: nil)
    }

    func testADeclaredLengthOverTheLimitIsRefusedBeforeTheBody() async throws {
        try await assertStopsPromptly(size: 10, length: maxResponseBytes + 1)
    }

    func testABodyAtTheLimitIsReadWhole() async throws {
        let body = "{\"agents\": [], \"unread\": 0}"
        let padded = body + String(repeating: " ", count: maxResponseBytes - body.utf8.count)
        let server = try fake.reply(200, padded)
        let mailbox = try Mailbox(credentials: Credentials(url: server, address: "robot@owner", token: "t"),
                                  timing: fastTiming())
        mailboxes.append(mailbox)
        let directory = try await mailbox.list()
        XCTAssertEqual(directory.unread, 0)
    }
}
