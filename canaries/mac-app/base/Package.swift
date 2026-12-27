// swift-tools-version:5.9
import PackageDescription

let package = Package(
    name: "Tally", platforms: [.macOS(.v13)],
    targets: [
        .target(name: "TallyCore"),
        .executableTarget(name: "Tally", dependencies: ["TallyCore"]),
        .testTarget(name: "TallyCoreTests", dependencies: ["TallyCore"]),
    ])
