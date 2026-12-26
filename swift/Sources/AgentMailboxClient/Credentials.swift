import Foundation
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

/// What `redeem` returns: the server origin, this agent's address and its token.
///
/// Keep it where only this agent can read it: the Keychain, or a file through `save(to:)`.
/// `description`, `debugDescription` and the mirror leave the token out.
public struct Credentials: Sendable, Equatable, CustomStringConvertible, CustomDebugStringConvertible,
    CustomReflectable {
    /// The server origin, without a trailing slash.
    public let url: URL
    public let address: String
    public let token: String

    /// Credentials you stored yourself, for example in the Keychain, so the token never has to
    /// touch disk. Throws `invalid` for a URL that is not an HTTPS origin (HTTP only for
    /// localhost and 127.0.0.1), or an empty value or a control character in any field.
    public init(url: URL, address: String, token: String) throws {
        let origin = try serverOrigin(url)
        for (name, value) in [("address", address), ("token", token)] where !isCleanField(value) {
            throw MailboxError(.invalid, "the credentials \(name) must be a nonempty string without control characters")
        }
        self.url = origin
        self.address = address
        self.token = token
    }

    public var description: String {
        "Credentials(url: \(url.absoluteString), address: \(address))"
    }

    public var debugDescription: String {
        description
    }

    public var customMirror: Mirror {
        Mirror(self, children: ["url": url, "address": address], displayStyle: .struct)
    }

    /// Writes `{"url", "address", "token"}` (the keys the Python client uses) to `file`, mode
    /// 0600, through a temporary file and a rename, then syncs the folder. Creates a missing
    /// folder with mode 0700.
    public func save(to file: URL) throws {
        let object: [String: String] = ["url": url.absoluteString, "address": address, "token": token]
        let data = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
        try writeAtomically(data, to: file)
    }

    /// Reads a file written by `save(to:)` or by the Python client. Extra keys are ignored.
    public static func load(from file: URL) throws -> Credentials {
        let data = try Data(contentsOf: file)
        guard let value = try? JSONSerialization.jsonObject(with: data) else {
            throw MailboxError(.invalid, "the credentials file is not valid JSON")
        }
        guard let object = value as? [String: Any], let url = object["url"] as? String,
              let address = object["address"] as? String, let token = object["token"] as? String,
              !url.isEmpty, !address.isEmpty, !token.isEmpty else {
            throw MailboxError(.invalid, "the credentials file needs the strings url, address and token")
        }
        guard let parsed = URL(string: url) else {
            throw MailboxError(.invalid, "use the mailbox server's HTTP or HTTPS origin")
        }
        return try Credentials(url: parsed, address: address, token: token)
    }
}

/// Exchanges a single-use code from the server's web page for credentials: `POST /api/redeem`
/// once. If the answer is lost the code may be spent: ask the owner for a new one.
public func redeem(url: URL, code: String, kind: String, displayName: String? = nil) async throws -> Credentials {
    try await redeem(url: url, code: code, kind: kind, displayName: displayName, timeout: 10)
}

