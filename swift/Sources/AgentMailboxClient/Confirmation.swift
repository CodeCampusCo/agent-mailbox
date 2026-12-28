import Foundation
#if canImport(CryptoKit)
import CryptoKit
#endif

/// A P-256 key that signs the given bytes with ECDSA and SHA-256.
public protocol ConfirmationSigner: Sendable {
    /// The 91-byte DER SubjectPublicKeyInfo for an uncompressed point.
    var publicSPKI: Data { get }
    /// Returns 64 bytes, r followed by s.
    func sign(_ message: Data) async throws -> Data
}

#if canImport(CryptoKit)
/// A software-held P-256 key. Protect any private key bytes you persist.
public struct SoftwareConfirmationSigner: ConfirmationSigner {
    private let key: P256.Signing.PrivateKey

    public init() {
        key = P256.Signing.PrivateKey()
    }

    public init(rawRepresentation: Data) throws {
        key = try P256.Signing.PrivateKey(rawRepresentation: rawRepresentation)
    }

    public var rawRepresentation: Data { key.rawRepresentation }
    public var publicSPKI: Data { key.publicKey.derRepresentation }

    public func sign(_ message: Data) async throws -> Data {
        try key.signature(for: message).rawRepresentation
    }
}

#endif

public struct ConfirmationChallenge: Equatable, Sendable {
    public let nonce: String
    public let expiresAt: String
    public let from: String
    public let to: [String]

    public init(nonce: String, expiresAt: String, from: String, to: [String]) {
        self.nonce = nonce
        self.expiresAt = expiresAt
        self.from = from
        self.to = to
    }

    var isValid: Bool {
        lowerHex(nonce, count: 64) && !from.isEmpty
            && (1...maxRecipients).contains(to.count) && to.allSatisfy { !$0.isEmpty }
            && to.map { Data($0.utf8) } == sortedAddresses(to)
            && expiresAt.range(of: #"\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z\z"#,
                               options: .regularExpression) != nil
    }

    init?(json: Any?) {
        guard let json = json as? [String: Any], let nonce = json["nonce"] as? String,
              let expiresAt = json["expires_at"] as? String, let from = json["from"] as? String,
              let to = json["to"] as? [String] else {
            return nil
        }
        self.init(nonce: nonce, expiresAt: expiresAt, from: from, to: to)
        guard isValid else { return nil }
    }
}

/// The three fields sent with the original draft on a confirmed send.
public struct SendConfirmation: Equatable, Sendable {
    public let nonce: String
    public let keyID: String
    public let signature: String

    public init(nonce: String, keyID: String, signature: String) throws {
        guard lowerHex(nonce, count: 64), lowerHex(keyID, count: 32), lowerHex(signature, count: 128) else {
            throw MailboxError(.invalid, "invalid send confirmation")
        }
        self.nonce = nonce
        self.keyID = keyID
        self.signature = signature
    }

    var json: [String: String] {
        ["nonce": nonce, "key_id": keyID, "signature": signature]
    }
}

#if canImport(CryptoKit)
public struct ConfirmationKeyInfo: Equatable, Sendable {
    public let keyID: String
    public let fingerprint: String

    public init(publicSPKI: Data) throws {
        guard publicSPKI.count == 91,
              let key = try? P256.Signing.PublicKey(derRepresentation: publicSPKI),
              key.derRepresentation == publicSPKI else {
            throw MailboxError(.invalid, "confirmation requires an uncompressed P-256 public key in DER SPKI form")
        }
        let digest = Array(hex(SHA256.hash(data: publicSPKI)))
        keyID = String(digest.prefix(32))
        fingerprint = stride(from: 0, to: 20, by: 4).map { String(digest[$0..<$0 + 4]) }.joined(separator: " ")
    }
}

#endif

public struct ConfirmationEnrolment: Equatable, Sendable {
    public enum State: String, Sendable {
        case pending
        case active
    }

    public let keyID: String
    public let fingerprint: String
    public let state: State
}

