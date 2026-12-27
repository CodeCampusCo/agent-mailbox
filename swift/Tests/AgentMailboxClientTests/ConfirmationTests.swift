#if canImport(CryptoKit)
import CryptoKit
import Foundation
import XCTest
@testable import AgentMailboxClient

private func bytes(_ hex: String) -> Data {
    let digits = Array(hex.filter { !$0.isWhitespace })
    return Data(stride(from: 0, to: digits.count, by: 2).map {
        UInt8(String(digits[$0..<$0 + 2]), radix: 16)!
    })
}

private func scalarOne() throws -> SoftwareConfirmationSigner {
    try SoftwareConfirmationSigner(rawRepresentation: Data(repeating: 0, count: 31) + Data([1]))
}

private struct RecordingSigner: ConfirmationSigner {
    let publicSPKI: Data
    let output: Data
    let messages = Collected<Data>()

    func sign(_ message: Data) async throws -> Data {
        messages.append(message)
        return output
    }
}

final class ConfirmationVectorTests: XCTestCase {
    private let origin = URL(string: "https://mailbox.example")!
    private let keyID = "5cd252fb0ce8932436faf8ccd1040981"
    private let sender = String(decoding: bytes("726f626f7440616c696365"), as: UTF8.self)
    private let recipients = ["616e6e40616c696365", "626f6240616c696365"].map {
        String(decoding: bytes($0), as: UTF8.self)
    }
    private let spki = bytes("""
        3059301306072a8648ce3d020106082a8648ce3d03010703420004
        6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296
        4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5
        """)

    private var challenge: ConfirmationChallenge {
        ConfirmationChallenge(nonce: hex(UInt8(0)..<UInt8(32)), expiresAt: "2026-12-28T09:02:00.000Z",
                              from: sender, to: recipients)
    }

    private func encode(origin: URL) throws -> Data {
        try confirmationBytes(challenge: challenge, origin: origin, text: "Ann, the door code is 4512.",
                              clientID: "c-1", expectedFrom: sender, expectedTo: Array(recipients.reversed()),
                              keyID: keyID)
    }

    private func verify(_ signature: Data, over message: Data) throws {
        let key = try P256.Signing.PublicKey(derRepresentation: spki)
        let signature = try P256.Signing.ECDSASignature(rawRepresentation: signature)
        XCTAssertEqual(signature.rawRepresentation.count, 64)
        XCTAssertTrue(key.isValidSignature(signature, for: message))
    }

    func testProofVector() async throws {
        let signer = try scalarOne()
        XCTAssertEqual(signer.publicSPKI, spki)
        let info = try ConfirmationKeyInfo(publicSPKI: signer.publicSPKI)
        XCTAssertEqual(info.keyID, keyID)
        XCTAssertEqual(info.fingerprint, "5cd2 52fb 0ce8 9324 36fa")
        let expected = bytes("""
            00000014 6167656e742d6d61696c626f78206b6579207631
            00000017 68747470733a2f2f6d61696c626f782e6578616d706c65
            0000000b 726f626f7440616c696365
            0000005b
            """) + spki
        let message = try confirmationProofBytes(origin: origin, address: sender, publicSPKI: spki)
        XCTAssertEqual(message.count, 161)
        XCTAssertEqual(message, expected)
        XCTAssertEqual(hex(SHA256.hash(data: message)), "0f771dc12785e272f5e07ecc6eeabbddc7fc6976111e64b60404b8e878f921ad")
        let signature = try await signer.sign(message)
        try verify(signature, over: expected)
    }

