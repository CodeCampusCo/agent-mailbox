import Foundation

/// A value behind a lock. The body runs with the lock held and must not suspend.
final class Locked<Value>: @unchecked Sendable {
    private let lock = NSLock()
    private var value: Value

    init(_ value: Value) {
        self.value = value
    }

    func withLock<Result>(_ body: (inout Value) throws -> Result) rethrows -> Result {
        lock.lock()
        defer { lock.unlock() }
        return try body(&value)
    }
}

/// A flag that tasks can wait on with a timeout. `set()` wakes every waiter at once and the flag
/// stays set until `clear()`. A waiting task that is cancelled returns false at once.
final class Event: @unchecked Sendable {
    private struct State {
        var flag = false
        var nextID = 0
        var waiters: [Int: CheckedContinuation<Bool, Never>] = [:]
        var timers: [Int: Task<Void, Never>] = [:]
        var unregistered: Set<Int> = []  // ids whose wait has not registered yet
        var cancelled: Set<Int> = []  // of those, the ones cancelled before registering
    }

    private let state = Locked(State())

    var isSet: Bool {
        state.withLock { $0.flag }
    }

    func set() {
        let (waiters, timers) = state.withLock { s -> ([CheckedContinuation<Bool, Never>], [Task<Void, Never>]) in
            s.flag = true
            let waiters = Array(s.waiters.values)
            let timers = Array(s.timers.values)
            s.waiters = [:]
            s.timers = [:]
            return (waiters, timers)
        }
        for timer in timers {
            timer.cancel()
        }
        for waiter in waiters {
            waiter.resume(returning: true)
        }
    }

    func clear() {
        state.withLock { $0.flag = false }
    }

    /// Waits until the flag is set (true), `seconds` pass or the task is cancelled (false).
    /// The time is measured on the continuous clock, which counts time the machine slept.
    func wait(seconds: Double) async -> Bool {
        let id = state.withLock { s -> Int in
            s.nextID += 1
            s.unregistered.insert(s.nextID)
            return s.nextID
        }
        return await withTaskCancellationHandler {
            await withCheckedContinuation { (continuation: CheckedContinuation<Bool, Never>) in
                let answer: Bool? = state.withLock { s -> Bool? in
                    s.unregistered.remove(id)
                    if s.flag {
                        s.cancelled.remove(id)
                        return true
                    }
                    if s.cancelled.remove(id) != nil {
                        return false
                    }
                    s.waiters[id] = continuation
                    if seconds.isFinite {
                        let delay = max(0, seconds)
                        s.timers[id] = Task { [weak self] in
                            try? await Task.sleep(for: .seconds(delay))
                            self?.finish(id, cancelled: false)
                        }
                    }
                    return nil
                }
                if let answer {
                    continuation.resume(returning: answer)
                }
            }
        } onCancel: {
            self.finish(id, cancelled: true)
        }
    }

    private func finish(_ id: Int, cancelled: Bool) {
        let (waiter, timer) = state.withLock { s -> (CheckedContinuation<Bool, Never>?, Task<Void, Never>?) in
            let waiter = s.waiters.removeValue(forKey: id)
            let timer = s.timers.removeValue(forKey: id)
            if waiter == nil && cancelled && s.unregistered.contains(id) {
                s.cancelled.insert(id)  // cancelled before it registered: it returns at once
            }
            return (waiter, timer)
        }
        if cancelled {
            timer?.cancel()
        }
        waiter?.resume(returning: false)
    }
}