/// The challenge's addresses differ from the sender or recipients shown to the person.
public struct ConfirmationMismatch: Error, Sendable {}

public struct ConfirmationError: Error, Sendable, LocalizedError {
    public enum Code: String, Sendable {
        case confirmationRequired = "confirmation_required"
        case noKey = "no_key"
        case keyInactive = "key_inactive"
        case badSignature = "bad_signature"
        case badProof = "bad_proof"
        case keyRevoked = "key_revoked"
        case keyOtherAgent = "key_other_agent"
        case tooManyPending = "too_many_pending"
    }

    public let status: Int
    public let code: Code
    public let check: CheckOutcome?
    public let checkID: String?
    public let challenge: ConfirmationChallenge?
    public internal(set) var clientID: String?

    public var errorDescription: String? { "Mailbox confirmation failed (HTTP \(status), \(code.rawValue))" }

    init?(status: Int, code: String?, body: [String: Any]?, route: String) {
        guard let code, let typedCode = Code(rawValue: code) else { return nil }
        switch (route, status, typedCode) {
        case ("send", 428, .confirmationRequired), ("send", 428, .noKey):
            guard let check = CheckOutcome(json: body?["check"]),
                  let checkID = body?["check_id"] as? String, !checkID.isEmpty else { return nil }
            self.check = check
            self.checkID = checkID
            challenge = typedCode == .confirmationRequired ? ConfirmationChallenge(json: body?["challenge"]) : nil
            if typedCode == .confirmationRequired && challenge == nil { return nil }
        case ("send", 403, .keyInactive), ("send", 403, .badSignature),
             ("confirm_key", 403, .badProof), ("confirm_key", 403, .keyRevoked),
             ("confirm_key", 403, .keyOtherAgent), ("confirm_key", 403, .tooManyPending):
            check = nil
            checkID = nil
            challenge = nil
        default:
            return nil
        }
        self.status = status
        self.code = typedCode
    }
}

#if canImport(CryptoKit)
/// Key enrolment proof bytes. Use the configured API URL and the caller's address.
public func confirmationProofBytes(origin: URL, address: String, publicSPKI: Data) throws -> Data {
    fields(Data("agent-mailbox key v1".utf8), Data(try confirmationOrigin(origin).utf8),
           Data(address.utf8), publicSPKI)
}

/// Encodes the original draft for signing after checking the addresses shown to the person.
public func confirmationBytes(challenge: ConfirmationChallenge, origin: URL, text: String, clientID: String,
                              urgency: Urgency? = nil, re: String? = nil, expectedFrom: String,
                              expectedTo: [String], keyID: String) throws -> Data {
    guard challenge.isValid, lowerHex(keyID, count: 32) else {
        throw MailboxError(.invalid, "invalid confirmation challenge or key identifier")
    }
    guard challenge.from.utf8.elementsEqual(expectedFrom.utf8),
          challenge.to.map({ Data($0.utf8) }) == sortedAddresses(expectedTo) else {
        throw ConfirmationMismatch()
    }
    try validateDraft(to: challenge.to, text: text, action: "sign for")
    try validateSendFields(clientID: clientID, urgency: urgency, re: re)

    var data = fields(Data("agent-mailbox confirm v1".utf8), Data(try confirmationOrigin(origin).utf8),
                      Data(challenge.from.utf8), Data(keyID.utf8), decodeHex(challenge.nonce),
                      Data(challenge.expiresAt.utf8))
    data.append(u32(challenge.to.count))
    for address in challenge.to {
        data.append(fields(Data(address.utf8)))
    }
    data.append(fields(Data(SHA256.hash(data: Data(text.utf8))), Data((re ?? "").utf8),
                       Data((urgency ?? .normal).rawValue.utf8), Data(clientID.utf8)))
    return data
}

