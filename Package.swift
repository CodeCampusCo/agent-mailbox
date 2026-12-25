// swift-tools-version:5.10
// The Swift client lives in swift/. This manifest is at the repository root because SwiftPM
// resolves a package by git URL only from a Package.swift at the root. The targets name their
// folders, so nothing outside swift/Sources and swift/Tests/AgentMailboxClientTests is built.
import PackageDescription

let strict: [SwiftSetting] = [.enableExperimentalFeature("StrictConcurrency")]

let package = Package(
    name: "AgentMailboxClient",
    platforms: [.macOS(.v14)],
    products: [
        .library(name: "AgentMailboxClient", targets: ["AgentMailboxClient"]),
    ],
    targets: [
        .target(
            name: "AgentMailboxClient",
            path: "swift/Sources/AgentMailboxClient",
            swiftSettings: strict
        ),
        .testTarget(
            name: "AgentMailboxClientTests",
            dependencies: ["AgentMailboxClient"],
            path: "swift/Tests/AgentMailboxClientTests",
            swiftSettings: strict
        ),
    ]
)
