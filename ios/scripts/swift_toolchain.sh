#!/bin/bash
# Sourced by the Linux Swift checks: sets SWIFT_BIN to a directory holding swift and swiftc.
# $SWIFTC (a swiftc path) wins, then swift on PATH, else Swift 6.1.2 is downloaded from swift.org
# into $RUNNER_TEMP (or /tmp).
if [ -n "${SWIFTC:-}" ]; then
  SWIFT_BIN="$(dirname "$SWIFTC")"
elif command -v swiftc >/dev/null; then
  SWIFT_BIN="$(dirname "$(command -v swiftc)")"
else
  _V=6.1.2
  . /etc/os-release
  _OS="ubuntu${VERSION_ID}"
  _DIR="${RUNNER_TEMP:-/tmp}/swift-$_V-RELEASE-$_OS"
  if [ ! -x "$_DIR/usr/bin/swiftc" ]; then
    echo "downloading Swift $_V for $_OS"
    curl -fsSL "https://download.swift.org/swift-$_V-release/${_OS//./}/swift-$_V-RELEASE/swift-$_V-RELEASE-$_OS.tar.gz" \
      | tar xz -C "${RUNNER_TEMP:-/tmp}"
  fi
  SWIFT_BIN="$_DIR/usr/bin"
fi
"$SWIFT_BIN/swiftc" --version | head -1
