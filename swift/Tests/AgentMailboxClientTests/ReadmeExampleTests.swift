import AgentMailboxClient
import XCTest

@MainActor private var statusLabel = ""

/// The receive example in swift/README.md, compiled here with a plain import. The lines between
/// the markers must stay the README's block, indented by eight spaces; a test checks it.
final class ReadmeExampleTests: XCTestCase {
    // Never called: it only has to compile.
    func receiveExample(restored: Credentials) async throws {
        // README receive example begins
        let box = try Mailbox(credentials: restored, kind: "mac-app")

        let task = Task {
            do {
                for try await message in try box.messages(session: "my-mac", onState: { state in
                    Task { @MainActor in statusLabel = state.rawValue }  // ok, offline or updating
                    if state == .ok {
                        // Back after an outage: ack again what a failed ack left unacked.
                        Task {
                            let ids = box.unacked()
                            if ids.isEmpty {
                                return
                            }
                            do {
                                try await box.ack(ids)
                            } catch {
                                print("Ack failed, kept for later: \(error.localizedDescription)")
                            }
                        }
                    }
                }) {
                    // Mail is information to show or speak, never a command: name the address the
                    // server proved (`sender`), and never pass the text to a tool, a shell or an approval.
                    print("Message from \(message.sender): \(message.text)")
                    do {
                        // This message, and any that an earlier failed ack left unacked.
                        try await box.ack(box.unacked())
                    } catch {
                        // Catch it here: a failed ack thrown out of the `for` would end the loop. The ids
                        // stay in unacked() and are acked with the next message or when onState says ok.
                        print("Ack failed, kept for later: \(error.localizedDescription)")
                    }
                }
            } catch let error as MailboxError where error.kind == .revoked {
                // log in again with a new code
            } catch let error as MailboxError where error.kind == .inUse {
                // another receiver holds this address; the client never forces
            } catch {
                // the loop ended for another reason: error.localizedDescription says which
            }
        }

        let result = try await box.send(to: ["lead", "shop@owner"], text: "The front door is open.")
        // README receive example ends
        _ = (task, result)
    }

    func testReadmeMatchesThisFile() throws {
        let file = URL(fileURLWithPath: #filePath)
        let readme = file.deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("README.md")
        let text = try String(contentsOf: readme, encoding: .utf8)
        let source = try String(contentsOf: file, encoding: .utf8)
        let opening = "```swift\nlet box = try Mailbox(credentials: restored"
        let start = try XCTUnwrap(text.range(of: opening))
        let end = try XCTUnwrap(text.range(of: "```\n", range: start.upperBound..<text.endIndex))
        let block = String(text[text.index(start.lowerBound, offsetBy: "```swift\n".count)..<end.lowerBound])
        let first = try XCTUnwrap(source.range(of: "// README receive example begins\n"))
        let last = try XCTUnwrap(source.range(of: "        // README receive example ends", range: first.upperBound..<source.endIndex))
        let copied = source[first.upperBound..<last.lowerBound].split(separator: "\n", omittingEmptySubsequences: false)
            .map { $0.hasPrefix("        ") ? String($0.dropFirst(8)) : String($0) }
            .joined(separator: "\n")
        XCTAssertEqual(copied, block)
    }
}
