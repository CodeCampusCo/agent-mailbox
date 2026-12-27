#if canImport(CryptoKit) && canImport(LocalAuthentication) && canImport(Security)
import Dispatch
import Foundation
import XCTest
@testable import AgentMailboxClient

private final class TestAuthentication: EnclaveAuthentication, @unchecked Sendable {
    private let reason = Locked("default reason")
    let started = Event()
    let invalidated = DispatchSemaphore(value: 0)
    let releases = Collected<Bool>()

    var localizedReason: String {
        get { reason.withLock { $0 } }
        set { reason.withLock { $0 = newValue } }
    }

    func invalidate() {
        invalidated.signal()
    }
}

final class SecureEnclaveConfirmationTests: XCTestCase {
    func testCancellingSignatureInvalidatesBlockedAuthentication() async throws {
        let authentication = TestAuthentication()
        let task = Task {
            try await runEnclaveSignature(context: authentication, reason: nil) { context in
                context.started.set()
                let released = context.invalidated.wait(timeout: .now() + 5) == .success
                context.releases.append(released)
                return Data([1])
            }
        }
        let started = await authentication.started.wait(seconds: 5)
        XCTAssertTrue(started)
        task.cancel()
        do {
            _ = try await task.value
            XCTFail("Expected cancellation instead of a signature")
        } catch is CancellationError {}
        XCTAssertEqual(authentication.releases.all, [true])
    }

    func testPromptReasonReachesSigningContext() async throws {
        let authentication = TestAuthentication()
        let reason = "Confirm the displayed message"
        let observed = try await runEnclaveSignature(context: authentication, reason: reason) { context in
            Data(context.localizedReason.utf8)
        }
        XCTAssertEqual(observed, Data(reason.utf8))
    }
}
#endif
