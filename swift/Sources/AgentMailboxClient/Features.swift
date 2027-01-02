import Foundation

struct ActivitySetting: Sendable {
    let value: String?
}

/// Serializes activity updates with join and restore, which each involve an HTTP request.
actor ActivityGate {
    private var held = false
    private var waiters: [CheckedContinuation<Void, Never>] = []

    func acquire() async {
        if held {
            await withCheckedContinuation { waiters.append($0) }
        } else {
            held = true
        }
    }

    func release() {
        if waiters.isEmpty {
            held = false
        } else {
            waiters.removeFirst().resume()
        }
    }
}

extension Mailbox {
    /// Whether the latest opted-in receive answer carried withdrawal notices.
    public var withdrawalsSupported: Bool {
        core.withLock { $0.withdrawalsSupported }
    }

    func requireFeatures(track: Tracker? = nil) async throws {
        try checkOpen()
        let (supported, generation) = core.withLock { ($0.featuresSupported, $0.featureGeneration) }
        if supported {
            return
        }
        let answer = try await call("GET", "list", track: track)
        guard let agents = answer["agents"] as? [Any] else {
            throw MailboxError.unreadable
        }
        guard agents.contains(where: { ($0 as? [String: Any])?["activity"] != nil }) else {
            throw MailboxError.unsupported
        }
        core.withLock { c in
            if c.featureGeneration == generation {
                c.featuresSupported = true
            }
        }
    }

    func featureCall(_ method: String, _ route: String, body: [String: Any]? = nil,
                     query: [URLQueryItem] = [], track: Tracker? = nil) async throws -> [String: Any] {
        try await requireFeatures(track: track)
        do {
            return try await call(method, route, body: body, query: query, track: track)
        } catch let error as MailboxError where error.kind == .unsupported {
            core.withLock { c in
                c.featuresSupported = false
                c.featureGeneration += 1
            }
            throw error
        }
    }

    /// Takes back a message this address sent and returns each recipient's outcome.
    public func withdraw(id: String) async throws -> WithdrawResult {
        let answer = try await featureCall("POST", "withdraw", body: ["id": id])
        return try decodeFeatureAnswer(answer)
    }

    /// Returns delivery timestamps for a message this address sent.
    public func delivery(id: String) async throws -> DeliveryState {
        let answer = try await featureCall("GET", "delivery", query: [URLQueryItem(name: "id", value: id)])
        return try decodeFeatureAnswer(answer)
    }

    /// Sets the current receive session's activity. Pass nil to clear it.
    /// A successful setting is also applied after subsequent joins.
    public func setActivity(_ value: String?) async throws {
        if let value, !["idle", "working", "waiting"].contains(value) {
            throw MailboxError(.invalid, "activity must be idle, working, waiting or null")
        }
        await activityGate.acquire()
        do {
            try Task.checkCancellation()
            try await requireFeatures()
            let run = core.withLock { c in
                c.current?.joined == true && c.current?.stopped == false ? c.current?.run : nil
            }
            let activity = ActivitySetting(value: value)
            let missingLease: Bool
            if let run {
                missingLease = try await postActivity(activity, session: run.session)
            } else {
                missingLease = false
            }
            let rejoin = core.withLock { c in
                c.activity = activity
                if missingLease && c.current?.run === run && c.current?.stopped == false {
                    c.current?.rejoin = true
                    return true
                }
                return false
            }
            if rejoin {
                requestDrain()
            }
        } catch {
            await activityGate.release()
            throw error
        }
        await activityGate.release()
    }

    /// Opens or closes this agent's own mailbox and returns the switches after the call: `mail` is
    /// still `.paused` while the owner has switched the agent off. Makes one attempt: after
    /// `offline` the switch may or may not have changed, and `list()` says which. An application
    /// that shows the switch shows only what `onSwitch` tells it: a running loop calls it after each
    /// `setOpen(_:)`, changed or not.
    @discardableResult
    public func setOpen(_ open: Bool) async throws -> SwitchState {
        var answered = false
        defer {
            core.withLock { c in
                c.setOpens += 1
                c.current?.switches = nil
            }
            if answered {
                retryNow()  // the connection works, so a backoff need not run out
            } else {
                requestDrain()
            }
        }
        guard let state = SwitchState(json: try await call("POST", "mailbox", body: ["open": open])) else {
            throw MailboxError.unreadable
        }
        answered = true
        return state
    }

    @discardableResult
    func postActivity(_ activity: ActivitySetting, session: String, track: Tracker? = nil) async throws -> Bool {
        let body: [String: Any] = ["session": session, "activity": activity.value as Any? ?? NSNull()]
        let answer = try await featureCall("POST", "activity", body: body, track: track)
        guard let result = answer["activity"], result is NSNull || result is String else {
            throw MailboxError.unreadable
        }
        return activity.value != nil && result is NSNull
    }
}

private func decodeFeatureAnswer<T: Decodable>(_ answer: [String: Any]) throws -> T {
    do {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(T.self, from: JSONSerialization.data(withJSONObject: answer))
    } catch {
        throw MailboxError.unreadable
    }
}
