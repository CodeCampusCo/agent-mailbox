#if canImport(CryptoKit) && canImport(LocalAuthentication) && canImport(Security)
import CryptoKit
import Foundation
import LocalAuthentication
import Security

/// A device-bound P-256 key protected by LocalAuthentication.
public struct SecureEnclaveConfirmationSigner: ConfirmationSigner {
    public enum Access: Sendable {
        /// Fingerprint enrolment changes invalidate this key.
        case biometryCurrentSet
        case userPresence
    }

    public static var isAvailable: Bool { SecureEnclave.isAvailable }

    private let wrappedKey: Data
    public let publicSPKI: Data

    /// Creates a new key. Supply a file within your app's Application Support directory to save it.
    public init(access: Access) throws {
        let protection: SecAccessControlCreateFlags
        switch access {
        case .biometryCurrentSet: protection = .biometryCurrentSet
        case .userPresence: protection = .userPresence
        }
        var error: Unmanaged<CFError>?
        guard let control = SecAccessControlCreateWithFlags(
            nil, kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly, [.privateKeyUsage, protection], &error
        ) else {
            if let error { throw error.takeRetainedValue() as Error }
            throw MailboxError(.invalid, "could not create Secure Enclave access control")
        }
        let key = try SecureEnclave.P256.Signing.PrivateKey(compactRepresentable: false, accessControl: control,
                                                           authenticationContext: nil)
        wrappedKey = key.dataRepresentation
        publicSPKI = key.publicKey.derRepresentation
    }

    /// Loads a wrapped key from your app's Application Support directory.
    public init(contentsOf file: URL) throws {
        let data = try Data(contentsOf: file)
        let key = try SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: data, authenticationContext: nil)
        wrappedKey = data
        publicSPKI = key.publicKey.derRepresentation
    }

    /// Writes the wrapped key to a file in your app's Application Support directory.
    public func save(to file: URL) throws {
        try writeAtomically(wrappedKey, to: file)
    }

    public func sign(_ message: Data) async throws -> Data {
        try Task.checkCancellation()
        let context = LAContext()
        defer { context.invalidate() }
        let key = try SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: wrappedKey,
                                                           authenticationContext: context)
        let signature = try key.signature(for: message).rawRepresentation
        try Task.checkCancellation()
        return signature
    }
}
#endif
