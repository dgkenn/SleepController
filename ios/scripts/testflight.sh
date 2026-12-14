#!/bin/bash
# CI (GitHub Actions, macOS): sign the app with Apple-managed CLOUD SIGNING and upload it to
# TestFlight. Workflow: .github/workflows/ios-testflight.yml. Setup: docs/ios/TESTFLIGHT.md.
#
# Why cloud signing (and not the ios-without-mac skill's `signing` branch): this repository is
# PUBLIC. Xcode signs with an Apple-managed distribution certificate through the App Store
# Connect API key, so no certificate, private key or profile is ever stored anywhere -- the key
# lives only in GitHub Secrets and in this runner's temp dir for the length of the job. Xcode's
# automatic signing also registers the bundle IDs and enables the entitlements in project.yml
# (HealthKit, App Groups) on the first run.
#
# Results come back as check-run annotations (readable without a Mac or a GitHub login); the
# team ID and key IDs are GitHub secrets, so the runner masks them in every log line.
#
# Needs env: ASC_KEY_ID, ASC_ISSUER_ID, ASC_PRIVATE_KEY (full .p8 text), APPLE_TEAM_ID,
#            BUILD_NUMBER (must grow with every upload).
set -uo pipefail
cd "$(dirname "$0")/.."
ROOT="${GITHUB_WORKSPACE:-$(cd .. && pwd)}"
OUT=ci-out; rm -rf "$OUT"; mkdir -p "$OUT"
fail() { echo "::error::$*"; exit 1; }

for v in ASC_KEY_ID ASC_ISSUER_ID ASC_PRIVATE_KEY APPLE_TEAM_ID BUILD_NUMBER; do
  [ -n "${!v:-}" ] || fail "missing secret/variable $v -- see docs/ios/TESTFLIGHT.md (GitHub secrets)"
done

XC=$(ls -d /Applications/Xcode*.app 2>/dev/null | grep -vi beta | sort -V | tail -1)
if [ -n "$XC" ]; then sudo xcode-select -s "$XC"; fi
xcodebuild -version