    func testSendVector() async throws {
        let expected = bytes("""
            00000018 6167656e742d6d61696c626f7820636f6e6669726d207631
            00000017 68747470733a2f2f6d61696c626f782e6578616d706c65
            0000000b 726f626f7440616c696365
            00000020 3563643235326662306365383933323433366661663863636431303430393831
            00000020 000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f
            00000018 323032362d31322d32385430393a30323a30302e3030305a
            00000002 00000009 616e6e40616c696365 00000009 626f6240616c696365
            00000020 a56b1689dc8cfd287efce5407cd669de668b2d8acc186577cc1f73d9230c03b8
            00000000 00000006 6e6f726d616c 00000003 632d31
            """)
        let message = try encode(origin: origin)
        XCTAssertEqual(message.count, 257)
        XCTAssertEqual(message, expected)
        XCTAssertEqual(hex(SHA256.hash(data: message)), "436005e212bebc2f7f9cbfa2d256ba51165b8c630c831a506543ffa1dd6f7faa")
        let confirmation = try await signConfirmation(signer: scalarOne(), challenge: challenge, origin: origin,
                                                       text: "Ann, the door code is 4512.", clientID: "c-1",
                                                       expectedFrom: sender, expectedTo: recipients)
        XCTAssertEqual(confirmation.nonce, challenge.nonce)
        XCTAssertEqual(confirmation.keyID, keyID)
        try verify(bytes(confirmation.signature), over: expected)
    }

    func testConfiguredOriginsInBothMessages() throws {
        let cases = [
            ("http://127.0.0.1:8790", "http://127.0.0.1:8790"),
            ("http://LOCALHOST:80", "http://localhost"),
            ("HTTPS://MAILBOX.EXAMPLE", "https://mailbox.example"),
            ("https://mailbox.example:443", "https://mailbox.example"),
            ("https://mailbox.example/", "https://mailbox.example"),
            ("https://mailbox.example/prefix", "https://mailbox.example"),
            ("https://[2001:0DB8:0000::1]:8443/path", "https://[2001:db8::1]:8443"),
        ]
        for (input, expected) in cases {
            let url = try XCTUnwrap(URL(string: input))
            let proof = try confirmationProofBytes(origin: url, address: sender, publicSPKI: spki)
            let send = try encode(origin: url)
            for (message, offset) in [(proof, 24), (send, 28)] {
                let end = offset + 4 + expected.utf8.count
                XCTAssertEqual(Data(message[offset..<end]),
                               Data([0, 0, 0, UInt8(expected.utf8.count)]) + Data(expected.utf8), input)
            }
        }
    }

    func testAddressMismatchNeverSigns() async throws {
        let signer = RecordingSigner(publicSPKI: spki, output: Data(repeating: 0, count: 64))
        for (from, to) in [(sender, Array(recipients.prefix(1))), (recipients[0], recipients)] {
            do {
                _ = try await signConfirmation(signer: signer, challenge: challenge, origin: origin,
                                               text: "A draft", clientID: "id", expectedFrom: from, expectedTo: to)
                XCTFail("Expected address mismatch")
            } catch is ConfirmationMismatch {}
        }
        XCTAssertTrue(signer.messages.all.isEmpty)
    }

    func testSignerMustReturnRawSignature() async throws {
        let signer = RecordingSigner(publicSPKI: spki, output: Data(repeating: 0, count: 63))
        do {
            _ = try await signConfirmation(signer: signer, challenge: challenge, origin: origin,
                                           text: "A draft", clientID: "id", expectedFrom: sender, expectedTo: recipients)
            XCTFail("Expected rejection of a short signature")
        } catch let error as MailboxError {
            XCTAssertEqual(error.kind, .invalid)
        }
        XCTAssertEqual(signer.messages.all.count, 1)
    }
}

final class ConfirmationCallTests: FakeCase {
    private let text = "Review this draft."
    private let resolved = ["lead@owner"]

    override func setUpWithError() throws {
        try super.setUpWithError()
        try fake.command("require_openssl")
    }

    private func expect(_ code: ConfirmationError.Code, status: Int,
                        _ request: () async throws -> Void) async throws -> ConfirmationError {
        do {
            try await request()
            XCTFail("Expected \(code.rawValue)")
            throw FakeServer.FakeError("missing confirmation error")
        } catch let error as ConfirmationError {
            XCTAssertEqual(error.code, code)
            XCTAssertEqual(error.status, status)
            return error
        }
    }

