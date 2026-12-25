import Foundation
import XCTest
@testable import AgentMailboxClient

/// tests/fake_mailbox.py, run by swift/Tests/fake_server.py as a child process and driven over
/// its stdin and stdout. `python3` comes from PATH; set AGENT_MAILBOX_PYTHON to use another.
/// The child exits when its stdin closes: on `stop()`, or when this process ends.
final class FakeServer: @unchecked Sendable {
    let url: URL
    private let process = Process()
    private let input = Pipe()
    private let output = Pipe()
    private let lock = NSLock()
    private var buffer = Data()

    init() throws {
        let tests = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        let script = tests.appendingPathComponent("fake_server.py").path
        let python = ProcessInfo.processInfo.environment["AGENT_MAILBOX_PYTHON"] ?? "python3"
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = [python, "-B", script]
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        process.environment = environment
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.standardError
        let started = Date()
        try process.run()
        let first = try FakeServer.readLine(output.fileHandleForReading, &buffer)
        FakeServer.reportIfSlow("start", since: started)
        guard let object = try JSONSerialization.jsonObject(with: first) as? [String: Any],
              let text = object["url"] as? String, let url = URL(string: text) else {
            throw FakeError("the fake server did not start")
        }
        self.url = url
    }

    struct FakeError: Error, CustomStringConvertible {
        let description: String

        init(_ description: String) {
            self.description = description
        }
    }

    private static func readLine(_ handle: FileHandle, _ buffer: inout Data) throws -> Data {
        while true {
            if let end = buffer.firstIndex(of: UInt8(ascii: "\n")) {
                let line = buffer[buffer.startIndex..<end]
                buffer = Data(buffer[buffer.index(after: end)...])
                return Data(line)
            }
            let chunk = handle.availableData
            if chunk.isEmpty {
                throw FakeError("the fake server exited")
            }
            buffer.append(chunk)
        }
    }

    @discardableResult
    func command(_ op: String, _ arguments: [String: Any] = [:]) throws -> Any? {
        var request = arguments
        request["op"] = op
        let data = try JSONSerialization.data(withJSONObject: request) + Data("\n".utf8)
        lock.lock()
        defer { lock.unlock() }
        input.fileHandleForWriting.write(data)
        let line = try FakeServer.readLine(output.fileHandleForReading, &buffer)
        guard let answer = try JSONSerialization.jsonObject(with: line) as? [String: Any] else {
            throw FakeError("unreadable answer from the fake server")
        }
        if answer["ok"] as? Bool != true {
            throw FakeError("fake server: \(answer["error"] ?? "?")")
        }
        let value = answer["value"]
        return value is NSNull ? nil : value
    }

    /// One stderr line when a start or stop of the fake takes over 2 seconds; silent otherwise.
    private static func reportIfSlow(_ phase: String, since start: Date) {
        let seconds = Date().timeIntervalSince(start)
        if seconds > 2 {
            FileHandle.standardError.write(Data("fake server: slow \(phase) (\(String(format: "%.1f", seconds)) s)\n".utf8))
        }
    }

    func stop() {
        let started = Date()
        defer { FakeServer.reportIfSlow("stop", since: started) }
        try? input.fileHandleForWriting.close()
        let deadline = Date().addingTimeInterval(5)
        while process.isRunning && Date() < deadline {
            usleep(10_000)
        }
        if process.isRunning {
            process.terminate()
        }
    }

    // Shorthands

    func register(_ address: String) throws {
        try command("register", ["address": address])
    }

    func code(_ address: String) throws -> String {
        try command("code", ["address": address]) as! String
    }

    @discardableResult
    func send(from: String, to: [String], text: String) throws -> String {
        try command("send", ["from": from, "to": to, "text": text]) as! String
    }

    func set(_ name: String, _ value: Any) throws {
        try command("set", ["name": name, "value": value])
    }

    func get(_ name: String) throws -> Any? {
        try command("get", ["name": name])
    }

    func calls(_ route: String) throws -> Int {
        try command("calls", ["route": route]) as! Int
    }

    func bodies(_ route: String) throws -> [[String: Any]] {
        try command("bodies", ["route": route]) as! [[String: Any]]
    }

    func unread(_ address: String = "robot@owner") throws -> Int {
        try command("unread", ["address": address]) as! Int
    }

    func waiters() throws -> Int {
        try command("waiters") as! Int
    }

    func markSeen(_ address: String = "robot@owner") throws {
        try command("mark_seen", ["address": address])
    }

    func reply(_ status: Int, _ body: String, headers: [String: String] = [:]) throws -> URL {
        URL(string: try command("reply", ["status": status, "body": body, "headers": headers]) as! String)!
    }

    func silent() throws -> URL {
        URL(string: try command("silent") as! String)!
    }
}