# Pasted secrets often carry a trailing newline, spaces or Windows line ends; Apple then refuses
# the key (401). Normalise the IDs, and rebuild the .p8 from its base64 body.
ASC_KEY_ID=$(printf '%s' "$ASC_KEY_ID" | tr -d '[:space:]' | tr '[:lower:]' '[:upper:]')
ASC_ISSUER_ID=$(printf '%s' "$ASC_ISSUER_ID" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
APPLE_TEAM_ID=$(printf '%s' "$APPLE_TEAM_ID" | tr -d '[:space:]' | tr '[:lower:]' '[:upper:]')
export ASC_KEY_ID ASC_ISSUER_ID APPLE_TEAM_ID

# The API key, for this job only (deleted at the end, and the runner is discarded anyway).
KEY="${RUNNER_TEMP:-/tmp}/AuthKey_${ASC_KEY_ID}.p8"
BODY=$(printf '%s' "$ASC_PRIVATE_KEY" | sed 's/\\n//g' | tr -d '\r' \
       | sed -e 's/-----BEGIN PRIVATE KEY-----//' -e 's/-----END PRIVATE KEY-----//' | tr -d '[:space:]')
{ echo "-----BEGIN PRIVATE KEY-----"; printf '%s' "$BODY" | fold -w 64; echo; echo "-----END PRIVATE KEY-----"; } > "$KEY"
chmod 600 "$KEY"
trap 'rm -f "$KEY"' EXIT
grep -q "BEGIN PRIVATE KEY" "$KEY" || fail "ASC_PRIVATE_KEY is not the .p8 text (it must include the BEGIN/END PRIVATE KEY lines)"
# the key against App Store Connect first: a wrong ID fails here in seconds, not after the build
python3 scripts/asc_check.py "$KEY" || fail "App Store Connect API key check failed (see above)"
AUTH=(-allowProvisioningUpdates -authenticationKeyPath "$KEY"
      -authenticationKeyID "$ASC_KEY_ID" -authenticationKeyIssuerID "$ASC_ISSUER_ID")

command -v xcodegen >/dev/null || brew install xcodegen >/dev/null
for t in App Watch; do
  sips -z 1024 1024 ../dashboard/web/public/icon-512.png \
    --out "$t/Assets.xcassets/AppIcon.appiconset/icon-1024.png" >/dev/null
done
xcodegen generate --spec project.yml || fail "xcodegen failed"

# Push (alerts from the box) and Time Sensitive (they break through Focus) exist only in this
# paid-account build: a free-account sideload of ci_build.sh's IPA can't sign them, so they are
# added to the generated (git-ignored) entitlements here, not in project.yml. "production": the
# archive is signed for App Store distribution (below), whose profiles carry production push.
ENT=App/SleepCtl.entitlements
[ -f "$ENT" ] || fail "xcodegen did not write $ENT"
/usr/libexec/PlistBuddy -c "Add :aps-environment string production" "$ENT" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Set :aps-environment production" "$ENT"
/usr/libexec/PlistBuddy -c "Add :com.apple.developer.usernotifications.time-sensitive bool true" "$ENT" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Set :com.apple.developer.usernotifications.time-sensitive true" "$ENT"
# HomeKit (the bedroom's thermostat / sensor: App/RoomSensors.swift), paid builds only as well.
/usr/libexec/PlistBuddy -c "Add :com.apple.developer.homekit bool true" "$ENT" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Set :com.apple.developer.homekit true" "$ENT"

errors() {   # $1 = log: the lines that explain a failed archive/export/upload, as one annotation
  grep -E ': (fatal )?error: |^error: |^xcodebuild: error|No profiles|[Pp]rovisioning profile|requires a provisioning|[Ss]igning for|entitlement|ITMS-[0-9]+|Error Domain|not (be )?found|is not available|No Accounts|Cloud signing|App Store Connect' "$1" \
    | sed -e "s|$ROOT/||g" | awk '!seen[$0]++' | head -14 | awk '{printf "%s%%0A", $0}'
}

# 1. Archive UNSIGNED, then stamp each bundle with its own entitlements (ad-hoc signature).
#    Automatic signing always archives for development first, and development profiles need a
#    registered device on the team ("Your team has no devices"). The export below re-signs
#    everything for App Store distribution in the cloud, taking the entitlements (HealthKit, the
#    App Group, push, HomeKit) from these signatures; distribution profiles need no device.
xcodebuild -project SleepCtl.xcodeproj -scheme SleepCtl -configuration Release \
  -destination 'generic/platform=iOS' -archivePath "$OUT/SleepCtl.xcarchive" \
  -derivedDataPath build \
  CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO CODE_SIGN_IDENTITY="" \
  DEVELOPMENT_TEAM="$APPLE_TEAM_ID" CURRENT_PROJECT_VERSION="$BUILD_NUMBER" \
  archive > "$OUT/archive.log" 2>&1
status=$?
tail -30 "$OUT/archive.log"
[ $status -eq 0 ] || fail "archive failed:%0A$(errors "$OUT/archive.log")"
A="$OUT/SleepCtl.xcarchive/Products/Applications/SleepCtl.app"
stamp() {   # $1 bundle, $2 entitlements file
  [ -d "$1" ] || fail "missing bundle $1"
  [ -f "$2" ] || fail "missing entitlements $2"
  codesign --force --sign - --timestamp=none --generate-entitlement-der --entitlements "$2" "$1" \
    || fail "could not stamp $(basename "$1")"
}
# inside out: the Watch's widget, the Watch app, the phone's widget, then the app
WATCH=$(ls -d "$A"/Watch/*.app 2>/dev/null | head -1)
if [ -n "$WATCH" ]; then
  for x in "$WATCH"/PlugIns/*.appex; do [ -d "$x" ] && stamp "$x" WatchWidgets/SleepCtlWatchWidgets.entitlements; done
  stamp "$WATCH" Watch/SleepCtlWatch.entitlements
fi
for x in "$A"/PlugIns/*.appex; do [ -d "$x" ] && stamp "$x" Widgets/SleepCtlWidgets.entitlements; done
stamp "$A" "$ENT"
# An unsigned archive carries no team, and the export then fails to sign in ("team: (null)",
# "Authentication failed"): record the team in the archive's metadata as a signed one would.
AI="$OUT/SleepCtl.xcarchive/Info.plist"
/usr/libexec/PlistBuddy -c "Add :ApplicationProperties:Team string $APPLE_TEAM_ID" "$AI" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Set :ApplicationProperties:Team $APPLE_TEAM_ID" "$AI"
echo "::notice::archived build $BUILD_NUMBER"

# 2. What is inside (no team ID in the output: entitlement KEYS only).
APP="$OUT/SleepCtl.xcarchive/Products/Applications/SleepCtl.app"
[ -d "$APP" ] || fail "the archive has no SleepCtl.app"
ents() { codesign -d --entitlements :- "$1" 2>/dev/null | plutil -convert json -o - - 2>/dev/null \
           | python3 -c 'import json,sys; print(",".join(sorted(json.load(sys.stdin))))' 2>/dev/null; }
echo "::notice::inside: widgets=[$(ls "$APP/PlugIns" 2>/dev/null | tr '\n' ' ')] watch=[$(ls "$APP/Watch" 2>/dev/null | tr '\n' ' ')] | app entitlements: $(ents "$APP")"
[ -n "$(ls "$APP/Watch" 2>/dev/null)" ] || echo "::warning::no Watch app embedded"

# 3. Export: re-sign for App Store distribution (cloud signing), into an .ipa here.
cat > "$OUT/export.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>method</key><string>app-store-connect</string>
  <key>destination</key><string>export</string>
  <key>signingStyle</key><string>automatic</string>
  <key>teamID</key><string>${APPLE_TEAM_ID}</string>
  <key>uploadSymbols</key><true/>
  <key>manageAppVersionAndBuildNumber</key><false/>
</dict></plist>
PLIST
xcodebuild -exportArchive -archivePath "$OUT/SleepCtl.xcarchive" \
  -exportOptionsPlist "$OUT/export.plist" -exportPath "$OUT/export" "${AUTH[@]}" \
  > "$OUT/export.log" 2>&1
status=$?
rm -f "$OUT/export.plist"
tail -40 "$OUT/export.log"
if [ $status -ne 0 ]; then
  # Xcode's own distribution log says what Apple answered (secrets are masked by GitHub)
  DL=$(grep -oE '/[^ ]*\.xcdistributionlogs' "$OUT/export.log" | head -1)
  if [ -n "$DL" ] && [ -d "$DL" ]; then
    detail=$(grep -hiE -B2 -A4 'authenticat|status code|401|403|forbidden|not authori|denied' \
             "$DL"/IDEDistribution*.log 2>/dev/null | grep -viE 'bearer|authorization:|DVTFilePath' \
             | sed -E 's/^[0-9: .-]+//' | awk '!seen[$0]++' | head -16 | cut -c1-300 \
             | awk '{printf "%s%%0A", $0}')
    echo "::error::distribution log:%0A$detail"
  fi
  fail "export (distribution signing) failed:%0A$(errors "$OUT/export.log")"
fi
IPA=$(ls "$OUT"/export/*.ipa 2>/dev/null | head -1)
[ -n "$IPA" ] || fail "export made no .ipa"
echo "::notice::signed for distribution: $(basename "$IPA")"

# 4. Upload. altool finds the key by ID in ~/.appstoreconnect/private_keys.
mkdir -p ~/.appstoreconnect/private_keys
cp "$KEY" ~/.appstoreconnect/private_keys/"AuthKey_${ASC_KEY_ID}.p8"
trap 'rm -f "$KEY" ~/.appstoreconnect/private_keys/AuthKey_*.p8' EXIT
xcrun altool --upload-app -f "$IPA" -t ios --apiKey "$ASC_KEY_ID" --apiIssuer "$ASC_ISSUER_ID" \
  > "$OUT/upload.log" 2>&1
status=$?
tail -30 "$OUT/upload.log"
if [ $status -ne 0 ]; then
  if grep -qiE "no suitable application records|Could not find.*app" "$OUT/upload.log"; then
    fail "signed OK, but App Store Connect has no app for com.dgkenn.homebase yet: create it (docs/ios/TESTFLIGHT.md, step 5), then run this again"
  fi
  fail "upload failed:%0A$(errors "$OUT/upload.log")"
fi
echo "::notice::build $BUILD_NUMBER uploaded to App Store Connect. TestFlight shows it after processing (about 5-30 min)."
