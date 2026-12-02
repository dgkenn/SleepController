# Riskless paths to faster data

> **Obsolete (2026-12-02): Pod 2 era.** Written for the Pod 2 without an Autopilot membership. Superseded by [POD3_UPGRADE.md](POD3_UPGRADE.md), [VERITY_RESEARCH.md](VERITY_RESEARCH.md) and [APPLE_WATCH.md](APPLE_WATCH.md); the `raw_capture` adapter stub and `BLEHeartRateSource` have been removed. Kept as background; do not plan from it.

The Eight Sleep cloud floor is ~60s for vitals (a rooted Pod is no faster — its firmware derives
HR/HRV per minute; only the raw piezo waveform is faster, and that needs root). Device risk only
ever comes from touching the device. So there are exactly two **zero-device-risk** ways to chase
faster, arousal-relevant physiology:

## 1. Passive capture (free to *try*, only pays off if plaintext)
Observe — never redirect — the Pod's raw upload to `raw-api-upload.8slp.net:1337` via a managed-
switch port mirror or a passive tap, and decode it **only if it's plaintext**. The Pod is never
modified and keeps syncing to Eight Sleep normally; the worst case is "we learn it's encrypted
and stop." See `sleepctl/recon/passive_capture.md` for the runbook and the plaintext-vs-TLS
go/no-go, and `sleepctl/recon/frame_decoder.py` for the analyzer + BCG beat detector (run it for a
synthetic self-test). Pipeline: **capture → analyze → decode → feed a `PodSensorSource`** (the
gated `raw_capture.py` stub) with zero controller changes.

Honest caveat: pinning on `:1337` is unverified (likely TLS). This path is the risk-free way to
find out; if encrypted, it's a dead end short of rooting (out of scope).

## 2. Wearable fusion (GUARANTEED fast data, zero Pod dependency)
A separate sensor — a $20 BLE chest strap / wrist HR + accelerometer, or a bedside non-contact
radar — gives **sub-second movement and faster HR** with no risk to the Pod (it's a different
device). `sleepctl/adapters/wearable.py` provides `FusedPodSensorSource`, which overlays a fresher
wearable sample onto the Pod frame the controller already consumes — so the precursor / wake-risk
detectors see fast movement/HR with **no controller changes**, falling back to the Pod when the
wearable is stale or absent. A standard BLE Heart-Rate-Service reader (`BLEHeartRateSource`,
lazy-`bleak`) is included for real hardware; the simulated source backs the tests.

**Recommendation:** wearable fusion is the reliable win (movement is the highest-value fast
precursor, and it's guaranteed to work). Passive capture is a free side-bet worth running once
the Pod is back online — if `:1337` happens to be plaintext, it's a bonus raw-waveform source.

**Status update:** wearable fusion was built out well beyond the `BLEHeartRateSource` baseline
described above — the Polar Verity Sense now streams its own accelerometer and pulse-to-pulse
intervals over Polar's PMD BLE service (not just generic HR), feeding both a data-quality guard and
a learned sleep-stager. See `VERITY_RESEARCH.md` and `deploy/VERITY_SENSOR.md` for the shipped
implementation; passive capture's status is unchanged (still an unverified, free side-bet, not
pursued further as of this writing).