    func testNoKeyThenSignedSendAndReplay() async throws {
        let box = try await box()
        let signer = try scalarOne()
        try fake.set("require_confirmation", true)
        let noKey = try await expect(.noKey, status: 428) {
            _ = try await box.send(to: ["lead"], text: text)
        }
        let clientID = try XCTUnwrap(noKey.clientID)
        XCTAssertEqual(noKey.check, .sensitive)
        XCTAssertEqual(noKey.checkID, "fixture-check")
        XCTAssertNil(noKey.challenge)
        XCTAssertEqual(try fake.unread("lead@owner"), 0)

        let pending = try await box.enrolKey(signer: signer)
        XCTAssertEqual(pending.state, .pending)
        XCTAssertEqual(pending.fingerprint, "5cd2 52fb 0ce8 9324 36fa")
        try fake.command("confirm_key_state", ["key_id": pending.keyID, "state": "active"])
        let active = try await box.enrolKey(signer: signer)
        XCTAssertEqual(active.state, .active)
        XCTAssertEqual(active.keyID, pending.keyID)

        let required = try await expect(.confirmationRequired, status: 428) {
            _ = try await box.send(to: ["lead"], text: text, clientID: clientID)
        }
        let challenge = try XCTUnwrap(required.challenge)
        XCTAssertEqual(required.clientID, clientID)
        XCTAssertEqual(required.check, noKey.check)
        XCTAssertEqual(required.checkID, noKey.checkID)
        XCTAssertEqual(challenge.from, box.address)
        XCTAssertEqual(challenge.to, resolved)
        XCTAssertEqual(try fake.unread("lead@owner"), 0)

        let confirmation = try await box.signConfirmation(signer: signer, challenge: challenge, text: text,
                                                          clientID: clientID, expectedTo: resolved)
        let inactive = try SendConfirmation(nonce: confirmation.nonce, keyID: String(repeating: "0", count: 32),
                                            signature: confirmation.signature)
        _ = try await expect(.keyInactive, status: 403) {
            _ = try await box.send(to: ["lead"], text: text, clientID: clientID, confirmation: inactive)
        }
        let bad = try SendConfirmation(nonce: confirmation.nonce, keyID: confirmation.keyID,
                                       signature: String(repeating: "0", count: 128))
        _ = try await expect(.badSignature, status: 403) {
            _ = try await box.send(to: ["lead"], text: text, clientID: clientID, confirmation: bad)
        }
        let sent = try await box.send(to: ["lead"], text: text, clientID: clientID, confirmation: confirmation)
        let replay = try await box.send(to: ["lead"], text: text, clientID: clientID, confirmation: confirmation)
        XCTAssertEqual(replay.id, sent.id)
        XCTAssertEqual(sent.check, noKey.check)
        XCTAssertEqual(sent.checkID, noKey.checkID)
        XCTAssertEqual(try fake.unread("lead@owner"), 1)
        XCTAssertEqual(try fake.calls("check"), 0)
    }