/// Signs the original draft after a press or touch.
public func signConfirmation(signer: any ConfirmationSigner, challenge: ConfirmationChallenge, origin: URL,
                             text: String, clientID: String, urgency: Urgency? = nil, re: String? = nil,
                             expectedFrom: String, expectedTo: [String]) async throws -> SendConfirmation {
    let info = try ConfirmationKeyInfo(publicSPKI: signer.publicSPKI)
    let message = try confirmationBytes(challenge: challenge, origin: origin, text: text, clientID: clientID,
                                        urgency: urgency, re: re, expectedFrom: expectedFrom,
                                        expectedTo: expectedTo, keyID: info.keyID)
    return try await SendConfirmation(nonce: challenge.nonce, keyID: info.keyID,
                                      signature: signatureHex(signer, message: message))
}

extension Mailbox {
    /// Signs using this mailbox's configured origin and sender address.
    public func signConfirmation(signer: any ConfirmationSigner, challenge: ConfirmationChallenge, text: String,
                                 clientID: String, urgency: Urgency? = nil, re: String? = nil,
                                 expectedTo: [String]) async throws -> SendConfirmation {
        try checkOpen()
        return try await AgentMailboxClient.signConfirmation(signer: signer, challenge: challenge,
                                                             origin: credentials.url, text: text, clientID: clientID,
                                                             urgency: urgency, re: re, expectedFrom: address,
                                                             expectedTo: expectedTo)
    }

    /// Signs a fresh proof of possession on every call. The owner must approve a pending key.
    /// Each approval poll with a Secure Enclave key requires authentication. Poll slowly or
    /// after the person takes an action, such as tapping a button to check approval.
    public func enrolKey(signer: any ConfirmationSigner) async throws -> ConfirmationEnrolment {
        try checkOpen()
        let spki = signer.publicSPKI
        let info = try ConfirmationKeyInfo(publicSPKI: spki)
        let message = try confirmationProofBytes(origin: credentials.url, address: address, publicSPKI: spki)
        let proof = try await signatureHex(signer, message: message)
        let answer = try await call("POST", "confirm_key", body: ["public_key": hex(spki), "proof": proof],
                                    secrets: [proof])
        guard let keyID = answer["key_id"] as? String, keyID == info.keyID,
              let fingerprint = answer["fingerprint"] as? String, fingerprint == info.fingerprint,
              let rawState = answer["state"] as? String, let state = ConfirmationEnrolment.State(rawValue: rawState) else {
            throw MailboxError.unreadable
        }
        return ConfirmationEnrolment(keyID: keyID, fingerprint: fingerprint, state: state)
    }
}

private func signatureHex(_ signer: any ConfirmationSigner, message: Data) async throws -> String {
    try Task.checkCancellation()
    let signature = try await signer.sign(message)
    try Task.checkCancellation()
    guard signature.count == 64 else {
        throw MailboxError(.invalid, "the confirmation signer must return a 64-byte raw signature")
    }
    return hex(signature)
}

func hex(_ bytes: some Sequence<UInt8>) -> String {
    bytes.map { String(format: "%02x", $0) }.joined()
}

private func decodeHex(_ text: String) -> Data {
    let bytes = Array(text.utf8)
    func nibble(_ value: UInt8) -> UInt8 { value < 97 ? value - 48 : value - 87 }
    return Data(stride(from: 0, to: bytes.count, by: 2).map { nibble(bytes[$0]) * 16 + nibble(bytes[$0 + 1]) })
}

private func u32(_ value: Int) -> Data {
    withUnsafeBytes(of: UInt32(value).bigEndian) { Data($0) }
}

private func fields(_ values: Data...) -> Data {
    values.reduce(into: Data()) { result, value in
        result.append(u32(value.count))
        result.append(value)
    }
}

#endif

private func sortedAddresses(_ addresses: [String]) -> [Data] {
    Set(addresses.map { Data($0.utf8) }).sorted { $0.lexicographicallyPrecedes($1) }
}

private func lowerHex(_ text: String, count: Int) -> Bool {
    text.utf8.count == count && text.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
}