/// Times like the Python suite's FAST: short timeouts and backoffs, so failures show quickly.
func fastTiming() -> Timing {
    var timing = Timing()
    timing.waitTimeout = 5
    timing.requestTimeout = 5
    timing.offlineBase = 0.05
    timing.offlineCap = 0.2
    timing.updatingBase = 0.1
    timing.updatingCap = 0.3
    return timing
}

/// A thread-safe list, for what callbacks and consumers see.
final class Collected<Element: Sendable>: @unchecked Sendable {
    private let lock = NSLock()
    private var items: [Element] = []

    func append(_ item: Element) {
        lock.lock()
        items.append(item)
        lock.unlock()
    }

    var all: [Element] {
        lock.lock()
        defer { lock.unlock() }
        return items
    }
}

/// Polls `condition` every 10 ms until it holds or `seconds` pass.
func until(_ seconds: Double = 5, _ condition: () throws -> Bool) async rethrows -> Bool {
    let deadline = Date().addingTimeInterval(seconds)
    while Date() < deadline {
        if try condition() {
            return true
        }
        try? await Task.sleep(nanoseconds: 10_000_000)
    }
    return try condition()
}

/// Consumes a Messages sequence on its own task, collecting what it yields and how it ended.
final class Consumer: @unchecked Sendable {
    let messages = Collected<Message>()
    private let lock = NSLock()
    private var ending: Error?
    private var finished = false
    private(set) var task: Task<Void, Never>!

    /// `handle` runs for each message before the next is asked for.
    init(_ sequence: Messages, handle: (@Sendable (Message) async -> Void)? = nil) {
        task = Task { [messages] in
            do {
                for try await message in sequence {
                    messages.append(message)
                    await handle?(message)
                }
                self.end(nil)
            } catch {
                self.end(error)
            }
        }
    }

    private func end(_ error: Error?) {
        lock.lock()
        ending = error
        finished = true
        lock.unlock()
    }

    var ids: [String] {
        messages.all.map(\.id)
    }

    var isFinished: Bool {
        lock.lock()
        defer { lock.unlock() }
        return finished
    }

    var error: Error? {
        lock.lock()
        defer { lock.unlock() }
        return ending
    }
}

class FakeCase: XCTestCase {
    var fake: FakeServer!
    var mailboxes: [Mailbox] = []
    var consumers: [Consumer] = []
    var tmp: URL!

    override func setUpWithError() throws {
        fake = try FakeServer()
        for address in ["robot@owner", "lead@owner", "one@owner", "guest@other"] {
            try fake.register(address)
        }
        tmp = FileManager.default.temporaryDirectory.appendingPathComponent("amc-\(UUID().uuidString)")
    }

    override func tearDownWithError() throws {
        for consumer in consumers {
            consumer.task.cancel()
        }
        for mailbox in mailboxes {
            mailbox.close()
        }
        fake.stop()
        try? FileManager.default.removeItem(at: tmp)
    }

    func creds(_ address: String = "robot@owner") async throws -> Credentials {
        try await redeem(url: fake.url, code: try fake.code(address), kind: "robot")
    }

    func box(_ address: String = "robot@owner", credentials: Credentials? = nil, timing: Timing = fastTiming(),
             hooks: Hooks = Hooks()) async throws -> Mailbox {
        var credentials = credentials
        if credentials == nil {
            credentials = try await creds(address)
        }
        guard let credentials else {
            throw FakeServer.FakeError("no credentials")
        }
        let mailbox = try Mailbox(credentials: credentials, kind: "robot", displayName: nil, timing: timing, hooks: hooks)
        mailboxes.append(mailbox)
        return mailbox
    }

    func consume(_ mailbox: Mailbox, session: String = "robot", onState: (@Sendable (ConnectionState) -> Void)? = nil,
                 handle: (@Sendable (Message) async -> Void)? = nil) throws -> Consumer {
        let consumer = Consumer(try mailbox.messages(session: session, onState: onState), handle: handle)
        consumers.append(consumer)
        return consumer
    }

    func send(_ from: String, _ to: String, _ text: String) throws -> String {
        try fake.send(from: from, to: [to], text: text)
    }

    func assertKind(_ kind: MailboxError.Kind, _ body: () async throws -> Void,
                    file: StaticString = #filePath, line: UInt = #line) async -> MailboxError? {
        do {
            try await body()
            XCTFail("no error; expected \(kind)", file: file, line: line)
        } catch let error as MailboxError {
            XCTAssertEqual(error.kind, kind, "\(error)", file: file, line: line)
            return error
        } catch {
            XCTFail("expected a MailboxError \(kind), got \(error)", file: file, line: line)
        }
        return nil
    }
}
