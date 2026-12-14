#!/bin/bash
# CI (GitHub Actions, macOS): generate the Xcode project from project.yml, build the app
# UNSIGNED for a real iPhone (with its widget and Watch app inside), package SleepCtl.ipa for
# Sideloadly, and run the unit tests on a simulator.
#
# Compile errors are turned into check-run annotations (several errors per annotation, since a
# step only gets 10), so they can be read back through the GitHub API without a Mac.
#   usage: ci_build.sh build|test
set -uo pipefail
MODE="${1:-build}"
cd "$(dirname "$0")/.."
ROOT="${GITHUB_WORKSPACE:-$(cd .. && pwd)}"

XC=$(ls -d /Applications/Xcode*.app 2>/dev/null | grep -vi beta | sort -V | tail -1)
if [ -n "$XC" ]; then sudo xcode-select -s "$XC"; fi
xcodebuild -version
echo "::notice::$(xcodebuild -version | tr "\n" " ")"

command -v xcodegen >/dev/null || brew install xcodegen >/dev/null
for t in App Watch; do
  # the app's logo (ios/Branding/make_icon.py draws it: 1024 px, RGB, no alpha)
  cp Branding/AppIcon.png "$t/Assets.xcassets/AppIcon.appiconset/icon-1024.png"
done
xcodegen generate --spec project.yml || { echo "::error::xcodegen failed"; exit 1; }

annotate() {   # $1 = log file; batches file:line errors 12 per annotation, max 8 annotations
  local log="$1"
  grep -E "^/[^:]+:[0-9]+:[0-9]+: error: " "$log" | sort -u > errors.txt || true
  local n
  n=$(wc -l < errors.txt | tr -d ' ')
  echo "compile errors: $n"
  if [ "$n" -gt 0 ]; then
    split -l 12 errors.txt errchunk_
    local i=0
    for f in errchunk_*; do
      i=$((i + 1)); [ $i -gt 8 ] && break
      first=$(head -1 "$f")
      file=$(echo "$first" | cut -d: -f1); line=$(echo "$first" | cut -d: -f2)
      msg=$(sed -e "s|$ROOT/||g" "$f" | awk '{printf "%s%%0A", $0}')
      echo "::error file=${file#$ROOT/},line=$line::$msg"
    done
    rm -f errchunk_*
  fi
  # errors with no source location (linker, signing, missing SDK, xcodegen)
  grep -E "(error:|\*\* BUILD FAILED|\*\* TEST FAILED)" "$log" | grep -vE "^/[^:]+:[0-9]+:[0-9]+: error: " \
    | sort -u | head -12 | awk '{printf "%s%%0A", $0}' > other.txt
  if [ -s other.txt ]; then echo "::error::$(cat other.txt)"; fi
}

if [ "$MODE" = "build" ]; then
  xcodebuild -project SleepCtl.xcodeproj -scheme SleepCtl -configuration Release \
    -destination 'generic/platform=iOS' -derivedDataPath build \
    CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO CODE_SIGN_IDENTITY="" \
    build > build.log 2>&1
  status=$?
  tail -40 build.log
  annotate build.log
  [ $status -ne 0 ] && exit $status
  APP=build/Build/Products/Release-iphoneos/SleepCtl.app
  [ -d "$APP" ] || { echo "::error::no SleepCtl.app produced"; exit 1; }
  echo "app contents:"; ls "$APP" "$APP/PlugIns" "$APP/Watch" 2>/dev/null
  echo "::notice::inside SleepCtl.app -- widgets: $(ls "$APP/PlugIns" 2>/dev/null | tr '\n' ' ')| watch: $(ls "$APP/Watch" 2>/dev/null | tr '\n' ' ')"
  rm -rf dist && mkdir -p dist/Payload && cp -R "$APP" dist/Payload/
  (cd dist && zip -qry SleepCtl.ipa Payload)
  ls -la dist/SleepCtl.ipa
  echo "::notice::SleepCtl.ipa built ($(du -h dist/SleepCtl.ipa | cut -f1))"
else
  UDID=$(xcrun simctl list devices available -j | python3 -c '
import json, sys
d = json.load(sys.stdin)["devices"]
for rt in sorted(d, reverse=True):
    if "iOS" in rt:
        for dev in d[rt]:
            if dev["name"].startswith("iPhone"):
                print(dev["udid"]); sys.exit()')
  echo "simulator: $UDID"
  xcodebuild -project SleepCtl.xcodeproj -scheme SleepCtlKitTests \
    -destination "id=$UDID" -derivedDataPath build test > test.log 2>&1
  status=$?
  tail -40 test.log
  annotate test.log
  grep -E "Test Case .* failed|XCTAssert" test.log | head -10 | awk '{printf "%s%%0A", $0}' > fails.txt
  if [ -s fails.txt ]; then echo "::error::$(cat fails.txt)"; fi
  exit $status
fi
