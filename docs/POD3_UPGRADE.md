# Pod 3 upgrade (November 2026)

The Pod 2 is being replaced by a Pod 3: model 10503, "Pod 3 (A18)", FCC ID 2AYXT61100001,
manufactured July 2023. That FCC ID is the one free-sleep lists for the **Pod 3 without an SD
card**, the variant its authors call impossible to brick when their directions are followed
(installed over the hub's debug header with a ~$70 cable, not by editing an SD card).

## Phase 1: stock Pod 3 on Eight Sleep's cloud (now)

Already in the controller:

- **Two Pods on one account.** `eightsleep_direct.choose_device` drives the app's current Pod if it
  is online, else the online one heard from most recently; while the driven Pod reads offline it
  looks again every 5 minutes, so the Pod 3 is picked up when it is plugged in, without a
  restart. `EIGHT_DEVICE_ID` overrides. The status report shows `devices_on_account`,
  `device_choice` and `device_model` under `controller.eight_sensors`.
- **The Pod's own stages as a rater.** Each recorded night's stages from the trends feed are
  stored in `pod_sleep` and compared with Apple's in `wearable_consensus` (rater `eightsleep`).
  Like AutoSleep and OpenVitals it only votes after agreeing with Apple on 3+ nights.
- **Nights start on bed presence** once the cover reports it (the state machine already leaves
  IDLE on `presence is True`; the Pod 2 never reported it).
- **Vibration:** works (verified on the bed 2026-12-01); the controller rings it at the smart-wake
  moment. Still probed at start-up ("Pod alarm: writes ACCEPTED/REFUSED" in the daemon log).

Setup at home:

1. In the Eight Sleep app, set up the Pod 3 as a new Pod; choose the **right** side and the correct
   solo/couple mode (the Pod 2 being assigned "both" is part of why it never recorded).
2. Let it prime. Leave Autopilot off.
3. Create one wake alarm in the app (any time): the controller drives that slot.
4. Optional: remove the Pod 2 from the account once the Pod 3 is working.

Open questions, answered by the first nights: does Eight Sleep's feed carry heart rate, HRV,
breathing, stages and presence without a membership (`trends_keys`, `stages`, `presence` in
the report), and how late does it arrive.

## Data feeds: the fastest source for each signal, and where it goes

Measured on this Pod 3 on 2026-11-30 (stock firmware, premium membership active).

| signal | fastest source (lag) | fallback | used by |
|---|---|---|---|
| bed presence | live feed `app-api /v1/devices/{id}/live` (~4 s; empty = exact 0) | trends heart-rate recency (30-40 min) | `read_frame.presence` -> night start (19:00-05:00), bed exit, wearable fusion gate |
| movement | live feed, 10 Hz activity (~4 s) | wearable / phone movement | `read_frame.movement` (bed outranks wrist while live) -> onset, arousal precursor, staging; `sensor_samples` source `pod_live` each tick |
| heart rate | Apple Watch over HeartBLE / Health Data Server (seconds) | Eight Sleep trends (30-40 min) | wearable fusion -> stager, onset, steering |
| breathing rate + regularity | live feed, autocorrelation of the still signal over 2 min (seconds; agreed with Eight Sleep's own rate in all but one window in thirty on the first night) | Eight Sleep trends (hourly) | `read_frame.respiratory_rate` (source `pod_live`) -> onset, arousal; `sensor_samples.respiratory_rate` / `breath_regularity` each tick -> bed-only stager training |
| HRV | Eight Sleep trends (5 min, 35-70 min late, stops when it closes its session) | Watch via Eight Sleep's Health sync (backfill), Apple Health after waking | frame -> data quality; recovery score |
| sleep stage | our live stager on the heart rate | Eight Sleep trends stage | steering; Eight Sleep's hypnogram -> `pod_sleep` -> morning consensus (gated rater) |
| water temperature | device GET (`{side}HeatingLevel`, each tick) | - | pod guard, thermal health, room estimate, heat/cool rates (`pod_epoch`) |
| bed surface / room temperature | trends `tempBedC` / `tempRoomC` (in a session) | room estimate from idle water | closed-loop feedback |
| taps | `app-api /v1/users/{id}/tap-history` (needs `from`) | - | Pod 3: only reported during an alarm |
| Pod's own night | trends sessions (every 20 min in the morning, else 3 h) | intervals | `pod_sleep` -> consensus |
| raw live stream | every line, gzip per night in `pod_live/` beside the database (private, 120 nights) | - | retraining the bed-only stager |

Not available from the cloud (all 404): any live heart-rate, HRV, breathing, presence or vitals
endpoint. The websocket `wss://app-api.8slp.net/v1/users/{id}/events` connects but sent nothing
in 70 s. With free-sleep (Phase 2) the raw piezo at 500 Hz, the bed surface temperature every
second and per-minute vitals become local.

## Phase 2: local control with free-sleep (real-time everything)

The controller is ready for it; only the Pod side needs doing at home.

### What each data flow becomes

| signal | stock (Eight Sleep cloud) | free-sleep + this project |
|---|---|---|
| temperature command | cloud, seconds, rate-limited | LAN, under a second, exact level (`/api/execute`) |
| water temperature per side | device GET | every tick (`/api/deviceStatus`) + raw `frzTemp` |
| bed SURFACE temperature (feedback) | only inside a cloud session, minutes late | every second, always (raw `bedTemp`) |
| room temperature | estimated from idle water | measured (raw `amb`) |
| heart rate / HRV / breathing | per minute, minutes late, may need a membership | per minute from the Pod (`/api/metrics/vitals`); heart rate validated by free-sleep vs Apple Watch |
| in bed | session-gated | `/api/metrics/presence` (capacitance + piezo) |
| movement | per-minute bins | every second from the 500 Hz piezo (`adapters/pod_raw.py`) |
| beat-to-beat HR/HRV | not available | experimental, from the raw piezo; logged as `pod_piezo` until validated against Apple |
| vibration alarm | works via the cloud alarm API (verified on the bed 2026-12-01); the controller rings it at the smart-wake moment | local, intensity 1-100, held and fired by the controller |
| cover taps | - | quad tap = "I'm awake"; double/triple = cooler/warmer via free-sleep's tap settings |

### Code

- `sleepctl/adapters/freesleep.py`: `FreeSleepClient`, the same interface as the cloud client.
  Selected by `FREESLEEP_URL=http://<pod-ip>:3000` in `deploy/.env` (no Eight Sleep login used).
- `scripts/pod_raw_forwarder.py`: runs on the Pod; posts the raw records once a second to
  `POST /api/pod/raw` (`services.ingest_pod_raw` -> `adapters/pod_raw.PodRawProcessor`).
- Status report: `pod_raw` (streaming, age, which signals; no readings).

### Steps at home (about an hour plus the hub opening)

1. Parts: TC2070-IDC tag-connect cable, FT232RL USB-serial adapter, Dupont wires (~$70).
2. Follow free-sleep's INSTALLATION.md for the Pod 3 without SD card (UART at 921600 baud).
   Disable the Eight Sleep update services in step 11 right away. Run its step 19 to block the
   Pod's internet (the LAN stays reachable), and enable biometrics
   (`sh /home/dac/free-sleep/scripts/enable_biometrics.sh`).
3. In free-sleep's web page (`http://<pod-ip>:3000`): set the time zone; turn OFF its
   temperature schedules, power schedule and alarms for the right side (the controller owns
   those); set double tap = cooler, triple tap = warmer, quad tap = nothing.
4. Give the Pod a fixed address in the router (DHCP reservation).
5. On the Pod (SSH), install the forwarder:

   ```sh
   cp pod_raw_forwarder.py /home/dac/pod_raw_forwarder.py
   cat > /etc/systemd/system/sleepctl-raw.service <<'UNIT'
   [Unit]
   Description=sleepctl raw sensor forwarder
   After=network-online.target
   [Service]
   Environment=SLEEPCTL_URL=http://192.168.1.163:3000/api
   Environment=SLEEPCTL_SIDE=right
   ExecStart=/home/dac/venv/bin/python /home/dac/pod_raw_forwarder.py
   Restart=always
   RestartSec=10
   [Install]
   WantedBy=multi-user.target
   UNIT
   systemctl daemon-reload && systemctl enable --now sleepctl-raw
   ```
6. On the controller computer, add `FREESLEEP_URL=http://<pod-ip>:3000` to `deploy\.env` and
   restart the computer. Remove the line (and restart) to go back to the Eight Sleep cloud.

Notes: free-sleep's web page has no login (anyone on the Wi-Fi can reach it). It reports
errors to Sentry, and its internet block keeps a short list of outside addresses open; check
what those are before relying on the Pod being fully offline. Return to stock:
remove the Pod from the Eight Sleep app, firmware-reset it (small button held at power-on),
set it up again. The gates in `recon/pod2_teardown.md` (necessity, reversibility, minimality)
were written for exactly this step: necessity is the real-time data above; reversibility is
free-sleep's documented reset for this no-SD Pod.