func redeem(url: URL, code: String, kind: String, displayName: String? = nil,
            timeout: Double) async throws -> Credentials {
    let origin = try serverOrigin(url)
    let code = code.trimmingCharacters(in: .whitespacesAndNewlines)
    if code.isEmpty {
        throw MailboxError(.invalid, "a code is required")
    }
    if kind.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
        throw MailboxError(.invalid, "kind must be a nonblank label")
    }
    var body: [String: Any] = ["code": code, "kind": kind]
    if let displayName {
        body["display_name"] = displayName
    }
    let transport = Transport(origin: origin)
    let deadline = ContinuousClock.now + .seconds(timeout)
    // Close this login's transport at the deadline even if response bytes keep arriving.
    let expiration = Task {
        try await Task.sleep(until: deadline, clock: .continuous)
        transport.close()
    }
    defer {
        expiration.cancel()
        transport.close()
    }
    let result: [String: Any]
    do {
        result = try await transport.call(Request(method: "POST", route: "redeem", body: try jsonBody(body),
                                                  timeout: timeout, secrets: [code]))
        guard ContinuousClock.now < deadline else { throw MailboxError.offline }
    } catch let error as MailboxError where error.kind == .offline || error.kind == .closed {
        try Task.checkCancellation()
        throw MailboxError(.offline, "could not finish the login; if the code was used, ask the owner for a new code",
                           status: error.status, code: error.code)
    }
    // Bearer token syntax requires ASCII token68 characters followed by optional padding.
    guard let token = result["token"] as? String,
          token.range(of: #"\A[A-Za-z0-9._~+/-]+=*\z"#, options: .regularExpression) != nil,
          let address = result["address"] as? String,
          address.contains("@") else {
        throw MailboxError(.offline, "could not read the mailbox server's login response; ask the owner for a new code")
    }
    return try Credentials(url: origin, address: address, token: token)
}

/// The origin of `url` without a trailing slash, or `invalid`. HTTPS, except HTTP for localhost
/// and 127.0.0.1. Scheme and host compare case-insensitively, as URLs define them.
func serverOrigin(_ url: URL) throws -> URL {
    let invalid = MailboxError(.invalid, "use the mailbox server's HTTP or HTTPS origin")
    let text = url.absoluteString
    guard isCleanField(text), let parts = URLComponents(string: text), let scheme = parts.scheme?.lowercased(),
          let host = parts.host?.lowercased(), !host.isEmpty else {
        throw invalid
    }
    if !["http", "https"].contains(scheme) || parts.user != nil || parts.password != nil || parts.query != nil
        || parts.fragment != nil || !["", "/"].contains(parts.path) || parts.port == 0 {
        throw invalid
    }
    if scheme == "http" && !["localhost", "127.0.0.1"].contains(host) {
        throw MailboxError(.invalid, "use HTTPS for the mailbox server outside localhost")
    }
    var origin = text
    while origin.hasSuffix("/") {
        origin.removeLast()
    }
    guard let result = URL(string: origin) else {
        throw invalid
    }
    return result
}

/// Nonempty and free of C0 controls and DEL.
func isCleanField(_ text: String) -> Bool {
    !text.isEmpty && !text.unicodeScalars.contains { $0.value < 0x20 || $0.value == 0x7f }
}

/// Writes `data` to a new 0600 file beside `file`, syncs it, renames it over `file`, then syncs
/// the folder. A missing folder is created 0700.
func writeAtomically(_ data: Data, to file: URL) throws {
    let folder = file.deletingLastPathComponent()
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
    let temporary = folder.appendingPathComponent(".\(file.lastPathComponent).\(UUID().uuidString)")
    let fd = open(temporary.path, O_WRONLY | O_CREAT | O_EXCL, 0o600)
    if fd < 0 {
        throw fileError("could not create a file beside", file)
    }
    var written = 0
    let ok = data.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) -> Bool in
        while written < bytes.count {
            let count = write(fd, bytes.baseAddress! + written, bytes.count - written)
            if count <= 0 {
                return false
            }
            written += count
        }
        return fsync(fd) == 0
    }
    close(fd)
    if !ok || rename(temporary.path, file.path) != 0 {
        unlink(temporary.path)
        throw fileError("could not write", file)
    }
    let folderFD = open(folder.path, O_RDONLY)
    if folderFD >= 0 {
        _ = fsync(folderFD)
        close(folderFD)
    }
}

private func fileError(_ what: String, _ file: URL) -> Error {
    let code = errno
    return CocoaError(.fileWriteUnknown, userInfo: [
        NSFilePathErrorKey: file.path,
        NSUnderlyingErrorKey: NSError(domain: NSPOSIXErrorDomain, code: Int(code)),
        NSLocalizedDescriptionKey: "\(what) \(file.lastPathComponent) (errno \(code))",
    ])
}
