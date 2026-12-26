import Foundation
import XCTest
@testable import AgentMailboxClient

final class LoginTests: FakeCase {
    func testRedeemSaveAndLoadWriteTheThreeKeys0600InA0700Folder() async throws {
        let credentials = try await creds()
        XCTAssertEqual(credentials.url, fake.url)
        XCTAssertEqual(credentials.address, "robot@owner")
        let file = tmp.appendingPathComponent("new").appendingPathComponent("robot.json")
        try credentials.save(to: file)
        let manager = FileManager.default
        let folderMode = try manager.attributesOfItem(atPath: file.deletingLastPathComponent().path)[.posixPermissions]
        let fileMode = try manager.attributesOfItem(atPath: file.path)[.posixPermissions]
        XCTAssertEqual((folderMode as? NSNumber)?.intValue, 0o700)
        XCTAssertEqual((fileMode as? NSNumber)?.intValue, 0o600)
        let object = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: String]
        XCTAssertEqual(object, ["url": fake.url.absoluteString, "address": "robot@owner", "token": credentials.token])
        XCTAssertEqual(try Credentials.load(from: file), credentials)
        XCTAssertEqual(try manager.contentsOfDirectory(atPath: file.deletingLastPathComponent().path), ["robot.json"])
        for text in [String(describing: credentials), String(reflecting: credentials), "\(credentials)"] {
            XCTAssertFalse(text.contains(credentials.token), text)
        }
        var dumped = ""
        dump(credentials, to: &dumped)
        XCTAssertFalse(dumped.contains(credentials.token), dumped)
    }

    func testLoadIgnoresExtraKeysAndRefusesMissingOnes() throws {
        let file = tmp.appendingPathComponent("robot.json")
        try FileManager.default.createDirectory(at: tmp, withIntermediateDirectories: true)
        let good: [String: Any] = ["url": fake.url.absoluteString + "/", "address": "robot@owner", "token": "t", "note": 1]
        try JSONSerialization.data(withJSONObject: good).write(to: file)
        XCTAssertEqual(try Credentials.load(from: file), try Credentials(url: fake.url, address: "robot@owner", token: "t"))
        let bad: [Any] = [["url": fake.url.absoluteString, "address": "robot@owner"], ["x"],
                          ["url": 1, "address": "a", "token": "t"]]
        for value in bad {
            try JSONSerialization.data(withJSONObject: value).write(to: file)
            XCTAssertThrowsError(try Credentials.load(from: file)) { error in
                XCTAssertEqual((error as? MailboxError)?.kind, .invalid)
            }
        }
    }

    func testHttpIsRefusedOutsideLocalhostAndOnlyOriginsAreAccepted() async throws {
        for text in ["http://example.com", "http://10.0.0.1:8080", "ftp://localhost", "https://h/path", "https://user@h",
                     "https://h?q", "https://h#f", "localhost", "https://h:0"] {
            guard let url = URL(string: text) else {
                continue
            }
            let error = await assertKind(.invalid) {
                _ = try await redeem(url: url, code: "code", kind: "robot")
            }
            XCTAssertNotNil(error, text)
        }
        for text in ["https://example.com", "https://example.com:8443/", "http://localhost:1", "http://127.0.0.1"] {
            let credentials = try Credentials(url: URL(string: text)!, address: "a@b", token: "t")
            XCTAssertEqual(credentials.url.absoluteString, text.hasSuffix("/") ? String(text.dropLast()) : text)
        }
        XCTAssertEqual(try fake.calls("redeem"), 0)
    }

    func testSchemeAndHostCompareCaseInsensitively() async throws {
        for text in ["HTTPS://h.example", "Https://H.Example:8443", "http://LOCALHOST:1", "HTTP://localhost",
                     "HTTP://127.0.0.1:1"] {
            let credentials = try Credentials(url: URL(string: text)!, address: "a@b", token: "t")
            XCTAssertEqual(credentials.url.absoluteString, text)
        }
        let error = await assertKind(.invalid) {
            _ = try Credentials(url: URL(string: "HTTP://Example.com")!, address: "a@b", token: "t")
        }
        XCTAssertNotNil(error)
        // A mixed-case origin still reaches the server.
        let upper = URL(string: fake.url.absoluteString.replacingOccurrences(of: "http://", with: "HTTP://"))!
        let credentials = try await redeem(url: upper, code: try fake.code("robot@owner"), kind: "robot")
        let mailbox = try await box(credentials: credentials)
        let directory = try await mailbox.list()
        XCTAssertEqual(directory.unread, 0)
    }

    func testRedirectsAreRefused() async throws {
        let code = try fake.code("robot@owner")
        let server = try fake.reply(307, "", headers: ["Location": fake.url.absoluteString + "/api/redeem"])
        let error = await assertKind(.refused) {
            _ = try await redeem(url: server, code: code, kind: "robot")
        }
        XCTAssertEqual(error?.status, 307)
        XCTAssertEqual(error?.code, "redirect")
        XCTAssertEqual(try fake.calls("redeem"), 0)
    }

    func testAUsedCodeAndALostRedeemResponse() async throws {
        let code = try fake.code("robot@owner")
        _ = try await redeem(url: fake.url, code: code, kind: "robot")
        let used = await assertKind(.revoked) {
            _ = try await redeem(url: self.fake.url, code: code, kind: "robot")
        }
        XCTAssertTrue(used?.message.contains("new code") == true)
        XCTAssertFalse(String(describing: used).contains(code))
        let server = try fake.reply(200, "{")
        let lost = await assertKind(.offline) {
            _ = try await redeem(url: server, code: "c", kind: "robot")
        }
        XCTAssertTrue(lost?.message.contains("new code") == true)
    }

    func testRedeemRejectsInvalidBearerTokensWithoutOverwritingCredentials() async throws {
        let existing = try await creds()
        let file = tmp.appendingPathComponent("robot.json")
        for token in ["emoji😀", "line\nbreak", "has space", "has:colon", "a=b", "==="] {
            try existing.save(to: file)
            let original = try Data(contentsOf: file)
            let reply = try JSONSerialization.data(withJSONObject: ["token": token, "address": existing.address])
            let server = try fake.reply(200, String(decoding: reply, as: UTF8.self))
            let error = await assertKind(.offline) {
                let replacement = try await redeem(url: server, code: "code", kind: "robot")
                try replacement.save(to: file)
            }
            XCTAssertTrue(error?.message.contains("could not read") == true)
            XCTAssertTrue(try Data(contentsOf: file) == original, "malformed redeem reply overwrote credentials")
        }

        let valid = "Az09-._~+/=="
        let reply = try JSONSerialization.data(withJSONObject: ["token": valid, "address": existing.address])
        let server = try fake.reply(200, String(decoding: reply, as: UTF8.self))
        let credentials = try await redeem(url: server, code: "code", kind: "robot")
        XCTAssertEqual(credentials.token, valid)
    }

    func testRedeemTimesOutDuringTricklingResponse() async throws {
        let server = try XCTUnwrap(fake.command("reply", [
            "status": 200, "body": #"{"address":"robot@owner","token":"example"}"#, "byte_interval": 0.06,
        ]) as? String)
        let url = try XCTUnwrap(URL(string: server))
        let started = ContinuousClock.now
        _ = await assertKind(.offline) {
            _ = try await redeem(url: url, code: "code", kind: "robot", timeout: 0.7)
        }
        XCTAssertLessThan(started.duration(to: .now), .seconds(1.5), "redeem exceeded its overall deadline")
        let requests = try fake.command("reply_requests", ["url": server]) as? [String]
        XCTAssertEqual(requests, ["/api/redeem"])
    }

    func testControlCharactersInCredentialsAreInvalid() throws {
        let url = fake.url.absoluteString
        let cases: [(String, String, String)] = [
            (url, "robot@owner", "s3cr3t\r\nX-Evil: 1"), (url, "robot@owner", "s3cr3t\n"), (url, "robot@owner\r", "s3cr3t"),
            (url, "robot@owner", "s3cr3t\u{0}"), (url, "robot@owner", ""),
        ]
        try FileManager.default.createDirectory(at: tmp, withIntermediateDirectories: true)
        let file = tmp.appendingPathComponent("bad.json")
        for (url, address, token) in cases {
            XCTAssertThrowsError(try Credentials(url: URL(string: url)!, address: address, token: token)) { error in
                XCTAssertEqual((error as? MailboxError)?.kind, .invalid)
                XCTAssertFalse(String(describing: error).contains("s3cr3t"))
            }
            try JSONSerialization.data(withJSONObject: ["url": url, "address": address, "token": token]).write(to: file)
            XCTAssertThrowsError(try Credentials.load(from: file)) { error in
                XCTAssertEqual((error as? MailboxError)?.kind, .invalid)
                XCTAssertFalse(String(describing: error).contains("s3cr3t"))
            }
        }
    }
}
