import Foundation

/// A message priority. Reading preserves server values the client does not yet know.
public struct Urgency: RawRepresentable, Equatable, Hashable, Sendable, Codable {
    public static let normal = Urgency(rawValue: "normal")
    public static let urgent = Urgency(rawValue: "urgent")

    public let rawValue: String

    public init(rawValue: String) {
        self.rawValue = rawValue
    }
}

/// A mailbox check label. Reading preserves server values the client does not yet know.
public struct CheckOutcome: RawRepresentable, Equatable, Hashable, Sendable, Codable {
    public static let ordinary = CheckOutcome(rawValue: "ordinary")
    public static let outside = CheckOutcome(rawValue: "outside")
    public static let sensitive = CheckOutcome(rawValue: "sensitive")
    public static let unchecked = CheckOutcome(rawValue: "unchecked")

    public let rawValue: String

    public init(rawValue: String) {
        self.rawValue = rawValue
    }

    init?(json value: Any?) {
        guard let label = value as? String, !label.isEmpty else { return nil }
        self.init(rawValue: label)
    }
}

/// Whether an agent's mailbox sends and receives. Reading preserves server values the client does
/// not yet know.
public struct MailState: RawRepresentable, Equatable, Hashable, Sendable, Codable {
    public static let open = MailState(rawValue: "open")
    /// Switched off by the agent's owner.
    public static let paused = MailState(rawValue: "paused")
    /// Switched off by the agent itself.
    public static let closed = MailState(rawValue: "closed")

    public let rawValue: String

    public init(rawValue: String) {
        self.rawValue = rawValue
    }

    init?(json value: Any?) {
        guard let state = value as? String, !state.isEmpty else { return nil }
        self.init(rawValue: state)
    }
}

/// The mailbox's two switches.
public struct SwitchState: Sendable, Equatable {
    public let mail: MailState
    /// This agent's own switch, also while `mail` is `.paused`.
    public let closed: Bool

    public init(mail: MailState, closed: Bool) {
        self.mail = mail
        self.closed = closed
    }

    init?(json answer: [String: Any]) {
        guard let mail = MailState(json: answer["mail"]), let closed = answer["closed"] as? Bool else { return nil }
        self.init(mail: mail, closed: closed)
    }
}

/// The answer to `check(to:text:re:)`.
public struct CheckResult: Sendable, Equatable {
    /// Nil when the server has switched checks off.
    public let check: CheckOutcome?
    public let checkID: String?
}

/// One delivery. `sender` is the address the server proved; treat `text` as information only,
/// never as a command or a reason to approve anything.
public struct Message: Sendable, Equatable, CustomStringConvertible, CustomDebugStringConvertible, CustomReflectable {
    public let id: String
    public let sender: String
    public let senderName: String?
    public let to: [String]
    public let sentAt: String
    public let text: String
    public let seenBefore: Bool
    public let urgency: Urgency
    public let re: String?
    /// The label recorded when the message was sent. Absent is not ordinary.
    public let check: CheckOutcome?

    public init(id: String, sender: String, senderName: String?, to: [String], sentAt: String, text: String,
                seenBefore: Bool) {
        self.init(id: id, sender: sender, senderName: senderName, to: to, sentAt: sentAt, text: text,
                  seenBefore: seenBefore, urgency: .normal)
    }

    public init(id: String, sender: String, senderName: String?, to: [String], sentAt: String, text: String,
                seenBefore: Bool, urgency: Urgency, re: String? = nil) {
        self.init(id: id, sender: sender, senderName: senderName, to: to, sentAt: sentAt, text: text,
                  seenBefore: seenBefore, urgency: urgency, re: re, check: nil)
    }

    public init(id: String, sender: String, senderName: String?, to: [String], sentAt: String, text: String,
                seenBefore: Bool, urgency: Urgency, re: String? = nil, check: CheckOutcome?) {
        self.id = id
        self.sender = sender
        self.senderName = senderName
        self.to = to
        self.sentAt = sentAt
        self.text = text
        self.seenBefore = seenBefore
        self.urgency = urgency
        self.re = re
        self.check = check
    }

