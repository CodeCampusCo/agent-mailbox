#if canImport(CryptoKit) && canImport(LocalAuthentication) && canImport(Security)
import CryptoKit
import Dispatch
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
    private let promptReason: String?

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
        promptReason = nil
    }

    /// Loads a wrapped key from your app's Application Support directory.
    public init(contentsOf file: URL) throws {
        let data = try Data(contentsOf: file)
        let key = try SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: data, authenticationContext: nil)
        wrappedKey = data
        publicSPKI = key.publicKey.derRepresentation
        promptReason = nil
    }

    /// Writes the wrapped key to a file in your app's Application Support directory.
    public func save(to file: URL) throws {
        try writeAtomically(wrappedKey, to: file)
    }

    private init(wrappedKey: Data, publicSPKI: Data, promptReason: String?) {
        self.wrappedKey = wrappedKey
        self.publicSPKI = publicSPKI
        self.promptReason = promptReason
    }

    /// Returns a copy that uses this localized reason for every subsequent signing or enrolment call.
    /// Pass the copy directly to a helper when the reason should apply to only that operation.
    public func withPromptReason(_ reason: String?) -> Self {
        Self(wrappedKey: wrappedKey, publicSPKI: publicSPKI, promptReason: reason)
    }

    /// Signs after system authentication. Task cancellation dismisses the prompt and throws
    /// `CancellationError`. A person cancelling can surface as `LAError.userCancel` or a
    /// Security error such as `errSecUserCanceled`. A locked screen can surface as
    /// `LAError.notInteractive` or `errSecInteractionNotAllowed`. Unavailable, unenrolled or
    /// locked-out biometry can surface as `LAError.biometryNotAvailable`,
    /// `LAError.biometryNotEnrolled`, `LAError.biometryLockout` or a Security error.
    /// System errors propagate directly, including any underlying LocalAuthentication error.
    public func sign(_ message: Data) async throws -> Data {
        try await sign(message, promptReason: promptReason)
    }

    /// Signs with a localized reason for this operation only. Nil uses the system default.
    public func sign(_ message: Data, promptReason: String?) async throws -> Data {
        try await runEnclaveSignature(context: EnclaveAuthenticationContext(), reason: promptReason) { context in
            let key = try SecureEnclave.P256.Signing.PrivateKey(dataRepresentation: wrappedKey,
                                                               authenticationContext: context.value)
            return try key.signature(for: message).rawRepresentation
        }
    }
}

protocol EnclaveAuthentication: AnyObject, Sendable {
    var localizedReason: String { get set }
    func invalidate()
}

/// The reason is set before sharing the context. invalidate() may run during authentication.
private final class EnclaveAuthenticationContext: EnclaveAuthentication, @unchecked Sendable {
    let value = LAContext()

    var localizedReason: String {
        get { value.localizedReason }
        set { value.localizedReason = newValue }
    }

    func invalidate() {
        value.invalidate()
    }
}

func runEnclaveSignature<Context: EnclaveAuthentication>(
    context: Context, reason: String?, operation: @escaping @Sendable (Context) throws -> Data
) async throws -> Data {
    if let reason {
        context.localizedReason = reason
    }
    let invalidated = Locked(false)
    let invalidate: @Sendable () -> Void = {
        let first = invalidated.withLock { value in
            let first = !value
            value = true
            return first
        }
        if first {
            context.invalidate()
        }
    }
    defer { invalidate() }
    return try await withTaskCancellationHandler {
        try Task.checkCancellation()
        let result: Result<Data, Error> = await withCheckedContinuation { continuation in
            let queue = DispatchQueue(label: "AgentMailboxClient.SecureEnclave", qos: .userInitiated)
            queue.async {
                continuation.resume(returning: Result { try operation(context) })
            }
        }
        try Task.checkCancellation()
        return try result.get()
    } onCancel: {
        invalidate()
    }
}
#endif
