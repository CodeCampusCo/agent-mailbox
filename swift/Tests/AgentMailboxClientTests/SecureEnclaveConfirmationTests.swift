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
    let invalidations = Collected<Bool>()

    var localizedReason: String {
        get { reason.withLock { $0 } }
        set { reason.withLock { $0 = newValue } }
    }

    func invalidate() {
        invalidations.append(true)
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

    func testCancelledBeforeOperationStarts() async throws {
        let authentication = TestAuthentication()
        let gate = Event()
        let task = Task {
            // Only cancellation can lift the gate before its timeout.
            _ = await gate.wait(seconds: .infinity)
            return try await runEnclaveSignature(context: authentication, reason: nil) { context in
                context.started.set()
                return Data([1])
            }
        }
        task.cancel()
        do {
            _ = try await task.value
            XCTFail("Expected cancellation before signing")
        } catch is CancellationError {}
        XCTAssertFalse(authentication.started.isSet)
        XCTAssertEqual(authentication.invalidations.all.count, 1)
    }

    func testSigningErrorPropagatesAndInvalidatesContext() async throws {
        final class SigningError: Error {}
        let expected = SigningError()
        let authentication = TestAuthentication()
        do {
            _ = try await runEnclaveSignature(context: authentication, reason: nil) { _ in throw expected }
            XCTFail("Expected signing error")
        } catch let error as SigningError {
            XCTAssertTrue(error === expected)
        }
        XCTAssertEqual(authentication.invalidations.all.count, 1)
    }

    func testCancellingCompletedSignatureKeepsResult() async throws {
        let authentication = TestAuthentication()
        let result = Data([1])
        let task = Task {
            try await runEnclaveSignature(context: authentication, reason: nil) { _ in result }
        }
        let completed = try await task.value
        XCTAssertEqual(completed, result)
        task.cancel()
        let afterCancellation = try await task.value
        XCTAssertEqual(afterCancellation, result)
        XCTAssertEqual(authentication.invalidations.all.count, 1)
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