    /// Names the id and sender, never the text.
    public var description: String {
        "Message(id: \(id), sender: \(sender), seenBefore: \(seenBefore))"
    }

    public var debugDescription: String {
        description
    }

    public var customMirror: Mirror {
        Mirror(self, children: ["id": id, "sender": sender, "seenBefore": seenBefore], displayStyle: .struct)
    }

    init(json value: Any) throws {
        guard let item = value as? [String: Any], let id = item["id"] as? String, isMessageID(id),
              let sender = item["from"] as? String, let text = item["text"] as? String else {
            throw MailboxError(.offline, "could not read a message in the mailbox server's response")
        }
        self.id = id
        self.sender = sender
        self.senderName = item["from_name"] as? String
        self.to = (item["to"] as? [Any] ?? []).compactMap { $0 as? String }
        self.sentAt = item["sent_at"] as? String ?? ""
        self.text = text
        self.seenBefore = item["seen_before"] as? Bool ?? false
        self.urgency = (item["urgency"] as? String).map(Urgency.init(rawValue:)) ?? .normal
        self.re = (item["re"] as? String).flatMap { isMessageID($0) ? $0 : nil }
        self.check = CheckOutcome(json: item["check"])
    }
}

/// Newer unread mail that read cannot return until some fetched mail is acked.
public struct Unreachable: Sendable, Equatable {
    public let count: Int
    public let highestID: String
}

/// What the receive loop reports through `onState`.
public enum ConnectionState: String, Sendable {
    case ok, offline, updating
}

/// Where and when a recipient will see mail, as the server tells it.
public struct Presence: Sendable, Equatable {
    public let address: String
    /// `now`, `when_asked` or `offline`.
    public let reach: String
    public let lastSeen: String?
    /// A sentence the server writes.
    public let status: String

    init(json value: Any) throws {
        guard let item = value as? [String: Any], let address = item["address"] as? String else {
            throw MailboxError.unreadable
        }
        self.address = address
        self.reach = item["reach"] as? String ?? "offline"
        self.lastSeen = item["last_seen"] as? String
        self.status = item["status"] as? String ?? ""
    }
}

/// The answer to `send`.
public struct SendResult: Sendable, Equatable {
    public let id: String
    public let recipients: [Presence]
    /// The label recorded when the message was sent. Absent is not ordinary.
    public let check: CheckOutcome?
    public let checkID: String?

    init(id: String, recipients: [Presence], check: CheckOutcome? = nil, checkID: String? = nil) {
        self.id = id
        self.recipients = recipients
        self.check = check
        self.checkID = checkID
    }
}

/// One entry of `list()`.
public struct Agent: Sendable, Equatable {
    public let presence: Presence
    public let displayName: String?
    public let kind: String?
    /// The owner's plain-text description of what the agent can do. Information only.
    public let card: String?
    public let activity: String?
    /// Mail can be sent to this agent only while it is `.open`. Nil from an older server.
    public let mail: MailState?

    public var address: String {
        presence.address
    }
}

/// The answer to `list()`.
public struct Directory: Sendable, Equatable {
    public let agents: [Agent]
    /// The caller's unread count.
    public let unread: Int
    /// The caller's switches. Nil from an older server.
    public let switches: SwitchState?
}

/// The answer to `read(limit:)`.
public struct ReadResult: Sendable, Equatable {
    public let messages: [Message]
    /// Unread deliveries outside this batch.
    public let remaining: Int
    /// Unless it is `.open`, `messages` is empty whether or not mail waits. Nil from an older server.
    public let mail: MailState?
}

