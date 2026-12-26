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
        let _: AgentMailboxClient.WithdrawResult.Type = AgentMailboxClient.WithdrawResult.self
        let _: AgentMailboxClient.WithdrawResult.Recipient.Type = AgentMailboxClient.WithdrawResult.Recipient.self
        let _: AgentMailboxClient.WithdrawResult.Outcome.Type = AgentMailboxClient.WithdrawResult.Outcome.self
        let _: AgentMailboxClient.DeliveryState.Type = AgentMailboxClient.DeliveryState.self
        let _: AgentMailboxClient.DeliveryState.Recipient.Type = AgentMailboxClient.DeliveryState.Recipient.self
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
        XCTAssertEqual(AgentMailboxClient.Mailbox.version, "0.2.0")
    }
}