    func testExpiredChallengeReturnsFreshChallenge() async throws {
        let box = try await box()
        let signer = try scalarOne()
        let enrolled = try await box.enrolKey(signer: signer)
        try fake.command("confirm_key_state", ["key_id": enrolled.keyID, "state": "active"])
        try fake.set("require_confirmation", true)
        let first = try await expect(.confirmationRequired, status: 428) {
            _ = try await box.send(to: ["lead"], text: text, clientID: "expiry", urgency: .urgent)
        }
        let original = try XCTUnwrap(first.challenge)
        let confirmation = try await box.signConfirmation(signer: signer, challenge: original, text: text,
                                                          clientID: "expiry", urgency: .urgent, expectedTo: resolved)
        try fake.command("advance", ["seconds": 121])
        let second = try await expect(.confirmationRequired, status: 428) {
            _ = try await box.send(to: ["lead"], text: text, clientID: "expiry", urgency: .urgent,
                                   confirmation: confirmation)
        }
        let refreshed = try XCTUnwrap(second.challenge)
        XCTAssertNotEqual(refreshed.nonce, original.nonce)
        XCTAssertEqual(try fake.unread("lead@owner"), 0)
        let resigned = try await box.signConfirmation(signer: signer, challenge: refreshed, text: text,
                                                      clientID: "expiry", urgency: .urgent, expectedTo: resolved)
        _ = try await box.send(to: ["lead"], text: text, clientID: "expiry", urgency: .urgent, confirmation: resigned)
        XCTAssertEqual(try fake.unread("lead@owner"), 1)
    }

    func testMalformedChallengesAreRefusedBeforeSigning() async throws {
        let signer = RecordingSigner(publicSPKI: try scalarOne().publicSPKI, output: Data(repeating: 0, count: 64))
        let valid: [String: Any] = [
            "nonce": String(repeating: "a", count: 64), "expires_at": "2026-12-28T09:02:00.000Z",
            "from": "one@owner", "to": ["lead@owner", "two@owner"],
        ]
        XCTAssertNotNil(ConfirmationChallenge(json: valid))
        let cases: [(String, String, Any)] = [
            ("short nonce", "nonce", String(repeating: "a", count: 63)),
            ("uppercase nonce", "nonce", String(repeating: "A", count: 64)),
            ("non-hex nonce", "nonce", String(repeating: "g", count: 64)),
            ("expiry without milliseconds", "expires_at", "2026-12-28T09:02:00Z"),
            ("non-string recipient", "to", ["lead@owner", 2] as [Any]),
            ("unsorted recipients", "to", ["two@owner", "lead@owner"]),
            ("duplicate recipients", "to", ["lead@owner", "lead@owner"]),
            ("empty recipient list", "to", [String]()),
            ("empty recipient", "to", ["", "lead@owner"]),
        ]
        for (label, field, value) in cases {
            var malformed = valid
            malformed[field] = value
            XCTAssertNil(ConfirmationChallenge(json: malformed), label)
            let response: [String: Any] = [
                "error": "confirmation_required", "check": "sensitive", "check_id": "fixture-check",
                "challenge": malformed,
            ]
            let body = try JSONSerialization.data(withJSONObject: response)
            let url = try fake.reply(428, String(decoding: body, as: UTF8.self))
            let credentials = try Credentials(url: url, address: "one@owner", token: "fixture-token")
            let box = try await self.box(credentials: credentials)
            do {
                _ = try await box.send(to: ["lead", "two"], text: text, clientID: "malformed")
                XCTFail("Expected refusal for \(label)")
            } catch let error as MailboxError {
                XCTAssertEqual(error.kind, .refused, label)
                XCTAssertEqual(error.status, 428, label)
            } catch let error as ConfirmationError {
                XCTFail("Malformed challenge exposed as typed confirmation for \(label)")
                if let challenge = error.challenge {
                    _ = try? await box.signConfirmation(signer: signer, challenge: challenge, text: text,
                                                        clientID: "malformed", expectedTo: ["lead@owner", "two@owner"])
                }
            }
        }
        XCTAssertTrue(signer.messages.all.isEmpty)
    }

