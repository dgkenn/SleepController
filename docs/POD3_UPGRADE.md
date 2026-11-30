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
- **Vibration:** probed at start-up ("Pod alarm: writes ACCEPTED/REFUSED" in the daemon log).

Setup at home:

1. In the Eight Sleep app, set up the Pod 3 as a new Pod; choose the **right** side and the correct
   solo/couple mode (the Pod 2 being assigned "both" is part of why it never recorded).
2. Let it prime. Leave Autopilot off.
3. Create one wake alarm in the app (any time): the controller drives that slot.
4. Optional: remove the Pod 2 from the account once the Pod 3 is working.

Open questions, answered by the first nights: does Eight Sleep's feed carry heart rate, HRV,
breathing, stages and presence without a membership (`trends_keys`, `stages`, `presence` in
the report), and how late does it arrive.

## Phase 2 (optional): local control with free-sleep

Decide after 1-2 weeks on stock. Gains: no cloud, sub-second temperature changes, local
per-minute heart rate (validated against Apple Watches), and the raw piezo signal for
`adapters/bcg.py` (beat-to-beat HRV, second-by-second movement). Costs: opening the hub,
warranty, an unauthenticated web UI on the LAN, blocking Eight Sleep updates. The gates in
`recon/pod2_teardown.md` (necessity, reversibility, minimality) apply; `adapters/local_frank.py`
is the stub to fill.
