#!/bin/bash
# The iOS unit tests (ios/Tests) on Linux, in seconds, no Mac: they compile with ios/Shared into
# one module, as in Xcode. BoxDataFlowTests is left to the Mac (it needs the App Intents and the
# simulated box). CI: .github/workflows/api-contract.yml.  By hand: bash ios/scripts/linux_unit_tests.sh
#   SWIFTC=/path/to/swiftc  (default: swift on PATH, else downloaded: swift_toolchain.sh)
set -euo pipefail
cd "$(dirname "$0")/.."
IOS="$(pwd)"
. scripts/swift_toolchain.sh
SW="$SWIFT_BIN/swift"
PKG="${RUNNER_TEMP:-/tmp}/ios-unit-tests"
rm -rf "$PKG"
mkdir -p "$PKG/Sources/Empty" "$PKG/Tests/AppTests"
cat > "$PKG/Package.swift" <<'EOF'
// swift-tools-version:5.9
import PackageDescription
let package = Package(name: "IOSUnitTests", targets: [
    .target(name: "Empty", path: "Sources/Empty"),
    .testTarget(name: "AppTests", dependencies: ["Empty"], path: "Tests/AppTests",
                swiftSettings: [.unsafeFlags(["-swift-version", "5"])]),
])
EOF
echo "public let empty = 0" > "$PKG/Sources/Empty/Empty.swift"
for f in "$IOS"/Shared/*.swift; do cp "$f" "$PKG/Tests/AppTests/Shared_$(basename "$f")"; done
for f in "$IOS"/Tests/*.swift; do
  case "$(basename "$f")" in BoxDataFlowTests.swift) continue ;; esac
  cp "$f" "$PKG/Tests/AppTests/$(basename "$f")"
done
cd "$PKG"
set +e
"$SW" test 2>&1 | tee test.log | grep -E "error:|failed|Test Suite 'All tests'|Executed [0-9]+ tests"
rc=${PIPESTATUS[0]}
set -e
grep -E "error: " test.log | grep -v "^\s*|" | sed -E 's#^.*/AppTests/##; s/^/::error::/' | head -40 || true
exit "$rc"
