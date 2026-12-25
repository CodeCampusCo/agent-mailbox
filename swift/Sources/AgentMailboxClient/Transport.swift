import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

let userAgent = "agent-mailbox-client-swift/\(AgentMailboxClient.version)"

struct Request: Sendable {
    var method: String
    var route: String
    var token: String?
    var body: Data?
    var query: [URLQueryItem] = []
    var timeout: Double
    var secrets: [String]

    init(method: String, route: String, token: String? = nil, body: Data? = nil, query: [URLQueryItem] = [],
         timeout: Double, secrets: [String]) {
        self.method = method
        self.route = route
        self.token = token
        self.body = body
        self.query = query
        self.timeout = timeout
        self.secrets = secrets
    }
}

func jsonBody(_ object: [String: Any]) throws -> Data {
    do {
        return try JSONSerialization.data(withJSONObject: object)
    } catch {
        throw MailboxError(.invalid, "could not encode the request")
    }
}

/// Registers a request's handle before it starts and unregisters it (nil) when it ends, so
/// another task can cancel it. Throwing refuses the request before it is made.
typealias Tracker = @Sendable (RequestHandle?) throws -> Void

/// One request's URLSession task, so another task can cancel it at any point. A handle
/// cancelled before its task exists makes sure the task is never created.
final class RequestHandle: @unchecked Sendable {
    private let lock = NSLock()
    private var task: URLSessionTask?
    private var cancelled = false

    /// Runs `make` and resumes the task it returns, unless the handle was cancelled first.
    func start(_ make: () throws -> URLSessionTask) throws -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if cancelled {
            return false
        }
        let task = try make()
        self.task = task
        task.resume()
        return true
    }

    func cancel() {
        lock.lock()
        cancelled = true
        let task = self.task
        lock.unlock()
        task?.cancel()
    }
}

/// Refuses every redirect: URLSession then completes the task with the 3xx answer itself.
final class RedirectRefuser: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

/// HTTP for one server origin, on its own ephemeral URLSession: no cache, no cookies, no stored
/// credentials, redirects refused. `close()` cancels every request under way and refuses new ones.
final class Transport: @unchecked Sendable {
    let origin: URL
    private let session: URLSession
    private let lock = NSLock()
    private var closed = false

    init(origin: URL) {
        self.origin = origin
        let configuration = URLSessionConfiguration.ephemeral
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.httpCookieAcceptPolicy = .never
        configuration.urlCredentialStorage = nil
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        #if canImport(Darwin)
        configuration.waitsForConnectivity = false  // fail at once when offline; the loop backs off
        #endif
        session = URLSession(configuration: configuration, delegate: RedirectRefuser(), delegateQueue: nil)
    }

    var isClosed: Bool {
        lock.lock()
        defer { lock.unlock() }
        return closed
    }

    func close() {
        lock.lock()
        let first = !closed
        closed = true
        lock.unlock()
        if first {
            session.invalidateAndCancel()
        }
    }

    /// Makes one request and returns the JSON object of a 200 answer, or throws a MailboxError.
    /// `track` sees the request's handle before anything is sent; its errors pass through as they are.
    /// Throws CancellationError when the calling task is cancelled before the request completes.
    func call(_ request: Request, track: Tracker? = nil) async throws -> [String: Any] {
        guard var parts = URLComponents(url: origin, resolvingAgainstBaseURL: false) else {
            throw MailboxError(.invalid, "use the mailbox server's HTTP or HTTPS origin")
        }
        parts.path = "/api/" + request.route
        if !request.query.isEmpty {
            parts.queryItems = request.query
        }
        guard let url = parts.url else {
            throw MailboxError(.invalid, "could not build the request")
        }
        var urlRequest = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData,
                                    timeoutInterval: request.timeout)
        urlRequest.httpMethod = request.method
        urlRequest.setValue("application/json", forHTTPHeaderField: "Accept")
        urlRequest.setValue(userAgent, forHTTPHeaderField: "User-Agent")
        if let token = request.token {
            urlRequest.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        }
        if let body = request.body {
            urlRequest.httpBody = body
            urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let handle = RequestHandle()
        try track?(handle)
        defer { try? track?(nil) }
        let data: Data
        let response: HTTPURLResponse
        do {
            (data, response) = try await perform(urlRequest, handle: handle)
        } catch {
            // Cancelling the caller's task cancels its request: say so, not offline or closed.
            if Task.isCancelled {
                throw CancellationError()
            }
            throw error
        }
        if data.count > maxResponseBytes {
            throw MailboxError(.offline, "the mailbox server's response is too large")
        }
        let status = response.statusCode
        if status == 200, let answered = response.url,
           answered.host != url.host || answered.port != url.port || answered.path != url.path {
            // A redirect was followed although the delegate refuses them: never trust its answer.
            throw MailboxError(.refused, "the mailbox server answered with a redirect; redirects are not followed",
                               status: status, code: "redirect")
        }
        let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        if status == 200 {
            guard let object else {
                throw MailboxError.unreadable
            }
            return object
        }
        throw mailboxError(status: status, body: object, route: request.route, secrets: request.secrets)
    }

    private func perform(_ request: URLRequest, handle: RequestHandle) async throws -> (Data, HTTPURLResponse) {
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<(Data, HTTPURLResponse), Error>) in
                let started: Bool
                do {
                    started = try handle.start {
                        lock.lock()
                        defer { lock.unlock() }
                        if closed {
                            throw MailboxError.closed
                        }
                        return session.dataTask(with: request) { [weak self] data, response, error in
                            if error == nil, let data, let response = response as? HTTPURLResponse {
                                continuation.resume(returning: (data, response))
                            } else if self?.isClosed ?? true {
                                continuation.resume(throwing: MailboxError.closed)
                            } else {
                                continuation.resume(throwing: MailboxError.offline)
                            }
                        }
                    }
                } catch {
                    continuation.resume(throwing: error)
                    return
                }
                if !started {
                    continuation.resume(throwing: isClosed ? MailboxError.closed : MailboxError.offline)
                }
            }
        } onCancel: {
            handle.cancel()
        }
    }
}