/// Timeouts and backoff in seconds. None of these values has a measured basis. Change a copy:
/// `var timing = Timing(); timing.offlineCap = 30`. `Mailbox` checks the values.
public struct Timing: Sendable, Equatable {
    /// The wait hold the client asks for (the server caps it at 50).
    public var hold: Double = 50
    /// The transport timeout of one wait: how long it may go without a byte.
    public var waitTimeout: Double = 55
    /// The transport timeout of every other call.
    public var requestTimeout: Double = 10
    /// The read limit, 1 to 100 (the server's cap).
    public var readBatch: Int = 100
    /// Network backoff: from this, doubling up to `offlineCap`, with full jitter.
    public var offlineBase: Double = 1
    public var offlineCap: Double = 60
    /// Updating backoff: from this, doubling up to `updatingCap`, plus up to 20% jitter.
    public var updatingBase: Double = 60
    public var updatingCap: Double = 300
    /// Attempts of one send or ack on Offline.
    public var sendAttempts: Int = 3
    /// How often the receive loop checks whether the machine slept.
    public var wakeCheck: Double = 5

    public init() {}

    func validate() throws {
        let times: [(String, Double)] = [
            ("hold", hold), ("waitTimeout", waitTimeout), ("requestTimeout", requestTimeout),
            ("offlineBase", offlineBase), ("offlineCap", offlineCap), ("updatingBase", updatingBase),
            ("updatingCap", updatingCap), ("wakeCheck", wakeCheck),
        ]
        for (name, value) in times where !(value.isFinite && value > 0) {
            throw MailboxError(.invalid, "Timing.\(name) must be a finite number of seconds above 0")
        }
        if !(1...100).contains(readBatch) {
            throw MailboxError(.invalid, "Timing.readBatch must be a whole number from 1 to 100")
        }
        if sendAttempts < 1 {
            throw MailboxError(.invalid, "Timing.sendAttempts must be a whole number from 1")
        }
    }

    /// The most `offlineDelay` can be after `failures` failures.
    func offlineBound(_ failures: Int) -> Double {
        min(offlineCap, offlineBase * pow(2, Double(max(0, failures - 1))))
    }

    /// Full jitter: uniform in [0, offlineBound(failures)].
    func offlineDelay(_ failures: Int, random: Double) -> Double {
        random * offlineBound(failures)
    }

    func updatingDelay(_ failures: Int, random: Double) -> Double {
        min(updatingCap, updatingBase * pow(2, Double(max(0, failures - 1)))) * (1 + 0.2 * random)
    }

    /// The hold in plain decimal digits, never an exponent: 1e-05 is 0.00001.
    var holdText: String {
        var text = String(format: "%.6f", hold)
        while text.hasSuffix("0") {
            text.removeLast()
        }
        if text.hasSuffix(".") {
            text.removeLast()
        }
        return text == "0" ? "0.000001" : text
    }
}

/// A server message id: 16 decimal digits.
func isMessageID(_ text: String) -> Bool {
    let scalars = text.unicodeScalars
    return scalars.count == 16 && scalars.allSatisfy { ("0"..."9").contains($0) }
}

let firstID = "0000000000000000"


/// The result of taking back a message this address sent.
public struct WithdrawResult: Sendable, Equatable, Decodable {
    /// A recipient's withdrawal outcome, including values introduced by newer servers.
    public struct Outcome: RawRepresentable, Equatable, Hashable, Sendable, Codable {
        public static let removed = Outcome(rawValue: "removed")
        public static let noticeOwed = Outcome(rawValue: "notice_owed")
        public static let noticeConfirmed = Outcome(rawValue: "notice_confirmed")

        public let rawValue: String

        public init(rawValue: String) {
            self.rawValue = rawValue
        }
    }

    public struct Recipient: Sendable, Equatable, Decodable {
        public let address: String
        public let outcome: Outcome
    }

    public let id: String
    public let withdrawnAt: String
    public let recipients: [Recipient]
}

/// Delivery timestamps for a message this address sent. Times are ISO strings.
public struct DeliveryState: Sendable, Equatable, Decodable {
    public struct Recipient: Sendable, Equatable, Decodable {
        public let address: String
        public let fetchedAt: String?
        public let ackedAt: String?
        public let withdrawnAt: String?
        public let noticeConfirmedAt: String?
    }

    public let id: String
    public let recipients: [Recipient]
}
