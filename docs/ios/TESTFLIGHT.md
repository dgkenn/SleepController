# SleepCtl on TestFlight (paid Apple Developer Program, no Mac)

GitHub's Macs build and sign the app; TestFlight installs it on the iPhone and the Watch. No
Sideloadly, no 7-day re-signing. Workflow: `.github/workflows/ios-testflight.yml`, script:
`ios/scripts/testflight.sh`. The unsigned build (`ios.yml`, Sideloadly) keeps running as before.

## Why it differs from the ios-without-mac skill

That skill stores an encrypted signing key on a `signing` branch and publishes TestFlight crash
logs and feedback screenshots on a `ci-reports` branch. This repository is **public**, so:

- **Signing is Apple-managed (cloud signing).** Xcode uses the App Store Connect API key to get
  a distribution certificate and profiles from Apple for each build. Nothing is stored: the key
  exists only in GitHub Secrets and, for the length of a job, in the runner's temp folder.
- **Only build results come back here**, as check-run annotations (build number, what is
  inside the app, errors). The team ID and key IDs are secrets, so GitHub masks them in logs.
- **Crash logs and feedback stay in App Store Connect.** For debugging on the phone, the app's
  own diagnostics are copied into the chat.

## One-time setup (owner)

1. **API key.** appstoreconnect.apple.com → Users and Access → Integrations → App Store Connect
   API → (first time: Request Access) → Team Keys → **+**. Name `github-ci`, access **Admin**
   (cloud signing creates certificates and profiles). Note the **Issuer ID** and **Key ID**;
   **Download** the `.p8` (only once; keep it in Files or a password manager).
2. **Team ID.** developer.apple.com → Account → Membership details → **Team ID** (10 characters).
3. **GitHub secrets.** github.com → dgkenn/SleepController → Settings → Secrets and variables →
   Actions → **New repository secret**, four times:

   | Name | Value |
   |---|---|
   | `ASC_KEY_ID` | Key ID |
   | `ASC_ISSUER_ID` | Issuer ID |
   | `ASC_PRIVATE_KEY` | the whole `.p8` text, with the BEGIN/END PRIVATE KEY lines |
   | `APPLE_TEAM_ID` | Team ID |

   On an iPhone, to copy the `.p8` text: Files → long-press it → Rename to end in `.txt` → open →
   Select All → Copy. **Never paste any of these into a chat**; if one ends up there, revoke the
   key in App Store Connect and make a new one.
3b. **One device.** Automatic signing archives for development first, which Apple only allows
   with at least one device on the team: developer.apple.com → Certificates, Identifiers &
   Profiles → Devices → **+** → iOS, a name, the iPhone's UDID (Sideloadly or the Apple Devices
   app shows it; never commit it, the repository is public).
4. **First build** (Claude pushes a `[testflight]` commit). It signs, and in doing so registers
   `com.dgkenn.homebase`, `.widgets`, `.watchkitapp` and `.watchkitapp.widgets` with HealthKit and the App Group. The
   upload then fails once with "no app record": that is expected.
5. **App record.** appstoreconnect.apple.com → Apps → **+** → New App → iOS, name (unique on the
   App Store; e.g. "SleepCtl Bed"), language, Bundle ID **com.dgkenn.homebase**, SKU anything.
6. **Second build** (Claude again) uploads. After 5-30 min of processing: App Store Connect →
   the app → TestFlight → Internal Testing → **+** → group → add yourself → enable automatic
   distribution.
7. **Install.** TestFlight app on the iPhone → SleepCtl → Install. The Watch app installs by
   itself if Watch app → General → Automatic App Install is on; otherwise Watch app → Available
   Apps → Install.

TestFlight builds expire after 90 days; internal testers need no review.

Status 2026-12-13: secrets set and the app registered by the owner. The first key was a
developer-portal key (APNs etc.), which App Store Connect refuses; replaced by a Team Key (Admin).

## Day to day

A commit with `[testflight]` in its message (or GitHub → Actions → iOS TestFlight → Run
workflow) builds and uploads; the build number is the run number × 10. Results:
`curl -s https://api.github.com/repos/dgkenn/SleepController/commits/<sha>/check-runs`, then
`.../check-runs/<id>/annotations`. Public repositories have unlimited macOS minutes.
