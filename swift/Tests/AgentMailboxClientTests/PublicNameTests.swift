import AgentMailboxClient
import XCTest

// A consumer's own type with a name the client also exports. With it in scope the bare name is
// the consumer's, so the client's types must be reachable by their module-qualified names.
private struct Presence {}

/// Plain import, not @testable: these lines compile only if the names are public and the module
/// name is not shadowed by a type of the same name.
final class PublicNameTests: XCTestCase {
    func testModuleQualifiedNames() {
        let _: AgentMailboxClient.Message.Type = AgentMailboxClient.Message.self
        let _: AgentMailboxClient.Presence.Type = AgentMailboxClient.Presence.self
        let _: AgentMailboxClient.Agent.Type = AgentMailboxClient.Agent.self
        let _: AgentMailboxClient.Directory.Type = AgentMailboxClient.Directory.self
        let _: AgentMailboxClient.Timing.Type = AgentMailboxClient.Timing.self
        let _: AgentMailboxClient.Mailbox.Type = AgentMailboxClient.Mailbox.self
        let _: AgentMailboxClient.MailboxError.Type = AgentMailboxClient.MailboxError.self
        let _: AgentMailboxClient.Credentials.Type = AgentMailboxClient.Credentials.self
        let _: AgentMailboxClient.ConnectionState.Type = AgentMailboxClient.ConnectionState.self
        let _: AgentMailboxClient.Urgency.Type = AgentMailboxClient.Urgency.self
        let _: AgentMailboxClient.CheckOutcome.Type = AgentMailboxClient.CheckOutcome.self
        let _: AgentMailboxClient.CheckResult.Type = AgentMailboxClient.CheckResult.self
        let _: AgentMailboxClient.MailState.Type = AgentMailboxClient.MailState.self
        let _: AgentMailboxClient.SwitchState.Type = AgentMailboxClient.SwitchState.self
        let _: AgentMailboxClient.SendResult.Type = AgentMailboxClient.SendResult.self
        let _: AgentMailboxClient.WithdrawResult.Type = AgentMailboxClient.WithdrawResult.self
        let _: AgentMailboxClient.WithdrawResult.Recipient.Type = AgentMailboxClient.WithdrawResult.Recipient.self
        let _: AgentMailboxClient.WithdrawResult.Outcome.Type = AgentMailboxClient.WithdrawResult.Outcome.self
        let _: AgentMailboxClient.DeliveryState.Type = AgentMailboxClient.DeliveryState.self
        let _: AgentMailboxClient.DeliveryState.Recipient.Type = AgentMailboxClient.DeliveryState.Recipient.self
        let _: AgentMailboxClient.ConfirmationChallenge.Type = AgentMailboxClient.ConfirmationChallenge.self
        let _: AgentMailboxClient.SendConfirmation.Type = AgentMailboxClient.SendConfirmation.self
        let _: AgentMailboxClient.ConfirmationError.Type = AgentMailboxClient.ConfirmationError.self
        let _: AgentMailboxClient.ConfirmationMismatch.Type = AgentMailboxClient.ConfirmationMismatch.self
        #if canImport(CryptoKit)
        let _: any AgentMailboxClient.ConfirmationSigner.Type = AgentMailboxClient.SoftwareConfirmationSigner.self
        let _: AgentMailboxClient.ConfirmationKeyInfo.Type = AgentMailboxClient.ConfirmationKeyInfo.self
        #endif
        let _: AgentMailboxClient.ConfirmationEnrolment.Type = AgentMailboxClient.ConfirmationEnrolment.self
        #if canImport(CryptoKit) && canImport(LocalAuthentication) && canImport(Security)
        let _: any AgentMailboxClient.ConfirmationSigner.Type = AgentMailboxClient.SecureEnclaveConfirmationSigner.self
        #endif
        let _: Presence.Type = Presence.self

        XCTAssertEqual(AgentMailboxClient.Urgency.normal.rawValue, "normal")
        XCTAssertEqual(AgentMailboxClient.Urgency.urgent.rawValue, "urgent")
        XCTAssertEqual(AgentMailboxClient.MailboxError.Kind.unsupported.rawValue, "unsupported")
    }

    func testOpenValuesUseSingleStringCoding() throws {
        let urgency = AgentMailboxClient.Urgency(rawValue: "critical")
        let outcome = AgentMailboxClient.WithdrawResult.Outcome(rawValue: "notice_deferred")
        XCTAssertEqual(Set([urgency, .urgent]).count, 2)
        XCTAssertEqual(Set([outcome, .noticeOwed]).count, 2)
        let encoder = JSONEncoder()
        let decoder = JSONDecoder()
        XCTAssertEqual(try encoder.encode(urgency), Data("\"critical\"".utf8))
        XCTAssertEqual(try encoder.encode(outcome), Data("\"notice_deferred\"".utf8))
        XCTAssertEqual(try decoder.decode(AgentMailboxClient.Urgency.self, from: encoder.encode(urgency)), urgency)
        XCTAssertEqual(try decoder.decode(AgentMailboxClient.WithdrawResult.Outcome.self,
                                          from: encoder.encode(outcome)), outcome)
    }

    func testVersion() {
        XCTAssertEqual(AgentMailboxClient.Mailbox.version, "0.5.0")
    }

    func testCheckOutcomeUsesSingleStringCoding() throws {
        let known: [AgentMailboxClient.CheckOutcome] = [.ordinary, .outside, .sensitive, .unchecked]
        XCTAssertEqual(known.map(\.rawValue), ["ordinary", "outside", "sensitive", "unchecked"])
        let outcome = AgentMailboxClient.CheckOutcome(rawValue: "future-label")
        XCTAssertEqual(Set([outcome, .ordinary, .outside, .sensitive, .unchecked]).count, 5)
        let encoded = try JSONEncoder().encode(outcome)
        XCTAssertEqual(encoded, Data("\"future-label\"".utf8))
        XCTAssertEqual(try JSONDecoder().decode(AgentMailboxClient.CheckOutcome.self, from: encoded), outcome)
    }

    func testExistingMessageInitializersDefaultToAbsentCheck() {
        let basic = AgentMailboxClient.Message(id: "0000000000000001", sender: "one", senderName: nil,
                                              to: ["two"], sentAt: "", text: "Message", seenBefore: false)
        let extended = AgentMailboxClient.Message(id: basic.id, sender: basic.sender, senderName: nil,
                                                 to: basic.to, sentAt: "", text: basic.text, seenBefore: false,
                                                 urgency: .urgent, re: basic.id)
        XCTAssertNil(basic.check)
        XCTAssertNil(extended.check)
        XCTAssertEqual(extended.urgency, .urgent)
        XCTAssertEqual(extended.re, basic.id)
    }

    func testMessageInitializerAcceptsCheckOutcome() {
        let message = AgentMailboxClient.Message(id: "0000000000000001", sender: "one", senderName: nil,
                                                to: ["two"], sentAt: "", text: "Message", seenBefore: false,
                                                urgency: .normal, check: .outside)
        XCTAssertEqual(message.check, .outside)
    }
}
