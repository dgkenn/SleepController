# Alerts on the iPhone (Apple push)

The box sends its alerts to the SleepCtl iPhone app as real notifications. The same alerts
also go out as Web Push to any browser that turned on alerts.

## What arrives, and how loud

| Alert | When | Interruption level |
|---|---|---|
| **No heart-rate source tonight** | The session is running on the learned bedtime curve because no heart rate is coming in. At most once a night. | Sound before midnight (you are probably still awake and can put the Watch on); silent after. |
| **Pod schedule tried to cool you — blocked** | Something outside SleepCtl (the Eight Sleep app or its schedule) set the bed much colder at night, and the daemon put it back. At most once every 3 hours. | Silent (already handled). |
| **Remote access is down** | The Tailscale funnel has been down for 30+ minutes. Once a day, 08:00–22:00 only. | Normal. |
| **Last night's report is ready** | The night has been closed out (you got up, the summary is saved) and the bed is idle, between 05:00 and 13:00. Once a day. | Normal. |
| Night failures: bed offline, water empty, commands stuck, control loop stalled, prime stuck, low water, frozen telemetry | As before: at most once an hour per problem, only when it matters. | Time Sensitive (breaks through Sleep Focus). |
| Tonight will not work (pre-bed NO-GO) | Evening preflight. | Time Sensitive. |
| Time to wake up | Smart wake. | Time Sensitive. |

Code: `dashboard/api/app/services.py`:
- `_phone_push`: sends every alert by both routes.
- `_detect_night_info_conditions`: the first two rows of the table.
- `check_daytime_alerts`: the remote-access and report rows.

The Apple-push sender is `dashboard/api/app/apns.py`. It needs no `cryptography` package: its ES256 signer is checked against RFC 6979 and OpenSSL in `dashboard/api/tests/test_apns_push.py`. It sends over HTTP/2 using `httpx` + `h2`, which the watchdog installs once.

## Setup (owner, once)

1. **Use the TestFlight build.** Only the TestFlight build can receive push; a Sideloadly install can't sign the push entitlement. See `TESTFLIGHT.md`. On first launch, allow notifications.
2. **Create an APNs key.**
   1. On developer.apple.com, go to Certificates, IDs & Profiles → Keys → **+**.
   2. Name it "SleepCtl push", tick **Apple Push Notifications service (APNs)**, then Continue → Register.
   3. **Download** the `AuthKey_XXXXXXXXXX.p8` file. Apple lets you download it only once.
   4. Note the **Key ID** (10 characters) and your **Team ID** (top right of the page).
3. **Put the key on the box, not in the repo.**
   1. Save the `.p8` in a folder outside the checkout, for example `C:\Users\<you>\secrets\`.
   2. Add these lines to `deploy\.env`:
      ```
      APNS_KEY_PATH=C:\Users\<you>\secrets\AuthKey_XXXXXXXXXX.p8
      APNS_KEY_ID=XXXXXXXXXX
      APNS_TEAM_ID=YYYYYYYYYY
      ```
   3. The watchdog restarts the API with the new environment within 5 minutes.
4. **Check it.**
   1. Open the app once so it registers.
   2. `GET /push/apns/status` should report `configured: true`, `devices` of 1 or more, and `http2: true`. It shows presence only, never the key, the IDs or the token.
   3. Send yourself a test: `POST /diag/action/test-alert`.

The key, Key ID and Team ID must never be committed or pasted into chat: this repository is public.

## Details

- Device tokens live in the box's database (`apns_devices`).
  - A token Apple reports as gone (410, `Unregistered`, `BadDeviceToken`) is deleted.
  - The app re-sends its token whenever it changes, and otherwise once a day when opened.
- The signing JWT is cached for 40 minutes; Apple accepts tokens 20–60 minutes old. If Apple rejects the token, the cache is cleared.
- Alerts in the same category replace one another (`apns-collapse-id`) and group together (`thread-id`).
- Without a key, without HTTP/2, or with no registered phone, sending is a quiet no-op. Web Push and everything else carry on.