    func testConfirmedReplyBindsParentID() async throws {
        let box = try await box()
        let signer = try scalarOne()
        let parent = try await box.send(to: ["lead"], text: "A message to reply to.")
        let key = try await box.enrolKey(signer: signer)
        try fake.command("confirm_key_state", ["key_id": key.keyID, "state": "active"])
        try fake.set("require_confirmation", true)
        let required = try await expect(.confirmationRequired, status: 428) {
            _ = try await box.send(to: ["lead"], text: text, clientID: "reply", re: parent.id)
        }
        let challenge = try XCTUnwrap(required.challenge)
        let missingParent = try await box.signConfirmation(signer: signer, challenge: challenge, text: text,
                                                           clientID: "reply", expectedTo: resolved)
        _ = try await expect(.badSignature, status: 403) {
            _ = try await box.send(to: ["lead"], text: text, clientID: "reply", re: parent.id,
                                   confirmation: missingParent)
        }
        let confirmation = try await box.signConfirmation(signer: signer, challenge: challenge, text: text,
                                                          clientID: "reply", re: parent.id, expectedTo: resolved)
        let reply = try await box.send(to: ["lead"], text: text, clientID: "reply", re: parent.id,
                                       confirmation: confirmation)
        XCTAssertEqual(reply.check, .sensitive)
        XCTAssertEqual(try fake.unread("lead@owner"), 2)
        XCTAssertEqual(try fake.bodies("send").last?["re"] as? String, parent.id)
    }

    func testEchoedSignatureAndProofAreRedacted() async throws {
        let box = try await box()
        let proof = Data(repeating: 0x7b, count: 64)
        let signer = RecordingSigner(publicSPKI: try scalarOne().publicSPKI, output: proof)
        try fake.set("echo_confirmation_errors", true)
        let proofError = await assertKind(.invalid) {
            _ = try await box.enrolKey(signer: signer)
        }
        let proofMessage = try XCTUnwrap(proofError?.message)
        XCTAssertTrue(proofMessage.contains("Rejected proof: [redacted]"))
        XCTAssertFalse(proofMessage.contains(hex(proof)))

        let signature = String(repeating: "ab", count: 64)
        let confirmation = try SendConfirmation(nonce: String(repeating: "a", count: 64),
                                                keyID: String(repeating: "b", count: 32), signature: signature)
        let signatureError = await assertKind(.invalid) {
            _ = try await box.send(to: ["lead"], text: text, clientID: "redaction", confirmation: confirmation)
        }
        let signatureMessage = try XCTUnwrap(signatureError?.message)
        XCTAssertTrue(signatureMessage.contains("Rejected signature: [redacted]"))
        XCTAssertFalse(signatureMessage.contains(signature))
    }

    func testEnrolmentErrors() async throws {
        let box = try await box()
        let other = try await self.box("one@owner")
        let signer = try scalarOne()
        let falseProof = RecordingSigner(publicSPKI: signer.publicSPKI, output: Data(repeating: 0, count: 64))
        _ = try await expect(.badProof, status: 403) {
            _ = try await box.enrolKey(signer: falseProof)
        }
        let pending = try await box.enrolKey(signer: signer)
        _ = try await expect(.keyOtherAgent, status: 403) {
            _ = try await other.enrolKey(signer: signer)
        }
        try fake.command("confirm_key_state", ["key_id": pending.keyID, "state": "revoked"])
        _ = try await expect(.keyRevoked, status: 403) {
            _ = try await box.enrolKey(signer: signer)
        }
        for _ in 0..<3 {
            _ = try await box.enrolKey(signer: SoftwareConfirmationSigner())
        }
        _ = try await expect(.tooManyPending, status: 403) {
            _ = try await box.enrolKey(signer: SoftwareConfirmationSigner())
        }
    }

    func testUnsupportedEnrolmentIsNotLatched() async throws {
        let box = try await box()
        let signer = try scalarOne()
        try fake.set("old_server", true)
        let unavailable = await assertKind(.unsupported) {
            _ = try await box.enrolKey(signer: signer)
        }
        XCTAssertEqual(unavailable?.status, 400)
        XCTAssertEqual(unavailable?.code, "invalid")
        try fake.set("old_server", false)
        let enrolled = try await box.enrolKey(signer: signer)
        XCTAssertEqual(enrolled.state, .pending)
    }
}
#endif
