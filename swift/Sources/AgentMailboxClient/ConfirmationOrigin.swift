#if canImport(CryptoKit)
import Foundation
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

/// Origin used for signing. Paths and default ports are absent from the signed bytes.
func confirmationOrigin(_ url: URL) throws -> String {
    let invalid = MailboxError(.invalid, "use an HTTP or HTTPS URL with an ASCII hostname or IP address for confirmation")
    guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
          let scheme = parts.scheme?.lowercased(), scheme == "http" || scheme == "https",
          let host = url.host(percentEncoded: true)?.removingPercentEncoding?.lowercased(), !host.isEmpty else {
        throw invalid
    }
    let canonicalHost: String
    if host.contains(":") {
        let address = host.hasPrefix("[") && host.hasSuffix("]") ? String(host.dropFirst().dropLast()) : host
        guard let ipv6 = confirmationIPv6(address) else { throw invalid }
        canonicalHost = "[\(ipv6)]"
    } else {
        guard host.utf8.allSatisfy({ (97...122).contains($0) || (48...57).contains($0) || [45, 46, 95].contains($0) })
        else { throw invalid }
        let labels = host.split(separator: ".", omittingEmptySubsequences: false)
        let ipv4Labels = labels.last == "" ? Array(labels.dropLast()) : labels
        if let last = ipv4Labels.last, !last.isEmpty,
           last.utf8.allSatisfy({ (48...57).contains($0) }) || ipv4Number(last) != nil {
            guard let ipv4 = confirmationIPv4(ipv4Labels) else { throw invalid }
            canonicalHost = ipv4
        } else {
            canonicalHost = host
        }
    }
    var origin = "\(scheme)://\(canonicalHost)"
    if let port = parts.port {
        guard (0...65535).contains(port) else { throw invalid }
        if port != (scheme == "https" ? 443 : 80) {
            origin += ":\(port)"
        }
    }
    return origin
}

private func ipv4Number(_ label: Substring) -> UInt64? {
    if label.hasPrefix("0x") {
        let digits = label.dropFirst(2)
        return digits.isEmpty ? 0 : UInt64(digits, radix: 16)
    }
    return UInt64(label, radix: label.hasPrefix("0") ? 8 : 10)
}

private func confirmationIPv4(_ labels: [Substring]) -> String? {
    guard (1...4).contains(labels.count) else { return nil }
    let numbers = labels.compactMap(ipv4Number)
    guard numbers.count == labels.count, let last = numbers.last,
          last < UInt64(1) << (8 * (5 - labels.count)),
          numbers.dropLast().allSatisfy({ $0 <= 255 }) else { return nil }
    let value = numbers.dropLast().enumerated().reduce(last) { value, part in
        value | (part.element << (8 * (3 - part.offset)))
    }
    return [24, 16, 8, 0].map { String((value >> $0) & 255) }.joined(separator: ".")
}

private func confirmationIPv6(_ host: String) -> String? {
    var address = in6_addr()
    guard inet_pton(AF_INET6, host, &address) == 1 else { return nil }
    let pieces = withUnsafeBytes(of: &address) { bytes in
        stride(from: 0, to: 16, by: 2).map { Int(bytes[$0]) * 256 + Int(bytes[$0 + 1]) }
    }
    // The origin serializer compresses the first longest zero run of length two or more.
    var longest = 0..<0
    var start = 0
    for end in 0...pieces.count {
        if end == pieces.count || pieces[end] != 0 {
            if end - start > longest.count {
                longest = start..<end
            }
            start = end + 1
        }
    }
    let hexPieces = pieces.map { String($0, radix: 16) }
    guard longest.count > 1 else { return hexPieces.joined(separator: ":") }
    return hexPieces[..<longest.lowerBound].joined(separator: ":") + "::"
        + hexPieces[longest.upperBound...].joined(separator: ":")
}
#endif
