import Foundation

struct SendEntry: Codable, Equatable, Sendable {
    let to: [String]
    let text: String
    let clientID: String
    let urgency: Urgency?
    let re: String?

    enum CodingKeys: String, CodingKey {
        case to, text, urgency, re
        case clientID = "client_id"
    }

    var body: [String: Any] {
        var result: [String: Any] = ["to": to, "text": text, "client_id": clientID]
        result["urgency"] = urgency?.rawValue
        result["re"] = re
        return result
    }
}

struct SavedState: Codable {
    let address: String
    let delivered: [String]
    let outbox: [SendEntry]
}

struct StateFile: Sendable {
    let url: URL
    let address: String

    init(directory: URL, address: String) throws {
        guard directory.isFileURL else {
            throw MailboxError(.invalid, "the state directory must be a file URL")
        }
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                    attributes: [.posixPermissions: 0o700])
        } catch {
            throw MailboxError(.invalid, "could not create the mailbox state directory")
        }
        self.url = directory.appendingPathComponent("state.json")
        self.address = address
    }

    func load() throws -> SavedState {
        let data: Data
        do {
            data = try Data(contentsOf: url)
        } catch let error as CocoaError where error.code == .fileReadNoSuchFile {
            try save(delivered: [], outbox: [])
            return SavedState(address: address, delivered: [], outbox: [])
        } catch {
            throw MailboxError(.invalid, "could not read the mailbox state file")
        }
        guard let state = try? JSONDecoder().decode(SavedState.self, from: data) else {
            throw MailboxError(.invalid, "the mailbox state file is invalid")
        }
        guard state.address == address else {
            throw MailboxError(.invalid, "the mailbox state directory belongs to another address")
        }
        return state
    }

    func save(delivered: Set<String>, outbox: [SendEntry]) throws {
        do {
            let state = SavedState(address: address, delivered: delivered.sorted(), outbox: outbox)
            try writeAtomically(JSONEncoder().encode(state), to: url)
        } catch {
            throw MailboxError(.invalid, "could not write the mailbox state file")
        }
    }
}

extension Mailbox {
    func record(_ entry: SendEntry) throws {
        guard let stateFile else { return }
        try core.withLock { c in
            var entries = c.outbox
            if let existing = entries.first(where: { $0.clientID == entry.clientID }), existing != entry {
                throw MailboxError(.invalid, "clientID is already in the outbox for another message")
            }
            if !entries.contains(entry) {
                entries.append(entry)
                try stateFile.save(delivered: c.delivered, outbox: entries)
                c.outbox = entries
            }
        }
    }

    func drop(_ entry: SendEntry) throws {
        guard let stateFile else { return }
        try core.withLock { c in
            let entries = c.outbox.filter { $0 != entry }
            if entries.count != c.outbox.count {
                try stateFile.save(delivered: c.delivered, outbox: entries)
                c.outbox = entries
            }
        }
    }

    func keepsOutboxEntry(_ error: MailboxError, fresh: Bool) -> Bool {
        switch error.kind {
        case .offline, .updating, .revoked, .closed:
            return true
        case .unsupported:
            return !fresh
        default:
            return [408, 429, 507].contains(error.status ?? 0)
        }
    }

    /// Retries pending sends from the state directory, preserving their original client IDs.
    public func resendOutbox() async throws -> [SendResult] {
        try await resendOutbox(run: nil)
    }

    func resendOutbox(run: Run?) async throws -> [SendResult] {
        try checkOpen()
        var results: [SendResult] = []
        var unsupported: MailboxError?
        for entry in core.withLock({ $0.outbox }) {
            if let run, isStopped(run) {
                throw LoopSignal.stopped
            }
            try Task.checkCancellation()
            do {
                results.append(try await send(entry, fresh: false, run: run))
            } catch let error as MailboxError {
                switch error.kind {
                case .offline, .updating, .revoked, .closed:
                    throw error
                case .unsupported:
                    unsupported = error
                    log(.warning, "kept an outbox entry requiring mailbox features")
                default:
                    let kept = keepsOutboxEntry(error, fresh: false)
                    log(.warning, "\(kept ? "kept" : "dropped") an outbox entry: \(error.kind.rawValue)")
                }
            }
        }
        if run == nil, let unsupported {
            throw unsupported
        }
        return results
    }

    // The caller holds Core's lock. Return the failure so logging can run outside the lock.
    @discardableResult
    func persistDelivered(_ core: Core) -> Bool {
        do {
            try stateFile?.save(delivered: core.delivered, outbox: core.outbox)
            return true
        } catch {
            return false
        }
    }
}
