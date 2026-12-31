#!/bin/bash
# CI (GitHub Actions, macOS): generate the Xcode project from project.yml, build the app
# UNSIGNED for a real iPhone (with its widget and Watch app inside), package SleepCtl.ipa for
# Sideloadly, and run the unit tests on a simulator.
#
# Compile errors are turned into check-run annotations (several errors per annotation, since a
# step only gets 10), so they can be read back through the GitHub API without a Mac.
#   usage: ci_build.sh build|test|uitest|watchuitest
#   uitest / watchuitest: press every button against the simulated box (ios/scripts/fake_box.py,
#   started by the workflow first); results land in $FAKEBOX_DIR/results.jsonl.
set -uo pipefail
MODE="${1:-build}"
cd "$(dirname "$0")/.."
ROOT="${GITHUB_WORKSPACE:-$(cd .. && pwd)}"

XC=$(ls -d /Applications/Xcode*.app 2>/dev/null | grep -vi beta | sort -V | tail -1)
if [ -n "$XC" ]; then sudo xcode-select -s "$XC"; fi
xcodebuild -version
echo "::notice::$(xcodebuild -version | tr "\n" " ")"

. scripts/install_xcodegen.sh   # official pinned release, Homebrew as the fallback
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
elif [ "$MODE" = "uitest" ] || [ "$MODE" = "watchuitest" ]; then
  KIND=iPhone; OS=iOS; SCHEME=SleepCtlUITests; BUNDLE=com.dgkenn.homebase
  if [ "$MODE" = "watchuitest" ]; then
    KIND="Apple Watch"; OS=watchOS; SCHEME=SleepCtlWatchUITests; BUNDLE=com.dgkenn.homebase.watchkitapp
  fi
  UDID=$(xcrun simctl list devices available -j | KIND="$KIND" OS="$OS" python3 -c '
import json, os, sys
d = json.load(sys.stdin)["devices"]
for rt in sorted(d, reverse=True):
    if os.environ["OS"] in rt:
        for dev in d[rt]:
            if dev["name"].startswith(os.environ["KIND"]):
                print(dev["udid"]); sys.exit()')
  echo "simulator ($KIND): $UDID"
  [ -n "$UDID" ] || { echo "::error::no $KIND simulator on this runner"; exit 1; }
  xcrun simctl boot "$UDID" 2>/dev/null || true
  xcrun simctl bootstatus "$UDID" -b >/dev/null 2>&1 || true
  # permissions the crawler would otherwise meet as system alerts
  xcrun simctl privacy "$UDID" grant all "$BUNDLE" 2>/dev/null || true
  # the test runners find the simulated box here (xcodebuild hands TEST_RUNNER_* to them)
  export TEST_RUNNER_SLEEPCTL_UITEST_BOX="${SLEEPCTL_UITEST_BOX:-http://localhost:8000}"
  STARTED=$(date +%s)
  SIGN=(CODE_SIGN_IDENTITY=- CODE_SIGNING_REQUIRED=NO)
  # ONLY="Class/testName,Class" runs a shard of the UI tests (the workflow's matrix)
  ONLY_ARGS=()
  IFS=',' read -ra PARTS <<< "${ONLY:-}"
  for t in ${PARTS[@]+"${PARTS[@]}"}; do [ -n "$t" ] && ONLY_ARGS+=("-only-testing:$SCHEME/$t"); done
  # SKIP="Class,Class/testName" leaves tests out of this shard
  IFS=',' read -ra SKIPS <<< "${SKIP:-}"
  for t in ${SKIPS[@]+"${SKIPS[@]}"}; do [ -n "$t" ] && ONLY_ARGS+=("-skip-testing:$SCHEME/$t"); done
  # a hung test is stopped after its allowance and the next one runs
  TIMEOUTS=(-test-timeouts-enabled YES -default-test-execution-time-allowance 540
            -maximum-test-execution-time-allowance 900)
  if [ "${KIT:-0}" = "1" ]; then
    # every read decodes, and the Control Center / Live Activity intents reach the box
    xcodebuild -project SleepCtl.xcodeproj -scheme SleepCtlKitTests -destination "id=$UDID" \
      -derivedDataPath build test > kittest.log 2>&1
    echo "data-flow unit tests: exit $?"; grep -E "Test Case .*(passed|failed|skipped)" kittest.log | tail -20
    annotate kittest.log
  fi
  if [ "${SKIP_UI:-0}" = "1" ]; then exit 0; fi
  xcodebuild -project SleepCtl.xcodeproj -scheme "$SCHEME" -destination "id=$UDID" \
    -derivedDataPath build "${SIGN[@]}" "${TIMEOUTS[@]}" ${ONLY_ARGS[@]+"${ONLY_ARGS[@]}"} test > uitest.log 2>&1
  status=$?
  if grep -qE "(Signing|sign).*(requires|failed|error)" uitest.log && [ $status -ne 0 ]; then
    echo "ad-hoc signing failed: retrying unsigned"
    xcodebuild -project SleepCtl.xcodeproj -scheme "$SCHEME" -destination "id=$UDID" \
      -derivedDataPath build CODE_SIGNING_ALLOWED=NO "${TIMEOUTS[@]}" ${ONLY_ARGS[@]+"${ONLY_ARGS[@]}"} test > uitest.log 2>&1
    status=$?
  fi
  # how long each test took, and how it ended
  grep -E "Test Case '.*' (passed|failed|skipped)" uitest.log | sed -E "s/^.*Test Case '-\[[^ ]+ //; s/\]'//" \
    | head -40 | awk '{printf "%s%%0A", $0}' > durations.txt
  if [ -s durations.txt ]; then echo "::notice::$KIND tests: $(cat durations.txt)"; fi
  grep -E "exceeded execution time allowance|Restarting after unexpected exit|crashed|Lost connection" uitest.log \
    | sort | uniq -c | head -8 | awk '{printf "%s%%0A", $0}' > hangs.txt
  if [ -s hangs.txt ]; then echo "::warning::$(cat hangs.txt)"; fi
  tail -60 uitest.log
  annotate uitest.log
  grep -E "Test Case .*(passed|failed)" uitest.log | sed -E 's/^.*Test Case//' | head -60
  # crashes of the app during the run (simulator crash reports on this runner): top frames only
  # (from ios/, where this script moved to: a path from $0 found nothing, unnoticed, 2026-12-31)
  python3 scripts/sim_crashes.py "$STARTED" "$KIND" || echo "::warning::sim_crashes.py failed"
  exit $status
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
