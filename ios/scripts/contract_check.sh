#!/bin/bash
# The API contract check, on Linux (no Mac): the app's own shared Swift code (ios/Shared: models,
# decoders, APIClient) reads every screen's endpoint from the REAL box API running on 60
# synthetic nights (ios/scripts/fake_box.py --history). Any read that fails or does not decode
# is an ::error annotation and fails the job: that is what the app would show as "unavailable".
#
# CI: .github/workflows/api-contract.yml.  By hand:  bash ios/scripts/contract_check.sh
#   PYTHON=/path/to/python  (default python3; needs the box's deps)
#   SWIFTC=/path/to/swiftc  (default: swiftc on PATH, else Swift 6.1.2 is downloaded)
set -euo pipefail
cd "$(dirname "$0")/../.."
PY="${PYTHON:-python3}"
WORK="${RUNNER_TEMP:-/tmp}/contract"
PORT="${CONTRACT_PORT:-8017}"
mkdir -p "$WORK"

if [ -n "${SWIFTC:-}" ]; then
  SC="$SWIFTC"
elif command -v swiftc >/dev/null; then
  SC="$(command -v swiftc)"
else
  V=6.1.2
  . /etc/os-release
  OS="ubuntu${VERSION_ID}"; OSDIR="${OS//./}"
  URL="https://download.swift.org/swift-$V-release/$OSDIR/swift-$V-RELEASE/swift-$V-RELEASE-$OS.tar.gz"
  echo "downloading Swift $V for $OS"
  curl -fsSL "$URL" | tar xz -C "$WORK"
  SC="$WORK/swift-$V-RELEASE-$OS/usr/bin/swiftc"
fi
"$SC" --version | head -1

echo "building the check from ios/Shared"
rm -f "$WORK/contract"
if ! "$SC" -swift-version 5 -O -module-name ContractCheck ios/Shared/*.swift ios/ContractCheck/main.swift \
     -o "$WORK/contract" > "$WORK/build.log" 2>&1; then
  grep -E "^ios/.*error:" "$WORK/build.log" | sed 's/^/::error::/' || tail -40 "$WORK/build.log"
  echo "::error::the shared Swift code did not build on Linux"
  exit 1
fi

rm -rf "$WORK/box"; mkdir -p "$WORK/box"
"$PY" ios/scripts/fake_box.py up --dir "$WORK/box" --port "$PORT" --history 60 > "$WORK/box/up.log" 2>&1 &
BOX=$!
trap 'kill $BOX 2>/dev/null || true' EXIT
for i in $(seq 1 240); do grep -q "fake box up" "$WORK/box/up.log" && break; sleep 1; done
cat "$WORK/box/up.log"
grep -q "fake box up" "$WORK/box/up.log" || { echo "::error::the simulated box did not start"; tail -40 "$WORK/box/api.log"; exit 1; }

set +e
"$WORK/contract" "http://127.0.0.1:$PORT" | tee "$WORK/result.txt"
rc=${PIPESTATUS[0]}
set -e
{ grep "^FAIL " "$WORK/result.txt" || true; } | while IFS= read -r line; do
  echo "::error title=API contract::${line#FAIL }"
done
exit "$rc"
