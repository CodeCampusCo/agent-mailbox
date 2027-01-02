import Foundation

/// An error from a mailbox call. It never carries a token or message text.
///
/// Match on `kind`: `catch let error as MailboxError where error.kind == .revoked { ... }`.
public struct MailboxError: Error, Sendable, CustomStringConvertible, LocalizedError {
    public enum Kind: String, Sendable {
        /// Network failure, timeout, unreadable response, or a 5xx other than updating.
        case offline
        /// HTTP 401: the token, or the code given to redeem, is not valid. Log in with a new code.
        case revoked
        /// HTTP 409: another receiver holds this address. The client never forces.
        case inUse
        /// HTTP 503 with error "updating": try again in a few minutes.
        case updating
        /// HTTP 400, or a request this client refuses to send.
        case invalid
        /// HTTP 403, 404, 413, 429, 507, a redirect or another refusal, with the server's code.
        case refused
        /// `close()` was called: this Mailbox makes no more requests. Make a new one.
        case closed
        /// The server does not support the requested mailbox feature.
        case unsupported
    }

    public let kind: Kind
    /// A sentence for people. Holds no token, code or message text.
    public let message: String
    /// The HTTP status, when there was a response.
    public let status: Int?
    /// The server's error code (`unknown_address`, `recipient_full`, ...), only when it is a plain
    /// code of 1 to 64 characters from a-z and _.
    public let code: String?
    /// For a refusal by a mailbox switch: `sender_paused`, `sender_closed`, `recipient_paused` or
    /// `recipient_closed`.
    public let reason: String?
    /// For an error from `send`, the client ID it used, so you can retry with the same one.
    public internal(set) var clientID: String?

    init(_ kind: Kind, _ message: String, status: Int? = nil, code: String? = nil, reason: String? = nil) {
        self.kind = kind
        self.message = message
        self.status = status
        self.code = code
        self.reason = reason
        self.clientID = nil
    }

    public var description: String {
        "\(kind.rawValue): \(message)"
    }

    public var errorDescription: String? {
        message
    }

    static let unsupported = MailboxError(.unsupported, "the mailbox server does not support the new mailbox features")
    static let closed = MailboxError(.closed, "this mailbox is closed; make a new one")
    static let offline = MailboxError(.offline, "could not reach the mailbox server")
    static let unreadable = MailboxError(.offline, "could not read the mailbox server's response")
    static let tooLarge = MailboxError(.offline, "the mailbox server's response is too large")
}

let maxResponseBytes = 16 * 1024 * 1024

/// Map a non-200 answer to an error. Only a plain code that holds no secret is kept, and the
/// server's message has every secret replaced before it goes into the text.
func mailboxError(status: Int, body: [String: Any]?, route: String, secrets: [String]) -> MailboxError {
    func plain(_ key: String) -> String? {
        guard let raw = body?[key] as? String, isPlainCode(raw), redact(raw, secrets) == raw else { return nil }
        return raw
    }
    let code = plain("error")
    var message: String?
    if let body {
        if let raw = body["message"] as? String {
            message = String(redact(raw, secrets).prefix(500))
        }
    }
    let detail: String
    if let code, let message {
        detail = "\(code): \(message)"
    } else {
        detail = code ?? "HTTP \(status)"
    }
    switch status {
    case 401:
        if route == "redeem" {
            return MailboxError(.revoked, "the code is invalid, expired or already used; ask the owner for a new code",
                                status: status, code: code)
        }
        return MailboxError(.revoked, "the mailbox token is revoked or no longer valid; log in with a new code",
                            status: status, code: code)
    case 409:
        return MailboxError(.inUse, "another receiver holds this address", status: status, code: code)
    case 503 where code == "updating":
        return MailboxError(.updating, "the mailbox server is updating; try again in a few minutes",
                            status: status, code: code)
    case 400 where code == "invalid" && body?["message"] as? String == "Unknown API path"
        && ["withdraw", "activity", "delivery", "check", "confirm_key", "mailbox"].contains(route):
        return MailboxError(.unsupported, MailboxError.unsupported.message, status: status, code: code)
    case 400:
        return MailboxError(.invalid, "the mailbox server refused the request as invalid (\(detail))",
                            status: status, code: code)
    case 300..<400:
        return MailboxError(.refused,
                            "the mailbox server answered with a redirect (HTTP \(status)); redirects are not followed",
                            status: status, code: code ?? "redirect")
    default:
        if status >= 500 && status != 507 {
            return MailboxError(.offline, "the mailbox server failed (HTTP \(status))", status: status, code: code)
        }
        return MailboxError(.refused, "the mailbox server refused the request (\(detail))", status: status, code: code,
                            reason: plain("reason"))
    }
}

/// `[a-z_]{1,64}`, checked by hand so no pattern engine is involved.
func isPlainCode(_ text: String) -> Bool {
    let scalars = text.unicodeScalars
    return (1...64).contains(scalars.count) && scalars.allSatisfy { ("a"..."z").contains($0) || $0 == "_" }
}

func redact(_ text: String, _ secrets: [String]) -> String {
    var text = text
    for secret in secrets where !secret.isEmpty {
        text = text.replacingOccurrences(of: secret, with: "[redacted]")
    }
    return text
}
