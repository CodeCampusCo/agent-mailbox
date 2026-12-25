import Foundation
#if canImport(os)
import os
#endif

enum LogLevel: Int, Sendable, Comparable {
    case debug, info, warning, error

    static func < (lhs: LogLevel, rhs: LogLevel) -> Bool {
        lhs.rawValue < rhs.rawValue
    }
}

/// Logs to the unified log, subsystem "agent-mailbox-client". Lines at info and above name ids,
/// counts, states and error codes only, and are public. Debug lines may name a sender and are
/// private. No line ever holds a token, a code or message text.
func emit(_ level: LogLevel, _ line: String, sink: (@Sendable (LogLevel, String) -> Void)?) {
    sink?(level, line)
    #if canImport(os)
    let logger = Logger(subsystem: "agent-mailbox-client", category: "mailbox")
    switch level {
    case .debug:
        logger.debug("\(line, privacy: .private)")
    case .info:
        logger.info("\(line, privacy: .public)")
    case .warning:
        logger.warning("\(line, privacy: .public)")
    case .error:
        logger.error("\(line, privacy: .public)")
    }
    #endif
}
