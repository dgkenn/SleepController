#!/usr/bin/env python3
"""Polar Verity Sense -> SleepController bridge (zero device risk to the Pod).

Reads a dedicated BLE Heart Rate sensor -- a **Polar Verity Sense** armband (or any standard
0x180D Heart Rate Service device, incl. a Polar H10 chest strap) -- and forwards its heart rate
plus beat-to-beat RR intervals to the dashboard's ``/hr/ingest`` endpoint. The API computes HRV
(RMSSD) from the RR intervals and MERGES this authoritative cardiac signal with the iPhone
accelerometer's movement (``/bcg/ingest``) into a single fused frame the controller consumes.

Two transports are supported (``--mode``):

  * ``hr``  -- the generic 0x180D Heart Rate Service (HR + RR). The long-standing production path.
  * ``pmd`` -- Polar's vendor **Polar Measurement Data** service, which additionally gives us the
    armband's OWN triaxial accelerometer (ACC) and pulse-to-pulse intervals (PPI, with a per-beat
    error estimate and blocker bit). ACC means actigraphy WITHOUT the user's iPhone, in the same
    modality/units as the PhysioNet training data.
  * ``auto`` (default) -- try PMD, degrading per stream: ACC refused -> PPI only; PPI refused ->
    ACC plus the generic HR service for HR/RR; both refused (or no PMD service) -> the generic HR
    path for that session. The log always states which streams actually started.

Two Verity quirks worth knowing when reading the log:

  * With PPI enabled the device only updates HR every ~5 s and the FIRST PPI batch takes ~25 s to
    arrive. That silence is normal; nothing here treats it as a failure or reconnects during the
    ``--pmd-grace-seconds`` window.
  * If PPI never arrives (or its start is refused), the armband may have been left in **SDK mode**
    by another app -- SDK mode disables the on-device HR/PPI algorithms. We never enable SDK mode
    and deliberately implement no opcode for it; we just detect the symptom and tell the user to
    power-cycle the armband.

In PMD mode the POST body gains an ``acc`` block of actigraphy counts computed exactly the way
``scripts/reduce_motion_activity.py`` computes the training counts::

    {"hr": 58.0, "rr": [948.0, ...], "source": "verity",
     "acc": {"pim":.., "zcm":.., "mad":.., "std":.., "pmax":.., "n":.., "fs":52,
             "gait":true, "cadence_hz":1.9, "gait_conc":0.39}}   # gait only when detected

The Verity is a SEPARATE device: nothing here ever touches, modifies, or risks the Eight Sleep
Pod. This is the physiology path that works even when the Pod's own sleep-tracking is unavailable
(e.g. no Eight Sleep membership).

Runs unattended with an auto-reconnect loop; the watchdog can launch it (set SLEEPCTL_VERITY=1 in
deploy\\.env). Run it by hand any time:

    python scripts/verity_forwarder.py                       # auto-discover a Polar sensor
    python scripts/verity_forwarder.py --scan                 # just list sensors, then exit
    python scripts/verity_forwarder.py --address AA:BB:...    # pin a specific device
    python scripts/verity_forwarder.py --url http://localhost:8000/hr/ingest --token <TOKEN>

Requires ``bleak`` (``pip install bleak``) and a Bluetooth adapter. On Windows the Verity must
first be paired/available to the OS; put the armband in HR broadcast mode (single press -> the
LED shows the Bluetooth/HR mode).
"""
from __future__ import annotations

import argparse
from collections import deque
import asyncio
import math
import json
import re
import os
import sys
import time
import urllib.request
from pathlib import Path

try:  # running as a script puts scripts/ on sys.path; importing it as a module may not
    import polar_pmd as pmd
except ImportError:  # pragma: no cover - import-path fallback
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import polar_pmd as pmd

# The repo root must be importable for the shared respiratory estimator -- the forwarder runs as
# a bare script from scripts/, so it is not on sys.path by default.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sleepctl.controller import respiration  # noqa: E402

# Standard BLE Heart Rate Measurement characteristic (GATT 0x2A37).
HR_MEASUREMENT_UUID = "00002a37-0000-1000-8000-00805f9b34fb"
# Standard BLE Battery Level characteristic (GATT 0x2A19), uint8 percent. The Verity exposes it,
# and NOT reading it cost a whole night: the band ran 25.5 h unattended and died flat at 00:01
# mid-sleep with nothing anywhere reporting how much charge was left.
BATTERY_LEVEL_UUID = "00002a19-0000-1000-8000-00805f9b34fb"

#: Warn at/below this percent -- roughly a night's margin on a band that streams ~20 h full.
_BATTERY_WARN_PCT = 40
# Names we'll auto-match when scanning (case-insensitive substring).
_NAME_HINTS = ("polar", "verity", "sense", "h10", "oh1")
# An Apple Watch has no Bluetooth heart-rate output of its own; a broadcaster app on it (HeartBLE,
# Echo, ...) or on the iPhone (HRM) re-advertises its heart rate as a standard 0x180D strap. Tried
# after the Polar names, so a worn Verity still wins; the 0x180D fallback below catches any
# broadcaster whose name is not listed here.
_WATCH_HINTS = ("heartble", "echo", "apple watch", "watch", "hrm", "heart rate")


_DEFAULT_SOURCE = "verity"


def _source_for(matched_kind, current: str) -> str:
    if current != _DEFAULT_SOURCE and current not in ("apple_watch_ble", "ble_hr"):
        return current                       # set explicitly on the command line
    if matched_kind == "watch":
        return "apple_watch_ble"
    if matched_kind == "hr_service":
        return "ble_hr"
    return _DEFAULT_SOURCE


def _repo_root() -> Path:
    here = Path(__file__).resolve().parent.parent
    return here


def _load_env(root: Path) -> dict:
    """Parse deploy\\.env into a dict (same KEY=VALUE style as the PowerShell scripts). Missing
    file -> empty dict. Used only to pick up BCG_INGEST_TOKEN and a URL override; never printed."""
    out: dict[str, str] = {}
    env_path = root / "deploy" / ".env"
    try:
        for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return out


def _parse_hr_measurement(data: bytearray) -> tuple[int | None, list[float]]:
    """Decode a Heart Rate Measurement notification into (hr_bpm, [rr_ms, ...]) per the GATT spec.

    flags byte: bit0 = HR value format (0: uint8, 1: uint16); bit3 = Energy Expended present;
    bit4 = RR-Interval(s) present. RR intervals are uint16 little-endian in units of 1/1024 s.
    """
    if not data:
        return None, []
    flags = data[0]
    idx = 1
    hr: int | None = None
    if flags & 0x01:  # 16-bit HR
        if len(data) >= idx + 2:
            hr = int.from_bytes(data[idx:idx + 2], "little")
            idx += 2
    else:  # 8-bit HR
        if len(data) >= idx + 1:
            hr = data[idx]
            idx += 1
    if flags & 0x08:  # Energy Expended present (uint16) -> skip it
        idx += 2
    rr_ms: list[float] = []
    if flags & 0x10:  # RR intervals present
        while idx + 1 < len(data):
            raw = int.from_bytes(data[idx:idx + 2], "little")
            idx += 2
            rr_ms.append(raw * 1000.0 / 1024.0)  # 1/1024 s units -> milliseconds
    return hr, rr_ms


def _redact(url: str) -> str:
    """URL with any ``token=`` query value masked.

    The ingest URL carries BCG_INGEST_TOKEN as a query parameter, and logging it verbatim wrote
    the live token in plaintext into .run\verity.log -- a file nothing rotates, that the
    diagnostics bundle copies, and that is readable by anything running as this user.
    """
    return re.sub(r"(token=)[^&\s]+", r"<redacted>", url or "")


def _carries_data(payload: dict) -> bool:
    """True when a POST body carries physiology (hr, rr or accelerometer counts), as opposed to
    a status-only body (battery_pct, link state)."""
    return bool(payload.get("hr") is not None or payload.get("rr") or payload.get("acc"))


def _post(url: str, payload: dict, timeout: float = 5.0):
    """POST a batch and RETURN the parsed response.

    The response was previously read and thrown away, which cost a whole night: it carries the
    server's ``not_worn`` verdict, and without it this process happily held a BLE connection to a
    band sitting on its charger. See ``_NOT_WORN_RELEASE_BATCHES``.
    """
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (local URL)
        raw = resp.read()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        parsed = None
    # Counted AFTER the round-trip succeeds AND the server accepted it: this is the "did this
    # session actually produce physiology" signal the recovery ladder escalates on. An attempt
    # that threw must not look productive, and neither must one the API answered with
    # {"ok": false} -- sixteen hours of rejected HR=0 batches looked like a healthy session.
    #
    # ...and only a batch that CARRIES physiology counts as productive (``data_posts``). The
    # battery reading and the link-state posts go through here too, and both are accepted by the
    # API -- so counting every accepted POST made each connect look productive on its own: the
    # battery post at connect time reset the barren ladder every session and logged a false
    # "recovered after N barren session(s)" for a band that then streamed nothing (audit
    # 2026-09-25). ``posts`` stays as the raw count of accepted POSTs for the logs.
    rejected = isinstance(parsed, dict) and parsed.get("ok") is False
    if not rejected:
        _STATS["posts"] += 1
        if _carries_data(payload):
            _STATS["data_posts"] = int(_STATS.get("data_posts", 0) or 0) + 1
            _STATS["last_data_at"] = time.monotonic()
        _reset_repeat_log()
    else:
        _log_repeating("api:rejected",
                       f"API rejected the batch ({parsed.get('error') or 'no reason given'})")
    return parsed


_LINK_REPOST_S = 120.0  # re-assert "connected" this often while streaming
#: A batch PIM at/above this inside the breathing window is gross movement: no rate that window.
_RESP_MOVEMENT_GATE_PIM = 2.5
#: The arm rotating more than this across the breathing window is a slow roll (a posture
#: change too gentle for the PIM gate); its 0.1-0.4 Hz energy would read as breathing.
_RESP_ROLL_GATE_DEG = 15.0
#: Beat-accurate HR from accepted PPI: window and the minimum beats to trust the median.
_PPI_HR_WINDOW_S = 8.0
_PPI_HR_MIN_BEATS = 3


def _gravity(samples_milli_g) -> "tuple | None":
    """Mean acceleration over a batch in g -- the gravity direction on the band, i.e. how the
    arm is lying. On the upper arm this tracks the trunk when the arm rests against it."""
    n = 0
    sx = sy = sz = 0.0
    for x, y, z in samples_milli_g:
        sx += x; sy += y; sz += z; n += 1
    if not n:
        return None
    return (round(sx / n / 1000.0, 4), round(sy / n / 1000.0, 4), round(sz / n / 1000.0, 4))


def _angle_deg(a, b) -> float:
    """Angle between two gravity vectors, degrees."""
    na = math.sqrt(sum(v * v for v in a)); nb = math.sqrt(sum(v * v for v in b))
    if na <= 1e-9 or nb <= 1e-9:
        return 0.0
    c = sum(x * y for x, y in zip(a, b)) / (na * nb)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def _best_respiration(mag_buf, axis_bufs, batch_pims, sample_hz: float, gravity_buf=None):
    """Breathing rate from whichever of |a|, x, y, z carries the most concentrated respiratory
    peak, or (None, None) when the window holds gross movement, a slow roll, or no axis passes
    the gates."""
    if any(p >= _RESP_MOVEMENT_GATE_PIM for p in batch_pims):
        return None, None
    if gravity_buf and len(gravity_buf) >= 2:
        if _angle_deg(gravity_buf[0], gravity_buf[-1]) >= _RESP_ROLL_GATE_DEG:
            return None, None
    best, best_axis = None, None
    for name, buf in (("mag", mag_buf), ("x", axis_bufs[0]), ("y", axis_bufs[1]), ("z", axis_bufs[2])):
        if len(buf) < 16:
            continue
        try:
            est = respiration.estimate_uniform(list(buf), sample_hz)
        except Exception:
            est = None
        if est is not None and (best is None or est.concentration > best.concentration):
            best, best_axis = est, name
    return best, best_axis


def _post_link(args, state: str, streams=None) -> None:
    """Tell the API the LINK changed, so the person wearing the band can be told too.

    The forwarder has always logged "connected" and "disconnected" -- into a file on a box the
    user does not look at. The question they actually have at 21:40 with the band on their arm
    is "is this thing working", and the only place that can reach them is a push from the API.
    So the link state is reported the same way the battery is: a data-free POST to /hr/ingest,
    handled before the "no hr/rr" rejection. Best-effort -- a failed status post must never
    take down the session it is describing.
    """
    try:
        payload = {"source": args.source, "link": state}
        if streams:
            payload["streams"] = list(streams)
        _post(args.url, payload)
    except Exception:
        pass
    # ...and a marker the watchdog reads before restarting this process on a code change: a
    # session streaming the PMD channels is not interrupted for a deploy (see Ensure-Verity).
    try:
        marker = _repo_root() / ".run" / "verity.streams"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(",".join(streams) if (state == "connected" and streams) else "",
                          encoding="ascii")
    except Exception:
        pass


#: Consecutive not-worn batches before we RELEASE the band. At the default ~2 s batch cadence
#: this is about 10 minutes -- long enough that real motionless deep sleep never trips it (the
#: server's not-worn test additionally requires a physiologically implausible RMSSD, measured at
#: 0/5685 on real sleeping samples and 4851/4851 on a charger), short enough to let go promptly.
_NOT_WORN_RELEASE_BATCHES = 300

#: How long to stay disconnected after releasing. A Verity on its charger must be left ALONE to
#: charge; reconnecting straight away would resume the drain that caused the outage.
_NOT_WORN_BACKOFF_S = 900.0

#: Ceiling on the escalating retry backoff after repeated failed sessions (see ``_main_async``).
#: Five minutes still reconnects promptly once the band is worn again, without hammering one
#: that is charging or stuck in SDK mode.
_MAX_SESSION_BACKOFF_S = 300.0

#: Shared release state. Module-level because BOTH session paths (PMD and the generic HR
#: fallback) must be able to let go, and ``_run_once`` -- which owns the reconnect -- has to see
#: the backoff. The PMD path is the one actually used in production.
_RELEASE = {"run": 0, "until": 0.0}

#: The release deadline, persisted as a WALL-CLOCK epoch time (monotonic time means nothing to
#: the next process). ``_RELEASE["until"]`` used to live in process memory only, and the process
#: does not survive the night it is protecting: a band on its charger answers every connect with
#: "device in charger" (code 13), each backoff minute used to count as a barren session, the
#: ladder asked for a Bluetooth adapter reset, and the watchdog's bthserv restart killed and
#: relaunched this forwarder -- which then had forgotten the backoff and reconnected straight
#: away to the band it had just released (audit 2026-09-25). Read on start; ignored once past.
_RELEASE_UNTIL_FILE = "verity-release-until"

#: What ``_run_once`` returns when no session was attempted because the release backoff is
#: still running, and when the session ended because the band is charging / not worn. Neither
#: is a barren session: nothing is wrong with the link, the band was LET GO on purpose, and
#: counting it escalated a band on its charger all the way to an adapter reset.
_OUTCOME_BACKOFF = "backoff"
_OUTCOME_RELEASED = "released"


def _release(why: str) -> None:
    """Let go of the band for ``_NOT_WORN_BACKOFF_S``, in memory AND on disk."""
    _RELEASE["until"] = time.monotonic() + _NOT_WORN_BACKOFF_S
    _RELEASE["off_arm"] = why
    try:
        run_dir = _repo_root() / ".run"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / _RELEASE_UNTIL_FILE).write_text(
            f"{time.time() + _NOT_WORN_BACKOFF_S:.3f}", encoding="ascii")
    except Exception:
        pass


def _load_release(root: Path) -> float:
    """Resume a release backoff a previous process started. Returns the seconds still to wait
    (0.0 when there is none, it has already passed, or the file is unreadable)."""
    try:
        until_wall = float((root / ".run" / _RELEASE_UNTIL_FILE).read_text(encoding="ascii").strip())
    except Exception:
        return 0.0
    remaining = until_wall - time.time()
    if not math.isfinite(remaining) or remaining <= 0.0:
        return 0.0
    # Never longer than one backoff: a clock step (or a hand-edited file) must not park the
    # forwarder for hours.
    remaining = min(remaining, _NOT_WORN_BACKOFF_S)
    _RELEASE["until"] = max(float(_RELEASE.get("until") or 0.0), time.monotonic() + remaining)
    return remaining


def _releasing() -> bool:
    """True while the band has been let go and must be left alone."""
    return float(_RELEASE.get("until") or 0.0) > time.monotonic()

#: --- redundancy layer 3: escalating RECOVERY across repeated barren sessions ----------------
#: ``fails`` in the reconnect loop only ever counted EXCEPTIONS, and a session that connects,
#: yields nothing and disconnects cleanly is not an exception -- it resets the counter. So the
#: single most common real failure (a band that accepts the link but streams nothing) looped at
#: the base retry interval forever with no escalation whatsoever. Count sessions that produced no
#: DATA instead, and escalate through qualitatively different recoveries rather than just waiting
#: longer: try the other transport, then stop trusting the cached address, then ask for the
#: Bluetooth stack itself to be reset.
#: ``data_posts`` counts only accepted POSTs that carried hr/rr/acc -- the productivity signal;
#: ``posts`` counts every accepted POST, status-only ones (battery, link) included.
_STATS = {"posts": 0, "data_posts": 0, "last_seen_at": 0.0, "acc_rung": 0, "last_data_at": 0.0}

# --- accelerometer rate ladder -------------------------------------------------------------
# Every PMD session since 2026-08-31 on the Windows box started PPI and ACC successfully and
# then delivered ZERO accelerometer frames and two rejected PPI samples before the stall guard
# dropped the link; the generic 1 Hz heart-rate service on the same link never missed a beat.
# ACC at 52 Hz is ~10-13 notifications a second of ~200 bytes; a central that cannot service
# that rate makes the band's PMD channel go quiet as a whole, PPI included. So after a session
# that stalled WITH the accelerometer running, the next session asks for less: half the rate,
# then no accelerometer at all (PPI still gives beat intervals and HR). The rung is persisted
# across forwarder restarts and climbs back to the top after a long clean stretch, so a better
# link (the Pi bridge) gets the full stream again without anyone touching it.
_ACC_FALLBACK_RATE_HZ = 26
#: An accelerometer that has started but delivered no frame within this long is not going to.
#: (PPI has a documented ~25 s warm-up; ACC has none -- it streams within a second or two.)
_ACC_PROBE_S = 45.0
#: The rate the ladder settled on, persisted as a RATE ("52" / "26" / "off") rather than a
#: position in the ladder: the ladder itself changes as rates are learned unsupported, so an
#: index written by one build means something else in the next. A file holding anything that
#: is not a rate we currently offer resumes at the top, which is also the honest answer for a
#: band whose stored rate has just been dropped from the ladder.
_ACC_RATE_FILE = "verity-acc-rate"
#: Rates this band has REFUSED outright. The Verity Sense streams accelerometer at 52 Hz and
#: rejects 26 Hz with "invalid sample rate" (code 8) -- see the refusal handler below.
_ACC_UNSUPPORTED_FILE = "verity-acc-unsupported"
#: Refusal codes that mean "this SAMPLE RATE is wrong", as opposed to "the link is too slow".
_ACC_RATE_ERRORS = (5, 8)      # invalid parameter, invalid sample rate
_ACC_RESTORE_AFTER_S = 3 * 3600.0


def _acc_ladder(cli_rate: int, unsupported=()) -> list:
    """Accelerometer rates to try, best first; ``None`` is "no accelerometer (PPI only)".

    Rates the band has refused are dropped: offering one again costs a whole session, and on
    2026-09-20 it cost a whole night (the ladder stepped to 26 Hz, the Verity refused it, and
    the accelerometer -- every marker gesture and the actigraphy wake detector with it -- was
    off from 22:37 to morning)."""
    bad = {int(x) for x in (unsupported or ())}
    rates = [int(cli_rate)]
    if int(cli_rate) > _ACC_FALLBACK_RATE_HZ:
        rates.append(_ACC_FALLBACK_RATE_HZ)
    rates = [r for r in rates if r not in bad] or [int(cli_rate)]
    return rates + [None]


def _load_unsupported_rates(root: Path) -> set:
    try:
        raw = (root / ".run" / _ACC_UNSUPPORTED_FILE).read_text()
    except Exception:
        return set()
    out = set()
    for part in raw.replace("\n", ",").split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


def _remember_unsupported_rate(root: Path, rate: int) -> set:
    """Record a rate the band refused, and return the full set."""
    rates = _load_unsupported_rates(root) | {int(rate)}
    _STATS["acc_unsupported"] = rates
    try:
        (root / ".run").mkdir(parents=True, exist_ok=True)
        (root / ".run" / _ACC_UNSUPPORTED_FILE).write_text(",".join(str(r) for r in sorted(rates)))
    except Exception:
        pass
    return rates


def _load_acc_rate(root: Path):
    """The persisted rate: an int, ``None`` for "no accelerometer", or "" when unset."""
    try:
        raw = (root / ".run" / _ACC_RATE_FILE).read_text().strip()
    except Exception:
        return ""
    if raw.lower() == "off":
        return None
    return int(raw) if raw.isdigit() else ""


def _save_acc_rate(root: Path, rate) -> None:
    try:
        (root / ".run").mkdir(parents=True, exist_ok=True)
        (root / ".run" / _ACC_RATE_FILE).write_text("off" if rate is None else str(int(rate)))
    except Exception:
        pass


def _rung_for_rate(ladder: list, rate) -> int:
    """Where a persisted rate sits in today's ladder; the top rung when it is no longer offered."""
    if rate == "":
        return 0
    if rate is None:
        return len(ladder) - 1
    try:
        return ladder.index(int(rate))
    except ValueError:
        return 0


def _next_acc_rung(rung: int, ladder_len: int, stall: "dict | None", streamed_s: float) -> int:
    """Where the ladder goes after a session: down one rung when the ACCELEROMETER SPECIFICALLY
    was the stream that failed, back to the top after a long clean stretch, else unchanged.

    "Specifically" means it delivered nothing at all while the beat-interval stream on the same
    link kept delivering. A stall where BOTH streams went quiet is a link that died (2026-09-20
    22:36: both restarts failed with "Not connected"), and stepping the accelerometer down for
    it treats a radio drop as an accelerometer fault."""
    if stall is not None and rung < ladder_len - 1 and stall.get("acc") is not None:
        acc_frames = stall.get("acc_frames")
        ppi_frames = stall.get("ppi_frames")
        acc_specific = (acc_frames == 0 and (ppi_frames or 0) > 0) if acc_frames is not None else False
        if acc_specific:
            return rung + 1
    if streamed_s >= _ACC_RESTORE_AFTER_S and rung > 0:
        return 0
    return rung

#: Last PMD control-point error code, so a start refused with "already in state" (6) can be
#: distinguished from a genuine refusal and recovered by stopping the stale stream first.
_PMD_LAST_ERROR: dict = {"code": None}

#: Backoff ceiling when the band WAS found this cycle but the connect failed. The escalating
#: ceiling (_MAX_SESSION_BACKOFF_S) exists to leave a band that is absent/charging alone; applying
#: it to a band that is sitting right there, advertising, and merely blocked by another central
#: means up to five minutes of not retrying after the blocker lets go. Observed 2026-08-27: ten
#: consecutive connect timeouts, each followed by a 300 s wait, while the band was visible in
#: every single scan.
_PRESENT_BACKOFF_S = 25.0

#: Consecutive barren sessions before each rung of the ladder.
_ALT_TRANSPORT_AFTER = 2     # the Verity exposes two independent streams -- try the other one
#: An HR-only session that exists ONLY because the transport alternation above led with the
#: generic service is a fallback, not a choice. Left alone it lasts until the band disconnects --
#: which on 2026-09-18 was the whole night: six "device not found" attempts while the band was
#: still off the arm counted as barren sessions, the seventh attempt connected in "hr" mode, and
#: the accelerometer + PPI were never asked for again. After this long of clean HR streaming the
#: link is dropped on purpose so the next session can lead with PMD again.
_FORCED_HR_RETRY_PMD_S = 20 * 60.0
#: ...but only this many times per run without PMD ever producing a frame. A band whose PMD
#: channel is genuinely dead (another central holds it) would otherwise cost a reconnect every
#: 20 minutes all night; after this many fruitless retries the HR-only session is left to run.
_MAX_PMD_RETRIES = 2
_REDISCOVER_AFTER = 3        # stop trusting a pinned/cached address; full rescan
_ADAPTER_RESET_AFTER = 5     # ask the watchdog to restart the Bluetooth stack
#: ...but only this many when the band was streaming to us MINUTES ago. A link lost mid-night is
#: not a band on its charger: 2026-09-18 23:08 the link dropped, six "not found" attempts took
#: 11 minutes, and the adapter reset that finally fixed it was rung five. Data that recent means
#: the band is on the arm within range, so the stack is the suspect and gets reset at rung two.
_ADAPTER_RESET_AFTER_RECENT = 2
_RECENT_DATA_S = 15 * 60.0
#: Silence on BOTH PMD streams for this long gets one stop/start of the streams on the live link
#: before the stall guard (2 min) drops the link. Cheaper than a reconnect, and the band's PMD
#: channel is known to go quiet while the connection itself stays perfectly healthy.
_PMD_RESTART_AFTER_S = 60.0
#: How often a receiver serving generic HR because another receiver holds PMD re-checks whether
#: that is still true, and how long PMD must be missing everywhere before it steps up.
_ROLE_CHECK_S = 120.0
_PMD_MISSING_BEFORE_STEPUP_S = 180.0

#: --- redundancy layer 1: a live LINK is not a live FEED --------------------------------------
#: BLE can hold a connection open long after notifications stop. Both session loops ran
#: ``while client.is_connected``, so a silent-but-connected band pinned the forwarder in a
#: session that would never produce another sample -- and because ``last_hr`` was never
#: invalidated, the flusher kept re-POSTing the SAME frozen heart rate every batch, indefinitely,
#: as though it were live. Measured 2026-08-26: 25 HR samples at 19:00 and nothing for the next
#: ten hours while the controller sat in a session it could never advance.
#:
#: Two independent guards, because they fail differently:
#:   * FRESHNESS -- a reading older than this is not sent at all. Stops a frozen value from
#:     being laundered into the pipeline as current physiology.
#:   * STALL -- no new notification for this long ends the session, which drops the link and
#:     forces a full rescan/reconnect. Recovers a wedged link instead of waiting for the OS.
#: Both are generous relative to real quiet periods: the Verity's own PPI warm-up is ~25 s and
#: it slows HR updates to ~5 s when PPI is enabled, so neither fires on normal behaviour.
_HR_MAX_AGE_S = 30.0
_STALL_TIMEOUT_S = 120.0


#: --- redundancy layer 2: process liveness, separate from data flow ---------------------------
#: The supervisor could only check that a verity_forwarder process EXISTED, which a wedged one
#: passes. This mirrors the daemon.heartbeat pattern the watchdog already trusts ("a file's mtime
#: is unambiguous"): the forwarder touches this every loop, so a stale file means WEDGED.
#:
#: Deliberately beats even while deliberately idle -- during the not-worn release backoff the
#: forwarder is doing exactly the right thing by holding off, and killing it then would restart a
#: fresh process that rescans immediately and reconnects to a band that is trying to charge.
#: (The backoff is also persisted to .run\verity-release-until -- see _RELEASE_UNTIL_FILE --
#: because a bthserv restart kills this process regardless.) Liveness and data flow are
#: different questions: data freshness is already measured at the ingest side.
def _beat(root: Path) -> None:
    try:
        run_dir = root / ".run"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "verity.heartbeat").write_text(
            time.strftime("%Y-%m-%dT%H:%M:%S"), encoding="ascii")
    except Exception:
        pass


#: A heart-rate notification only counts as DATA inside this band. The generic 0x180D service
#: keeps notifying HR = 0 when the band has no skin contact (sitting on the charger, on a desk),
#: and 0 is not None -- so every such notification refreshed the stall guard, the session never
#: ended, and the API rejected every batch as "no usable hr/rr" without the forwarder noticing.
#: Measured 2026-09-07: connected 05:29, sixteen hours of nothing landing, no log line at all.
_LIVE_HR_BPM = (25, 240)


def _is_live_hr(hr) -> bool:
    return hr is not None and _LIVE_HR_BPM[0] <= hr <= _LIVE_HR_BPM[1]


class _Freshness:
    """Monotonic 'when did real data last arrive' tracker shared by both session paths."""

    def __init__(self) -> None:
        self.t = time.monotonic()

    def note(self) -> None:
        self.t = time.monotonic()

    def age(self) -> float:
        return time.monotonic() - self.t


def _effective_mode(preferred: str, barren: int) -> str:
    """Which transport to try, given how many barren sessions we have had in a row.

    The Verity exposes TWO independent streams -- Polar's vendor PMD service (ACC + PPI) and the
    generic 0x180D Heart Rate service -- and they fail independently: PMD can be refused outright
    (a band left in SDK mode), while 0x180D keeps working, and a wedged PMD handshake can hang a
    session that plain HR would have sailed through. ``auto`` already degrades PMD->HR WITHIN one
    connection, but if the PMD handshake itself is what is wedging, every attempt wedges the same
    way. So after repeated barren sessions, alternate which stream we lead with.
    """
    if barren < _ALT_TRANSPORT_AFTER:
        return preferred
    # Alternate on each subsequent barren session so we never get stuck favouring the broken one.
    flip = ((barren - _ALT_TRANSPORT_AFTER) // _ALT_TRANSPORT_AFTER) % 2 == 0
    if preferred == "pmd":
        return "hr" if flip else "pmd"
    if preferred == "hr":
        return "pmd" if flip else "hr"
    return "hr" if flip else "pmd"      # "auto": lead with one service explicitly


def _grant_pmd_retry(stall: "dict | None") -> "float | None":
    """How long an HR-only fallback may run before the link is dropped to retry PMD, or None
    to leave it alone. Spends one unit of the per-run retry budget (``_MAX_PMD_RETRIES``);
    a stall after a productive PMD stretch (>= 10 min of frames) refills the budget, since
    a channel that works for a while and dies is worth chasing all night."""
    if stall and float(stall.get("streamed_s") or 0.0) >= 600.0:
        _STATS["pmd_retries"] = 0
    used = int(_STATS.get("pmd_retries", 0) or 0)
    if used >= _MAX_PMD_RETRIES:
        return None
    _STATS["pmd_retries"] = used + 1
    return _FORCED_HR_RETRY_PMD_S


def _refund_pmd_retry() -> None:
    """Give back a retry granted for a session that never OPENED a connection.

    The budget is for "HR-only sessions that ran and then dropped the link to try PMD again".
    Granting it before the scan charged it for every "device not found" as well: in HR-led mode
    two scans that never saw the band spent both retries, and the session that finally
    connected was left HR-only all night (audit 2026-09-25)."""
    used = int(_STATS.get("pmd_retries", 0) or 0)
    if used > 0:
        _STATS["pmd_retries"] = used - 1


def _request_adapter_reset(root: Path, barren: int) -> None:
    """Ask the watchdog to restart the Bluetooth stack (flag file, same protocol as
    update.request / restart.request).

    The forwarder cannot do this itself: restarting a system service needs rights this process
    does not have, and the watchdog already runs elevated from its Scheduled Task. Writing one
    flag file keeps the privileged action on the privileged side, and matches how every other
    escalated action in this system is requested.
    """
    # Running only as the Watch's backup (app/armband_backup.py): a band that is not there is
    # the normal case, and an adapter reset drops every Bluetooth device on the machine.
    if ((root / ".run" / "verity.auto").exists()
            and os.environ.get("SLEEPCTL_VERITY", "").strip().lower() in ("", "0", "false", "off", "no")):
        return
    try:
        run_dir = root / ".run"
        run_dir.mkdir(parents=True, exist_ok=True)
        flag = run_dir / "bt-reset.request"
        if flag.exists():
            return          # one pending request is enough; the watchdog rate-limits the rest
        flag.write_text(f"barren_sessions={barren}", encoding="ascii")
        _log(f"{barren} barren sessions -- requesting a Bluetooth adapter reset")
    except Exception:
        pass


def _note_worn_state(resp) -> bool:
    """Track consecutive not-worn verdicts; True means RELEASE the band now."""
    if resp is None:
        return False
    if not resp.get("not_worn"):
        _RELEASE["run"] = 0
        return False
    _RELEASE["run"] += 1
    if _RELEASE["run"] < _NOT_WORN_RELEASE_BATCHES:
        return False
    _log(f"not worn for {_RELEASE['run']} consecutive batches -- releasing the band so it can "
         f"idle/charge; reconnecting in {_NOT_WORN_BACKOFF_S / 60:.0f} min")
    _release("off_arm")
    _RELEASE["run"] = 0
    return True


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}", flush=True)


# Repeated-identical-failure throttle. This process runs unattended all night at a ~2s POST
# cadence, so a PERSISTENT failure -- a missing ingest token 401ing every batch is the likely one
# -- writes ~14k identical lines a night into .run\verity.log, which nothing rotates. Left running
# that is tens of MB a month onto the disk that also holds the SQLite DB, and a full disk fails
# WRITES while deletes still succeed, so it presents as the controller mysteriously losing data
# rather than as a disk problem. Log the first occurrence, then back off geometrically, always
# reporting the true count so the reduced volume never hides the severity.
_repeat_state: dict = {"key": None, "count": 0, "next_at": 1}


def _log_repeating(key: str, msg: str) -> None:
    """Log ``msg`` for a condition identified by ``key``, throttled while it keeps repeating."""
    st = _repeat_state
    if st["key"] != key:
        if st["key"] is not None and st["count"] > st.get("last_reported", 0):
            _log(f"(previous condition '{st['key']}' ended after {st['count']} occurrences)")
        st.update({"key": key, "count": 0, "next_at": 1, "last_reported": 0})
    st["count"] += 1
    if st["count"] >= st["next_at"]:
        suffix = f" [x{st['count']}]" if st["count"] > 1 else ""
        _log(msg + suffix)
        st["last_reported"] = st["count"]
        st["next_at"] = max(2, st["count"] * 4)


def _reset_repeat_log() -> None:
    """Clear the throttle after a success, so the next failure is reported immediately."""
    if _repeat_state["key"] is not None:
        _repeat_state.update({"key": None, "count": 0, "next_at": 1, "last_reported": 0})


def _adv_uuids(device, adv=None) -> list[str]:
    """Service UUIDs a scan result advertised (empty if the bleak backend doesn't expose them).

    Newer bleak dropped ``BLEDevice.metadata``; the UUIDs live on the scan's AdvertisementData
    (``service_uuids``). Reading only the old field left the 0x180D fallback matching nothing,
    so a heart-rate broadcaster with no name (an Apple Watch app, 2026-11-21) was invisible."""
    out: list[str] = []
    try:
        out += [str(u).lower() for u in (getattr(adv, "service_uuids", None) or [])]
    except Exception:
        pass
    try:
        out += [str(u).lower() for u in (device.metadata.get("uuids") or [])]
    except Exception:
        pass
    return out



def _addr_file(root: Path) -> Path:
    return root / ".run" / "verity.address"


def _remember_address(addr: str) -> None:
    """Persist an address we have actually connected to, so a later scan failure is survivable."""
    try:
        f = _addr_file(_repo_root())
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(str(addr), encoding="ascii")
    except Exception:
        pass


def _recall_address() -> str | None:
    try:
        return (_addr_file(_repo_root()).read_text(encoding="ascii").strip() or None)
    except Exception:
        return None


async def _discover(BleakScanner, address_hint: str | None):
    if address_hint:
        return address_hint
    # 20s, not 10. Advertising intervals are long, Windows' scanner is bursty, and a band that a
    # phone keeps grabbing only surfaces in SOME windows -- a short scan turns an intermittently
    # visible device into a permanently invisible one.
    _log("scanning for a Polar/BLE heart-rate sensor or a watch heart-rate broadcaster (20s)...")
    # Signal strength at discovery is the one number that says whether the radio is placed
    # well: a link that drops mid-night at -90 dBm is a placement problem, at -60 dBm it is not.
    rssi: dict = {}
    advs: dict = {}
    try:
        found = await BleakScanner.discover(timeout=20.0, return_adv=True)
        devices = []
        for _addr, (d, adv) in found.items():
            devices.append(d)
            advs[d.address] = adv
            try:
                rssi[d.address] = int(adv.rssi)
            except Exception:
                pass
    except TypeError:                     # older bleak without return_adv
        devices = await BleakScanner.discover(timeout=20.0)
    for hints in (_NAME_HINTS, _WATCH_HINTS):
        for d in devices:
            name = (d.name or getattr(advs.get(d.address), "local_name", None) or "").lower()
            if any(h in name for h in hints):
                _STATS["matched_kind"] = "polar" if hints is _NAME_HINTS else "watch"
                _log(f"found '{d.name}' at {d.address}"
                     + (f" (rssi {rssi[d.address]} dBm)" if d.address in rssi else ""))
                _STATS["last_rssi"] = rssi.get(d.address)
                return d.address
    # Fall back to any device advertising the HR service, if the backend exposes it.
    for d in devices:
        if any("180d" in u for u in _adv_uuids(d, advs.get(d.address))):
            _STATS["matched_kind"] = "hr_service"
            _log(f"found HR-service device '{d.name}' at {d.address}"
                 + (f" (rssi {rssi[d.address]} dBm)" if d.address in rssi else ""))
            _STATS["last_rssi"] = rssi.get(d.address)
            return d.address

    # Nothing matched. Say WHAT WAS THERE -- "no sensor found" alone cannot distinguish "the band
    # is off" from "the band is present but we failed to match it", and those need opposite fixes.
    seen = [f"{(d.name or '?')}@{d.address}" for d in devices]
    _log(f"no match among {len(devices)} advertising device(s): "
         + (", ".join(seen[:12]) if seen else "<none advertising at all>"))

    # LAST RESORT: try an address we have connected to before, even though it is not advertising.
    #
    # A BLE peripheral that is already connected to another central generally STOPS advertising,
    # so it is invisible to a scan while remaining perfectly healthy and connectable -- which is
    # exactly what a phone running Polar Flow does to it. On Windows a bonded device can often
    # still be opened directly by address through the OS's cached record, so a scan miss must not
    # be treated as "no device". Refusing to try is how a band that pairs fine with a phone looks
    # identical to a flat one.
    remembered = _recall_address()
    if remembered:
        _log(f"scan found nothing; trying the last known address {remembered} directly "
             f"(a band connected to another app stops advertising but stays connectable)")
        _STATS["via_last_resort"] = True
        return remembered
    return None


async def _scan_report(seconds: float) -> None:
    """--scan: list candidate sensors and exit. Never connects, never streams."""
    from bleak import BleakScanner  # lazy: only needed at runtime

    _log(f"scanning for BLE devices ({seconds:.0f}s)...")
    devices = await BleakScanner.discover(timeout=seconds)

    matches = []
    for d in devices:
        hr_service = any("180d" in u for u in _adv_uuids(d))
        if hr_service or any(h in (d.name or "").lower() for h in _NAME_HINTS):
            matches.append((d, hr_service))

    if matches:
        _log(f"{len(matches)} candidate heart-rate sensor(s):")
        for d, hr_service in matches:
            print(f"    {d.address}    {d.name or '(unnamed)'}"
                  f"{'  [0x180D heart-rate service]' if hr_service else ''}", flush=True)
        _log("pin one with:  python scripts/verity_forwarder.py --address <ADDRESS>")
    else:
        _log("no Polar/heart-rate sensor found.")
        _log("hint: put the Verity in HR mode (single press -> blue LED) and keep it awake, "
             "on the arm and close to this machine, then scan again.")
        if devices:
            _log(f"all {len(devices)} BLE devices seen this scan:")
            for d in devices:
                print(f"    {d.address}    {d.name or '(unnamed)'}", flush=True)
        else:
            _log("no BLE devices at all were seen -- check the Bluetooth adapter is present, "
                 "enabled, and not claimed by another app.")
    _log("note: if the armband connects but never produces HR/PPI -- " + pmd.SDK_MODE_REMEDY)


def _scan_main(args) -> int:
    """--scan entry point. Always exits 0: this is a diagnostic step in the setup script, so a
    missing dependency or absent adapter must print advice, not a traceback or a hard failure."""
    try:
        import bleak  # noqa: F401
    except Exception:
        _log("'bleak' is not installed, so no scan is possible. Run:  pip install bleak")
        return 0
    try:
        asyncio.run(_scan_report(args.scan_seconds))
    except KeyboardInterrupt:
        _log("scan stopped")
    except Exception as exc:
        _log(f"scan failed ({exc}); is a Bluetooth adapter present and enabled?")
    return 0


def _streams_url(ingest_url: str) -> str:
    """The API's stream-status endpoint next to the ingest one (same token query)."""
    return ingest_url.replace("/hr/ingest", "/hr/streams")


def _fetch_streams(args, timeout: float = 3.0):
    """``GET /hr/streams`` as a dict, or None when the API cannot answer (then act alone)."""
    try:
        req = urllib.request.Request(_streams_url(args.url), method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (local URL)
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _pmd_held_elsewhere(streams, my_source: str, max_age_s: float = 90.0) -> "str | None":
    """Name of ANOTHER receiver currently delivering the PMD streams (ACC/PPI), else None.

    Two receivers (the Windows box and a Pi at the bedside) can both hold a link to the band --
    the Verity accepts two centrals -- but its PMD channel serves ONE of them. So the second
    receiver takes the generic heart-rate service and stands by; if the PMD holder's data goes
    stale, it steps up on its next session. The API is the referee: it sees what actually
    lands, per source, rather than what each receiver believes it is sending."""
    if not isinstance(streams, dict):
        return None
    holder = streams.get("pmd_holder") or None
    if not holder or holder == my_source:
        return None
    ages = []
    for k in ("acc", "ppi"):
        st = streams.get(k) or {}
        if st.get("source") == holder and st.get("age_s") is not None:
            ages.append(float(st["age_s"]))
    if ages and min(ages) <= max_age_s:
        return str(holder)
    return None


async def _hr_session(client, args) -> None:
    """Generic 0x180D Heart Rate Service path (the long-standing production behaviour)."""
    _post_link(args, "connected", ["HR/RR (generic 0x180D)"])
    # Coalesce notifications into small batches so we POST a few times a second, not per-beat.
    batch_rr: list[float] = []
    last_hr: dict = {"v": None, "t": 0.0}
    last_flush = {"t": time.monotonic()}
    fresh = _Freshness()

    def _on_hr(_handle, data: bytearray) -> None:
        hr, rr = _parse_hr_measurement(data)
        if _is_live_hr(hr):          # HR = 0 is "no contact", not a reading -- see _LIVE_HR_BPM
            last_hr["v"] = hr
            last_hr["t"] = time.monotonic()
            fresh.note()
        if rr:
            batch_rr.extend(rr)
            fresh.note()

    async def _flusher(client) -> None:
        t0 = time.monotonic()
        link_epoch = 0
        max_s = getattr(args, "hr_session_max_s", None)
        # DATA posts, not all posts: the connect-time battery/link posts are accepted too, and
        # counting them let a session that never streamed a beat look "productive" here.
        posts0 = int(_STATS.get("data_posts", 0) or 0)
        role_next_check = _ROLE_CHECK_S
        while client.is_connected:
            await asyncio.sleep(args.batch_seconds)
            _beat(_repo_root())
            elapsed = time.monotonic() - t0
            epoch = int(elapsed // _LINK_REPOST_S)
            if epoch != link_epoch:          # see the PMD loop: a connect-time post can be lost
                link_epoch = epoch
                _post_link(args, "connected", ["HR/RR (generic 0x180D)"])
            # A fallback HR-only session is dropped on purpose after a while so the next one can
            # lead with PMD again (see _FORCED_HR_RETRY_PMD_S). Only once the session has been
            # productive: an unproductive one ends by the stall guard below anyway.
            if (max_s is not None and elapsed >= float(max_s)
                    and int(_STATS.get("data_posts", 0) or 0) > posts0):
                _log(f"HR-only session was a fallback after barren attempts; dropping the link "
                     f"after {elapsed / 60:.0f} min to try the accelerometer/PPI again")
                return
            # Standing by as the SECOND receiver: if the PMD holder's streams go missing for
            # long enough, drop this link so the next session leads with PMD ourselves.
            if getattr(args, "secondary_to", None) and elapsed >= role_next_check:
                role_next_check = elapsed + _ROLE_CHECK_S
                st = _fetch_streams(args)
                if st is not None and _pmd_held_elsewhere(st, args.source,
                                                          _PMD_MISSING_BEFORE_STEPUP_S) is None:
                    _log(f"PMD streams from '{args.secondary_to}' have been missing for over "
                         f"{_PMD_MISSING_BEFORE_STEPUP_S / 60:.0f} min -- dropping this HR-only "
                         "link to take over the accelerometer/PPI")
                    return
            # Layer 1a: never forward a stale reading. Without this the last value seen was
            # re-sent every batch forever once notifications stopped.
            hr = last_hr["v"]
            hr_age = time.monotonic() - (last_hr.get("t") or 0.0)
            if hr is not None and hr_age > getattr(args, "hr_max_age", _HR_MAX_AGE_S):
                hr = None
            rr = batch_rr[:]
            batch_rr.clear()
            # Layer 1b: a live link with a dead feed must END the session so the reconnect loop
            # can rescan, rather than sitting here until something else notices.
            if fresh.age() > getattr(args, "stall_seconds", _STALL_TIMEOUT_S):
                _log(f"no sensor data for {fresh.age():.0f}s while connected -- "
                     f"dropping the link to force a reconnect")
                return
            if hr is None and not rr:
                continue
            payload = {"source": args.source}
            if hr is not None:
                payload["hr"] = float(hr)
            if rr:
                payload["rr"] = rr
            try:
                resp = _post(args.url, payload)
                last_flush["t"] = time.monotonic()
                if _note_worn_state(resp):
                    return          # ends the flusher -> disconnect -> backoff before rescan
            except Exception as exc:  # network blip -> drop this batch, keep streaming
                _log_repeating(f"post:{type(exc).__name__}",
                               f"POST failed ({exc}); dropping batch")

    _log(f"subscribing to HR notifications; forwarding to {_redact(args.url)}")
    await client.start_notify(HR_MEASUREMENT_UUID, _on_hr)
    try:
        await _flusher(client)
    finally:
        try:
            await client.stop_notify(HR_MEASUREMENT_UUID)
        except Exception:
            pass


# --------------------------------------------------------------------------------------
# Polar PMD path (vendor service: ACC + PPI)
# --------------------------------------------------------------------------------------
async def _pmd_service_present(client) -> bool:
    """True if the device advertises Polar's PMD service. Unknown -> True (let START decide)."""
    services = None
    try:
        services = client.services
    except Exception:
        services = None
    if services is None:
        try:
            services = await client.get_services()  # bleak < 0.21
        except Exception:
            return True
    try:
        uuids = {str(s.uuid).lower() for s in services}
    except Exception:
        return True
    if not uuids:
        return True
    return pmd.PMD_SERVICE_UUID in uuids


async def _pmd_command(client, responses: "asyncio.Queue", cmd: bytes, what: str,
                       timeout: float) -> dict | None:
    """Write a control-point command and wait for its indication. None -> failed (already logged)."""
    # Cleared per command: the stale-stream retry keys off this, and a code left over from an
    # EARLIER stream would make an unrelated later failure (a timeout, a write error) look like
    # "already running" and trigger a stop/start against a stream that was never started.
    _PMD_LAST_ERROR["code"] = None
    while not responses.empty():
        try:
            responses.get_nowait()
        except Exception:
            break
    try:
        await client.write_gatt_char(pmd.PMD_CONTROL_UUID, cmd, response=True)
    except Exception as exc:
        _log(f"PMD {what}: write failed ({exc})")
        return None
    try:
        raw = await asyncio.wait_for(responses.get(), timeout=timeout)
    except asyncio.TimeoutError:
        _log(f"PMD {what}: no control-point response within {timeout}s")
        return None
    try:
        resp = pmd.parse_control_response(raw)
    except Exception as exc:
        _log(f"PMD {what}: unparseable response ({exc})")
        return None
    if not resp["ok"]:
        _log(f"PMD {what}: device refused ({resp['error']}, code {resp['error_code']})")
        _PMD_LAST_ERROR["code"] = resp.get("error_code")
        # The band tells us outright when it is CHARGING (PMD error code 13). That is the most
        # precise "leave me alone" signal available -- better than inferring not-worn from the
        # data -- and it is exactly the state we must not hold a connection through, because
        # doing so is what kept the Verity awake on its charger until the battery died mid-night.
        if resp.get("error_code") == pmd.ERROR_DEVICE_IN_CHARGER:
            _release("charging")
            _log(f"device reports it is IN THE CHARGER -- releasing it for "
                 f"{_NOT_WORN_BACKOFF_S / 60:.0f} min so it can actually charge")
        return None
    return resp


async def _read_battery(client) -> "int | None":
    """Battery percent from the standard BLE Battery Service, or None if unreadable.

    Best-effort by design: a band that will not report battery must still be allowed to stream.
    """
    try:
        raw = await client.read_gatt_char(BATTERY_LEVEL_UUID)
        if raw:
            pct = int(raw[0])
            if 0 <= pct <= 100:
                return pct
    except Exception:
        pass
    return None


async def _report_battery(client, args) -> "int | None":
    """Read, log and forward the band's battery level once per session."""
    pct = await _read_battery(client)
    if pct is None:
        _log("battery: not reported by this device")
        return None
    if pct <= _BATTERY_WARN_PCT:
        _log(f"battery: {pct}% -- LOW. A full night needs roughly a full charge; the band died "
             f"mid-sleep on 2026-08-06 after 25.5 h of continuous streaming.")
    else:
        _log(f"battery: {pct}%")
    try:
        _post(args.url, {"source": args.source, "battery_pct": pct})
    except Exception:
        pass        # telemetry only; never let it stop the stream starting
    return pct


async def _pmd_session(client, args) -> bool:
    """Stream ACC + PPI over Polar's PMD service, degrading per stream.

    Each stream is started independently, so one refusal never costs us the other:
      * PPI ok, ACC refused  -> PPI only (cardiac as today, no on-device actigraphy).
      * ACC ok, PPI refused  -> ACC plus the generic 0x180D HR service for HR/RR if it exists.
      * both refused / no PMD service -> return False so the caller uses the generic HR path.

    Returns True if at least one PMD stream started (the coroutine then runs until disconnect).
    """
    if not await _pmd_service_present(client):
        _log("PMD service not present on this device")
        return False

    responses: asyncio.Queue = asyncio.Queue()

    batch_rr: list[float] = []
    acc_mags: list[float] = []
    last_hr: dict = {"v": None, "t": 0.0}
    ok_ppi: "deque[tuple]" = deque(maxlen=64)   # (monotonic, ms) accepted beat intervals
    fresh = _Freshness()
    stats = {"blocked": 0, "bad_frames": 0, "no_contact": 0}
    frames = {"acc": 0, "ppi": 0}
    # Skin contact over this batch's PPI samples (only those whose flags say the sensor CAN
    # report contact), forwarded as a 0..1 fraction so the server can see "off the arm" directly.
    skin = {"n": 0, "on": 0}
    acc_cap = max(int(args.acc_rate * 300), 1000)  # ~5 min of samples; bounds memory if POSTs fail
    # SEPARATE rolling window for accelerometer-derived respiration. The per-batch `acc_mags`
    # above is cleared every --batch-seconds (~2 s = ~104 samples), which is nowhere near enough
    # to resolve a 0.15-0.40 Hz breathing rhythm -- that needs minutes. Breathing physically
    # moves the body, so a worn accelerometer carries the same rhythm as RSA does in the RR
    # intervals, but as an INDEPENDENT measurement that fails differently: RSA collapses under
    # sympathetic arousal, accelerometry collapses under gross movement. Two disagreeing sensors
    # is a far better signal than one confident one.
    resp_win = int(args.acc_rate * respiration.DEFAULT_WINDOW_S)
    acc_resp_buf: "deque[float]" = deque(maxlen=resp_win)
    # Per-axis buffers for breathing. On an arm, breathing is a slow TILT that shows on one axis
    # and largely cancels in the magnitude; estimating on x, y, z and |a| and keeping the most
    # concentrated peak roughly doubles the fraction of windows with a usable rate.
    acc_axis_buf = [deque(maxlen=resp_win) for _ in range(3)]
    # Per-batch PIM over the breathing window: gross movement corrupts the spectrum, so a window
    # containing a burst yields no rate rather than a wrong one.
    acc_batch_pim: "deque[float]" = deque(maxlen=max(1, int(respiration.DEFAULT_WINDOW_S / max(args.batch_seconds, 0.5))))
    acc_batch_gravity: "deque[tuple]" = deque(maxlen=acc_batch_pim.maxlen)
    batch_gravity = {"g": None}
    # Short, separate buffer for the deliberate MARKER GESTURE. It must not share the respiration
    # window: a 3 s shake inside a multi-minute buffer is diluted below every threshold that
    # would detect it.
    marker_buf: "deque[float]" = deque(maxlen=int(args.acc_rate * 4.0))
    marker_last = {"t": 0.0}

    def _on_control(_handle, data: bytearray) -> None:
        try:
            responses.put_nowait(bytes(data))
        except Exception:
            pass

    def _on_data(_handle, data: bytearray) -> None:
        try:
            mtype = pmd.frame_measurement_type(data)
            if mtype == pmd.MEAS_ACC:
                _ts, _ft, samples = pmd.parse_acc_frame(data)
                frames["acc"] += 1
                _mags = pmd.acc_magnitudes_g(samples)
                acc_mags.extend(_mags)
                acc_resp_buf.extend(_mags)
                _g = _gravity(samples)
                if _g is not None:
                    batch_gravity["g"] = _g
                for _x, _y, _z in samples:
                    acc_axis_buf[0].append(_x / 1000.0)
                    acc_axis_buf[1].append(_y / 1000.0)
                    acc_axis_buf[2].append(_z / 1000.0)
                marker_buf.extend(_mags)
                if len(acc_mags) > acc_cap:
                    del acc_mags[:len(acc_mags) - acc_cap]
            elif mtype == pmd.MEAS_PPI:
                _ts, samples = pmd.parse_ppi_frame(data)
                frames["ppi"] += 1
                _now_m = time.monotonic()
                for s in samples:
                    # A sample the band itself flags as unreliable -- the blocker bit, or a
                    # sensor that can detect skin contact reporting NONE -- is not a heartbeat.
                    # Its 8-bit HR used to be taken as-is and to refresh the stall guard, so a
                    # band lying on its charger kept a session "fresh" and posting a heart rate
                    # built from optical noise (audit 2026-09-25: hr=121/118 posted from samples
                    # with blocker=1, skin_contact=0). Such samples are now counted, not used.
                    if s.get("skin_contact_supported"):
                        skin["n"] += 1
                        skin["on"] += 1 if s.get("skin_contact") else 0
                    no_contact = bool(s.get("blocker")) or (
                        bool(s.get("skin_contact_supported")) and not s.get("skin_contact"))
                    if no_contact:
                        stats["blocked"] += 1
                        if not s.get("blocker"):
                            stats["no_contact"] += 1
                        continue
                    if s["hr"]:
                        last_hr["v"] = s["hr"]
                        last_hr["t"] = _now_m
                        fresh.note()
                    if s["ok"]:
                        batch_rr.append(float(s["ppi_ms"]))
                        ok_ppi.append((_now_m, float(s["ppi_ms"])))
                    else:
                        stats["blocked"] += 1
                # Beat-accurate heart rate: the median of the accepted intervals over the last
                # few seconds beats the band's 8-bit per-sample HR (which is a smoothed, lagging
                # value and is reported even alongside blocked intervals).
                recent_ok = [v for t, v in ok_ppi if _now_m - t <= _PPI_HR_WINDOW_S]
                if len(recent_ok) >= _PPI_HR_MIN_BEATS:
                    recent_ok.sort()
                    med = recent_ok[len(recent_ok) // 2]
                    if med > 0:
                        last_hr["v"] = round(60000.0 / med, 1)
                        last_hr["t"] = _now_m
            else:
                # A frame of a type we did not start is not silence -- it must be visible, or a
                # firmware that answers a start with a new frame type reads as "no sensor data".
                frames[f"type_{mtype}"] = frames.get(f"type_{mtype}", 0) + 1
                if frames[f"type_{mtype}"] == 1:
                    _log(f"PMD: data frame of unexpected measurement type {mtype} (ignored)")
        except Exception as exc:  # malformed frame -> log sparsely, never break the stream
            stats["bad_frames"] += 1
            if stats["bad_frames"] <= 5 or stats["bad_frames"] % 100 == 0:
                _log(f"PMD: dropping malformed frame ({exc})")

    def _on_hr(_handle, data: bytearray) -> None:  # generic 0x180D, only used if PPI is refused
        try:
            hr, rr = _parse_hr_measurement(data)
            if _is_live_hr(hr):      # HR = 0 is "no contact", not a reading -- see _LIVE_HR_BPM
                last_hr["v"] = hr
                last_hr["t"] = time.monotonic()
                fresh.note()
            if rr:
                batch_rr.extend(rr)
        except Exception as exc:
            stats["bad_frames"] += 1
            if stats["bad_frames"] <= 5:
                _log(f"HR: dropping malformed notification ({exc})")

    await client.start_notify(pmd.PMD_CONTROL_UUID, _on_control)
    started: list[int] = []
    data_notify = False
    hr_notify = False
    try:
        await client.start_notify(pmd.PMD_DATA_UUID, _on_data)
        data_notify = True

        # PPI takes no settings (02 03). ACC is configurable; defaults 52 Hz / 16-bit / 8 G.
        # CHANNELS is REQUIRED: real Verity Sense firmware refuses an ACC start that omits it
        # with "invalid number of channels" (error code 11) -- verified live on hardware. The
        # standalone scripts/verity_stream_test.py always sent it and streamed ACC fine, which
        # is what exposed that this forwarder (the production path) did not.
        acc_settings = {
            pmd.SETTING_RANGE: args.acc_range,
            pmd.SETTING_SAMPLE_RATE: args.acc_rate,
            pmd.SETTING_RESOLUTION: args.acc_resolution,
            pmd.SETTING_CHANNELS: 3,
        }
        cli_rate = int(getattr(args, "acc_rate_cli", args.acc_rate))
        ladder = _acc_ladder(cli_rate, _STATS.get("acc_unsupported") or ())
        rung = min(int(_STATS.get("acc_rung", 0) or 0), len(ladder) - 1)
        acc_rate = ladder[rung]
        if acc_rate is not None:
            args.acc_rate = int(acc_rate)
            acc_settings[pmd.SETTING_SAMPLE_RATE] = int(acc_rate)
        if rung > 0:
            _log(f"PMD: accelerometer rung {rung}/{len(ladder) - 1}: "
                 + (f"ACC@{acc_rate}Hz" if acc_rate is not None else "no accelerometer (PPI only)")
                 + " -- after a stalled session; restores after "
                 f"{_ACC_RESTORE_AFTER_S / 3600:.0f}h of clean streaming")
        wanted = [
            (pmd.MEAS_PPI, "start PPI", pmd.build_start_command(pmd.MEAS_PPI, None)),
        ]
        if acc_rate is not None:
            wanted.append(
                (pmd.MEAS_ACC, f"start ACC @{args.acc_rate}Hz/{args.acc_resolution}bit/{args.acc_range}G",
                 pmd.build_start_command(pmd.MEAS_ACC, acc_settings)))
        for meas_type, what, cmd in wanted:
            resp = await _pmd_command(client, responses, cmd, what, args.control_timeout)

            # "already in state" (code 6) means the band still believes this stream is RUNNING
            # from a previous session -- which is what an unclean disconnect leaves behind. The
            # forwarder is killed and relaunched whenever its code changes or the watchdog
            # restarts, so the streams are not always stopped on the way out, and the very next
            # session is then refused ACC and PPI and silently degrades to HR-only. Observed
            # 2026-08-28 22:12: a deploy restarted the forwarder mid-stream and the reconnect
            # lost the accelerometer -- the single best wake signal (6/6 vs 2/6) -- for the rest
            # of the night, with nothing but one log line to say so.
            #
            # This is recoverable and worth recovering: STOP the stale stream, then start it
            # again. Only ever attempted once, and only for this specific code, so a genuinely
            # refused stream still degrades instead of looping.
            if resp is None and _PMD_LAST_ERROR.get("code") == pmd.ERROR_ALREADY_IN_STATE:
                _log(f"PMD: {what} refused as already-running (stale state from an unclean "
                     f"disconnect) -- stopping it and retrying once")
                await _pmd_command(client, responses, pmd.build_stop_command(meas_type),
                                   f"stop {what}", args.control_timeout)
                resp = await _pmd_command(client, responses, cmd, what, args.control_timeout)

            if (resp is None and meas_type == pmd.MEAS_ACC and acc_rate is not None
                    and _PMD_LAST_ERROR.get("code") in _ACC_RATE_ERRORS):
                # The band is saying this RATE is wrong for this hardware -- not that the link
                # is too slow to carry it. 2026-09-20 22:37 the ladder had stepped to 26 Hz
                # after a link drop, the Verity refused it ("invalid sample rate", code 8), and
                # the accelerometer stayed off until morning: no marker gestures, no actigraphy
                # wake detector, no accelerometer breathing estimate. Remember the rate so the
                # ladder never offers it again, and retry at the best rate that remains.
                refused = int(acc_rate)
                ladder = _acc_ladder(cli_rate, _remember_unsupported_rate(_repo_root(), refused))
                rung = 0
                acc_rate = ladder[0]
                if acc_rate is not None and int(acc_rate) != refused:
                    args.acc_rate = int(acc_rate)
                    acc_settings[pmd.SETTING_SAMPLE_RATE] = int(acc_rate)
                    _STATS["acc_rung"] = rung
                    _save_acc_rate(_repo_root(), acc_rate)
                    _log(f"PMD: this band does not support ACC@{refused}Hz -- dropping that rate "
                         f"from the ladder and retrying at {acc_rate}Hz")
                    what = (f"start ACC @{args.acc_rate}Hz/{args.acc_resolution}bit/"
                            f"{args.acc_range}G")
                    cmd = pmd.build_start_command(pmd.MEAS_ACC, acc_settings)
                    resp = await _pmd_command(client, responses, cmd, what, args.control_timeout)

            if resp is None:
                _log(f"PMD: {what} FAILED; continuing without it")
                # The SDK-mode hint is only meaningful for an UNEXPLAINED PPI refusal. Printing it
                # after an "already in state" (code 6) refusal actively misleads: it tells the user
                # to power-cycle the armband when the real cause is a stale stream from our own
                # unclean disconnect, which the retry above already handles. A remedy aimed at the
                # wrong cause is worse than none -- it sends someone to do the one thing that
                # cannot help.
                if (meas_type == pmd.MEAS_PPI
                        and _PMD_LAST_ERROR.get("code") != pmd.ERROR_ALREADY_IN_STATE):
                    # A refused PPI start is one of the two SDK-mode symptoms; say so up front.
                    _log("PMD: " + pmd.SDK_MODE_REMEDY)
                continue
            started.append(meas_type)
            _log(f"PMD: {what} ok")

        if not started:
            return False  # caller falls back entirely to the generic HR service

        ppi_running = pmd.MEAS_PPI in started
        sources = []
        if pmd.MEAS_ACC in started:
            sources.append(f"ACC@{args.acc_rate}Hz")
        if ppi_running:
            sources.append("PPI")
        else:
            # No PPI -> try the generic HR service so we still have a cardiac signal.
            try:
                await client.start_notify(HR_MEASUREMENT_UUID, _on_hr)
                hr_notify = True
                sources.append("HR/RR (generic 0x180D)")
            except Exception as exc:
                _log(f"PMD: generic HR service unavailable too ({exc}); ACC only, no heart rate")
        _log(f"PMD: streaming {' + '.join(sources)}; forwarding to {_redact(args.url)}")
        _post_link(args, "connected", sources)
        if ppi_running:
            _log(f"PMD: PPI warm-up -- Polar documents ~{pmd.PPI_FIRST_SAMPLE_S:.0f}s to the first "
                 f"batch and HR updates only every ~{pmd.PPI_HR_UPDATE_S:.0f}s; silence until then "
                 "is normal")

        t0 = time.monotonic()
        warned: set = set()
        link_epoch = 0
        acc_probe_at = (t0 + _ACC_PROBE_S) if pmd.MEAS_ACC in started else None
        restarted = False
        while client.is_connected:
            await asyncio.sleep(args.batch_seconds)
            _beat(_repo_root())
            # In-session accelerometer probe: an ACC stream that started and then sent nothing
            # is stepped down HERE, on the live link, rather than after a two-minute stall and
            # a reconnect. 52 Hz -> 26 Hz -> off, one rung per probe; the rung persists.
            #
            # ...but only when the accelerometer is SPECIFICALLY what failed: PPI delivered
            # while ACC delivered nothing. With both at zero the LINK is dead (or PPI is still
            # in its ~25 s warm-up), and stepping the rate down for that persisted "off" for a
            # radio drop -- the same mistake _next_acc_rung already refuses to make after a
            # stall (2026-09-20 22:36). Then the rung is left alone and the probe re-armed; the
            # live-link restart and the stall guard below own a dead link.
            if acc_probe_at is not None and time.monotonic() >= acc_probe_at:
                acc_probe_at = None
                if frames["acc"] == 0 and frames["ppi"] == 0:
                    acc_probe_at = time.monotonic() + _ACC_PROBE_S
                elif frames["acc"] == 0:
                    try:
                        await _pmd_command(client, responses, pmd.build_stop_command(pmd.MEAS_ACC),
                                           "stop silent ACC", args.control_timeout)
                    except Exception:
                        pass
                    if pmd.MEAS_ACC in started:
                        started.remove(pmd.MEAS_ACC)
                    if rung < len(ladder) - 1:
                        rung += 1
                        _STATS["acc_rung"] = rung
                        _save_acc_rate(_repo_root(), ladder[rung])
                    nxt = ladder[rung]
                    if nxt is not None:
                        args.acc_rate = int(nxt)
                        acc_settings[pmd.SETTING_SAMPLE_RATE] = int(nxt)
                        _log(f"PMD: accelerometer started but sent nothing in {_ACC_PROBE_S:.0f}s "
                             f"-- retrying at {nxt}Hz on the same link (rung {rung}/{len(ladder) - 1})")
                        resp = await _pmd_command(client, responses,
                                                  pmd.build_start_command(pmd.MEAS_ACC, acc_settings),
                                                  f"start ACC @{nxt}Hz", args.control_timeout)
                        if resp is not None:
                            started.append(pmd.MEAS_ACC)
                            acc_probe_at = time.monotonic() + _ACC_PROBE_S
                            sources = [x for x in sources if not x.startswith("ACC@")] + [f"ACC@{nxt}Hz"]
                        else:
                            _log("PMD: ACC restart refused; continuing without the accelerometer")
                            sources = [x for x in sources if not x.startswith("ACC@")]
                    else:
                        _log("PMD: accelerometer sent nothing at any rate -- continuing with "
                             "PPI only (rung persists; restores after "
                             f"{_ACC_RESTORE_AFTER_S / 3600:.0f}h of clean streaming)")
                        sources = [x for x in sources if not x.startswith("ACC@")]
                    _post_link(args, "connected", sources)
            # Re-assert the link state periodically. The one-shot post at connect time is lost
            # when the API is mid-restart (2026-09-07 21:54: forwarder connected 24 s after a
            # deploy took the API down), and the UI then showed "no link" all night.
            epoch = int((time.monotonic() - t0) // _LINK_REPOST_S)
            if epoch != link_epoch:
                link_epoch = epoch
                _post_link(args, "connected", sources)
            hr = last_hr["v"]
            # Layer 1a: a reading older than hr_max_age is not current physiology -- do not
            # forward it. Otherwise a frozen value is re-POSTed every batch as though live.
            if hr is not None and (time.monotonic() - (last_hr.get("t") or 0.0)) > getattr(args, "hr_max_age", _HR_MAX_AGE_S):
                hr = None
            rr = batch_rr[:]
            batch_rr.clear()
            mags = acc_mags[:]
            acc_mags.clear()
            if mags:
                fresh.note()
            # Layer 1a': one stop/start of every started stream on the LIVE link when they all
            # go quiet -- before the stall guard below spends a reconnect on it.
            if (not restarted and started
                    and fresh.age() > _PMD_RESTART_AFTER_S
                    and (time.monotonic() - t0) > args.pmd_grace_seconds):
                restarted = True
                _log(f"PMD: no data for {fresh.age():.0f}s on {len(started)} stream(s) -- "
                     "restarting them on the live link")
                revived = []
                for mt in list(started):
                    what = "ACC" if mt == pmd.MEAS_ACC else "PPI"
                    try:
                        await _pmd_command(client, responses, pmd.build_stop_command(mt),
                                           f"stop {what}", args.control_timeout)
                        cmd = (pmd.build_start_command(pmd.MEAS_ACC, acc_settings)
                               if mt == pmd.MEAS_ACC else pmd.build_start_command(mt, None))
                        if await _pmd_command(client, responses, cmd, f"restart {what}",
                                              args.control_timeout) is not None:
                            revived.append(what)
                    except Exception as exc:
                        _log(f"PMD: restart of {what} failed ({exc})")
                if revived:
                    _log(f"PMD: restarted {' + '.join(revived)}; waiting for frames")
                    fresh.note()          # give the restarted streams a full stall window
            # Layer 1b: end a connected-but-silent session so the reconnect loop can rescan.
            # Suppressed during the documented PPI warm-up, which is legitimately quiet.
            if (fresh.age() > getattr(args, "stall_seconds", _STALL_TIMEOUT_S)
                    and (time.monotonic() - t0) > args.pmd_grace_seconds):
                _log(f"PMD: no sensor data for {fresh.age():.0f}s while connected -- "
                     f"dropping the link to force a reconnect")
                _STATS["pmd_stall"] = {"rung": rung, "acc": acc_rate,
                                       "acc_frames": frames["acc"], "ppi_frames": frames["ppi"],
                                       "streamed_s": time.monotonic() - t0}
                return False

            payload: dict = {"source": args.source}
            if hr is not None:
                payload["hr"] = float(hr)
            if rr:
                payload["rr"] = rr
            if len(mags) >= pmd.MIN_EPOCH_SAMPLES:
                counts = pmd.actigraphy_counts(mags)
                counts["fs"] = args.acc_rate
                # Accelerometer-derived respiration over the ROLLING window (not this 2 s
                # batch). None whenever it is not confidently measurable -- the same quality
                # gates the RR path uses, so a movement burst or a flat spectrum yields nothing
                # rather than a fabricated rate.
                # DELIBERATE MARKER GESTURE -- the user shaking their arm to declare "I am awake
                # right now". Every other anchor we have is INFERRED; this one is declared, which
                # is what the validation layer has never had. Debounced so one shake produces one
                # marker rather than one per batch.
                if len(marker_buf) >= int(pmd.MARKER_MIN_BURST_S * args.acc_rate):
                    try:
                        mk = pmd.any_marker(list(marker_buf), float(args.acc_rate))
                        if mk.get("marker") and (time.monotonic() - marker_last["t"]) > 20.0:
                            marker_last["t"] = time.monotonic()
                            counts["marker"] = True
                            counts["marker_kind"] = mk.get("kind")
                            counts["marker_hz"] = mk.get("freq_hz")
                            marker_buf.clear()
                            kind = mk.get("kind")
                            if kind == "snap":
                                _log(f"MARKER snap detected ({mk.get('n_impulses')} taps, "
                                     f"{mk.get('gap_s')} s apart, {mk.get('amp_g')} g) -- "
                                     f"logging an awake anchor")
                            elif kind == "burst":
                                _log(f"MARKER burst detected ({mk.get('amp_g')} g, "
                                     f"{mk.get('band_fraction')} of its energy in-band, "
                                     f"{mk.get('burst_ratio')}x the quiet floor) -- "
                                     f"logging an awake anchor")
                            else:
                                _log(f"MARKER shake detected ({mk.get('freq_hz')} Hz) -- "
                                     f"logging an awake anchor")
                    except Exception:
                        pass

                # GAIT, over the rolling window. Every other motion feature we send is an
                # AMPLITUDE measure, and amplitude cannot separate a big postural turn in bed
                # from walking across the room -- measured, a turn registers LARGER than a walk.
                # Cadence separates them, and because nothing in the wake detector reads
                # periodicity, it is usable as INDEPENDENT evidence of being awake and up, which
                # is exactly what the validation layer has been missing.
                if len(acc_resp_buf) >= int(pmd.GAIT_MIN_WINDOW_S * args.acc_rate):
                    try:
                        gait = pmd.locomotion_features(list(acc_resp_buf), float(args.acc_rate))
                        if gait.get("gait"):
                            counts["gait"] = True
                            counts["cadence_hz"] = gait.get("cadence_hz")
                            counts["gait_conc"] = gait.get("concentration")
                    except Exception:
                        pass
                try:
                    acc_batch_pim.append(float(counts.get("pim") or 0.0))
                    if batch_gravity["g"] is not None:
                        acc_batch_gravity.append(batch_gravity["g"])
                        counts["gx"], counts["gy"], counts["gz"] = batch_gravity["g"]
                except Exception:
                    pass
                if len(acc_resp_buf) >= resp_win // 2:
                    try:
                        est, axis = _best_respiration(acc_resp_buf, acc_axis_buf, acc_batch_pim,
                                                      float(args.acc_rate), acc_batch_gravity)
                        if est is not None:
                            counts["resp_brpm"] = round(est.breaths_per_min, 2)
                            counts["resp_conc"] = round(est.concentration, 3)
                            counts["resp_axis"] = axis
                    except Exception:
                        pass    # telemetry extra must never break the forwarder
                payload["acc"] = counts
            # Skin contact rides along with a batch that carries data (never on its own: a
            # contact-only body is status, and the API rejects it as "no usable hr/rr").
            if skin["n"] and len(payload) > 1:
                payload["skin_contact"] = round(skin["on"] / skin["n"], 3)
            skin["n"] = skin["on"] = 0
            if len(payload) > 1:  # more than the source tag -> something worth sending
                try:
                    resp = _post(args.url, payload)
                    _reset_repeat_log()
                    # Let go of a band that is not on a body -- see _note_worn_state. Holding the
                    # link keeps the Verity streaming, so one left on its charger never charges.
                    if _note_worn_state(resp):
                        return True
                except Exception as exc:  # network blip -> drop this batch, keep streaming
                    _log_repeating(f"post:{type(exc).__name__}",
                                   f"POST failed ({exc}); dropping batch")

            # Quiet PPI is NOT a failure during the documented warm-up: never reconnect on it,
            # and warn at most once per state so the log doesn't fill up while we wait.
            if ppi_running:
                elapsed = time.monotonic() - t0
                state = pmd.warmup_state(elapsed, frames["ppi"], args.pmd_grace_seconds)
                if state not in warned:
                    warned.add(state)
                    if state == "stalled":
                        _log(f"PMD: no PPI yet after {elapsed:.0f}s; still waiting (warm-up is "
                             f"~{pmd.PPI_FIRST_SAMPLE_S:.0f}s)")
                    elif state == "sdk_mode_suspect":
                        _log("PMD: " + pmd.SDK_MODE_HINT.format(seconds=elapsed))
                    elif state == "streaming" and "stalled" in warned:
                        _log(f"PMD: PPI data arrived after {elapsed:.0f}s")
        _STATS["pmd_streamed_s"] = time.monotonic() - t0
        return True
    finally:
        if hr_notify:
            try:
                await client.stop_notify(HR_MEASUREMENT_UUID)
            except Exception:
                pass
        for meas_type in reversed(started):
            try:
                await client.write_gatt_char(pmd.PMD_CONTROL_UUID,
                                             pmd.build_stop_command(meas_type), response=True)
            except Exception:
                pass
        if data_notify:
            try:
                await client.stop_notify(pmd.PMD_DATA_UUID)
            except Exception:
                pass
        try:
            await client.stop_notify(pmd.PMD_CONTROL_UUID)
        except Exception:
            pass
        _log("PMD: frames this session " + " ".join(f"{k}={v}" for k, v in frames.items()))
        if stats["blocked"] or stats["bad_frames"]:
            _log(f"PMD: {stats['blocked']} blocked/implausible PPI "
                 f"({stats['no_contact']} without skin contact), "
                 f"{stats['bad_frames']} malformed frames this session")


async def _run_once(args, env) -> "str | None":
    """One scan/connect/stream cycle. Returns ``_OUTCOME_BACKOFF`` when it only waited out a
    release backoff, ``_OUTCOME_RELEASED`` when the session ended by letting go of the band
    (charging / not worn), else None -- so the reconnect loop can tell "the band was let go on
    purpose" from "the session was barren". Only the latter is a transport problem."""
    # Honour a release backoff BEFORE scanning. Reconnecting immediately would put the band
    # straight back into streaming and undo the whole point of letting go.
    remaining = _RELEASE["until"] - time.monotonic()
    if remaining > 0:
        await asyncio.sleep(min(remaining, 60.0))
        return _OUTCOME_BACKOFF
    await _connect_and_stream(args, env)
    return _OUTCOME_RELEASED if _releasing() else None


async def _connect_and_stream(args, env) -> None:
    from bleak import BleakClient, BleakScanner  # lazy: only needed at runtime

    _STATS["via_last_resort"] = False
    _STATS["session_opened"] = False
    _STATS["matched_kind"] = None
    address = await _discover(BleakScanner, args.address)
    if not address:
        _log_repeating("absent:scan", "no Polar/HR sensor found this scan; will retry")
        await asyncio.sleep(args.retry_seconds)
        return
    # A watch heart-rate broadcaster (HeartBLE, HeartCast, ...) is tagged as such rather than as
    # the Polar band: it sends heart rate only, and the data-quality score must not dock it for
    # beat intervals and breathing it can never send (data_quality.SOURCE_VITALS). Only the
    # default tag is replaced; an explicit --source wins.
    args.source = _source_for(_STATS.get("matched_kind"), args.source)

    _log(f"connecting to {address} ...")
    # Distinguish "the band is not here" from "the band is here but the connect is being
    # refused/blocked". They deserve opposite backoffs: leave an absent (charging) band alone,
    # but retry a present one promptly -- whatever is holding it can let go at any moment.
    _STATS["last_seen_at"] = time.monotonic()
    # Do NOT trust Windows' cached GATT services. The Verity exposes different services per
    # mode, and WinRT caches the service list per device -- so after a power-cycle into a
    # different mode the cache can still describe the OLD one. Observed 2026-08-06: a band that
    # had been streaming full PMD (ACC + PPI) minutes earlier came back as "PMD service not
    # present on this device", silently costing the accelerometer -- which is what the
    # actigraphy wake signal runs on (6/6 against labelled awakenings, vs 2/6 for HR-only).
    # Forcing rediscovery costs one connection round-trip and makes the mode we actually get
    # match the mode the band is actually in.
    # EXPLICIT connect timeout. Bleak's default varies by backend and the WinRT path was taking
    # ~31s to give up, which then triggered the escalating session backoff -- so one blocked
    # connect cost five minutes of not even trying again. Fail fast, retry soon.
    # Backend-specific knobs only where they apply. `winrt=` is the Windows GATT-cache override
    # (see above); on Linux/BlueZ -- the Pi bridge in deploy/pi-bridge -- there is no service
    # cache to defeat, and keeping the kwarg out of the call makes that path independent of how
    # any given bleak release treats unknown backend options.
    client_kwargs = {"timeout": float(getattr(args, "connect_timeout", 20.0))}
    if sys.platform == "win32":
        client_kwargs["winrt"] = {"use_cached_services": False}
    async with BleakClient(address, **client_kwargs) as client:
        _log("connected")
        _STATS["session_opened"] = True
        if _STATS.get("via_last_resort"):
            # A free Verity Sense advertises continuously. One that accepts a direct connection
            # while NOT advertising already has another central on it (a phone with Polar Flow,
            # or an OS-level bond), and Polar's PMD channel serves ONE client: "start ok" with no
            # data frames is what the second client sees. Observed every session 2026-09-07/08.
            _log("link: the band was not advertising but accepted a direct connection -- another "
                 "central already holds a link to it (phone / Polar Flow / OS bond). Expect the "
                 "PMD data channel to be silent here until that link is gone; heart rate still "
                 "streams over the shared service.")
        try:
            # The negotiated MTU decides whether high-rate PMD notifications (ACC at 52 Hz is
            # ~200-byte frames) can be delivered at all. Logged once per link so a silent data
            # channel can be told apart from a refused one.
            _log(f"link: mtu={getattr(client, 'mtu_size', None)}")
        except Exception:
            pass
        # Only remembered once a connection actually OPENED, so we never cache a bad guess.
        # This is what makes the scan-miss fallback above work at all.
        _remember_address(address)
        await _report_battery(client, args)
        args.secondary_to = None
        if args.mode == "auto":
            holder = _pmd_held_elsewhere(_fetch_streams(args), args.source)
            if holder:
                args.secondary_to = holder
                args.hr_session_max_s = None
                _log(f"receiver '{holder}' is already serving the accelerometer/PPI -- taking "
                     "the generic heart-rate service as the second receiver")
                await _hr_session(client, args)
                _log("disconnected")
                _post_link(args, _RELEASE.pop("off_arm", None) or "lost")
                return
        if args.mode in ("pmd", "auto"):
            ok = False
            try:
                ok = await _pmd_session(client, args)
            except Exception as exc:
                _log(f"PMD session error ({type(exc).__name__}: {exc or '<no message>'})")
            if ok:
                _log("disconnected")
                _post_link(args, _RELEASE.pop("off_arm", None) or "lost")
                return
            if _RELEASE.get("off_arm"):
                # The band said it is on its charger / not worn. Falling back to the generic
                # heart-rate service here is what kept a session alive for an hour after the
                # sleeper got up (2026-09-19 05:07); tell the API and let go instead.
                why = _RELEASE.pop("off_arm")
                _log(f"band is {why.replace('_', ' ')} -- ending the session rather than "
                     "falling back to heart rate")
                _post_link(args, why)
                return
            if args.mode == "pmd":
                _log(f"PMD unavailable on this device; retrying in {args.retry_seconds}s")
                await asyncio.sleep(args.retry_seconds)
                return
            # A PMD channel that STALLED (started, streamed, went silent) is retried later: the
            # fallback below is bounded so the next session can lead with PMD at the next
            # accelerometer rung. Left unbounded, 2026-09-18 23:43 fell back to HR-only after
            # a 23-minute PMD session and stayed there for the remaining five hours.
            limit = _grant_pmd_retry(_STATS.get("pmd_stall"))
            args.hr_session_max_s = limit
            _log("falling back to the generic HR service"
                 + (f" for up to {limit / 60:.0f} min, then retrying PMD" if limit else ""))
        await _hr_session(client, args)
    _log("disconnected")
    _post_link(args, _RELEASE.pop("off_arm", None) or "lost")


async def _main_async(args, env) -> None:
    # ESCALATING BACKOFF on repeated failed sessions. The not-worn release only fires on POSTed
    # batches, so it cannot help when the band yields NO data at all -- which is exactly what a
    # Verity sitting on its charger does: it accepts the connection, refuses the PMD ACC stream,
    # and does not even expose the 0x180D HR characteristic. Retrying that every 10 s is a
    # connect storm against a device we are specifically trying to leave alone to charge, and it
    # keeps waking the radio. Observed 2026-08-06 while the band was charging after the battery
    # death this same loop caused.
    fails = 0
    barren = 0                 # consecutive sessions that produced NO data (see _STATS)
    preferred_mode = args.mode
    pinned_address = args.address
    args.acc_rate_cli = int(args.acc_rate)
    _STATS["acc_unsupported"] = _load_unsupported_rates(_repo_root())
    ladder = _acc_ladder(args.acc_rate_cli, _STATS["acc_unsupported"])
    _STATS["acc_rung"] = _rung_for_rate(ladder, _load_acc_rate(_repo_root()))
    if _STATS["acc_unsupported"]:
        _log("PMD: this band refuses ACC at "
             + ", ".join(f"{r}Hz" for r in sorted(_STATS["acc_unsupported"]))
             + " -- those rates are not in the ladder")
    if _STATS["acc_rung"]:
        _log(f"PMD: resuming at accelerometer rung {_STATS['acc_rung']}/{len(ladder) - 1}")
    # Sessions that OPENED a connection and produced nothing. Only these say anything about the
    # transport; "device not found" says the band is away, not that PMD is wedged, and letting
    # it drive the alternation is how 2026-09-18 ran HR-only all night (see _FORCED_HR_RETRY_PMD_S).
    opened_barren = 0
    _STATS["pmd_retries"] = 0
    # A release backoff started by a previous process (killed by a bthserv restart, a deploy,
    # a crash) is still owed to the band -- see _RELEASE_UNTIL_FILE.
    resumed = _load_release(_repo_root())
    if resumed > 0.0:
        _log(f"resuming the release backoff from before the restart -- leaving the band alone "
             f"for another {resumed / 60:.0f} min")
    while True:
        granted = False
        try:
            _beat(_repo_root())
            _STATS["session_opened"] = False
            # While the band is released (charging / not worn) there is nothing to recover: no
            # transport choice, no retry budget and no adapter reset applies to a wait.
            backing_off = _releasing()
            # Escalate through qualitatively different recoveries, not just a longer wait.
            args.mode = _effective_mode(preferred_mode, opened_barren)
            args.hr_session_max_s = None
            if args.mode == "hr" and preferred_mode != "hr" and not backing_off:
                # Granted here so the log can say what this session will do, but refunded
                # below unless a connection actually opens -- see _refund_pmd_retry.
                args.hr_session_max_s = _grant_pmd_retry(None)
                granted = args.hr_session_max_s is not None
                _log(f"leading with the generic HR service this session ({opened_barren} "
                     f"connected-but-silent session(s) in a row)"
                     + (f"; will retry PMD after {_FORCED_HR_RETRY_PMD_S / 60:.0f} min of streaming"
                        if args.hr_session_max_s else "; staying HR-only for this session"))
            if barren >= _REDISCOVER_AFTER:
                # Stop trusting a pinned/cached address. A stale address (band re-paired, or the
                # OS handing back a cached entry for a device now in a different mode) makes
                # every attempt fail identically no matter how long we wait between them.
                if args.address:
                    _log(f"{barren} barren sessions -- ignoring the pinned address and rescanning")
                args.address = None
            else:
                args.address = pinned_address
            # 0.0 means NO data has ever arrived in this run -- not "data arrived at time
            # zero". Without the first clause a freshly started forwarder counts as "streaming
            # a moment ago" for as long as the process clock is under _RECENT_DATA_S, and
            # escalates to a Bluetooth adapter reset after two failed connects to a band that
            # is simply not there.
            _last_data = float(_STATS.get("last_data_at") or 0.0)
            recent_data = _last_data > 0.0 and (time.monotonic() - _last_data) < _RECENT_DATA_S
            # NEVER while the band is released. A band on its charger refuses every session
            # with "device in charger"; counted as barren, that asked for an adapter reset every
            # minute from streak 5, and the watchdog's bthserv restart killed this process and
            # the in-memory backoff with it (audit 2026-09-25).
            if (not backing_off
                    and barren >= (_ADAPTER_RESET_AFTER_RECENT if recent_data
                                   else _ADAPTER_RESET_AFTER)):
                _request_adapter_reset(_repo_root(), barren)

            before = int(_STATS.get("data_posts", 0) or 0)
            outcome = await _run_once(args, env)
            if granted and not _STATS.get("session_opened"):
                _refund_pmd_retry()
                granted = False
            stall = _STATS.pop("pmd_stall", None)
            streamed = float(_STATS.pop("pmd_streamed_s", 0.0) or 0.0)
            # A rate refused mid-session is out of the ladder from here on, so rebuild it
            # before deciding where the next session starts.
            ladder = _acc_ladder(args.acc_rate_cli, _STATS.get("acc_unsupported") or ())
            cur = min(int(_STATS["acc_rung"]), len(ladder) - 1)
            nxt = _next_acc_rung(cur, len(ladder), stall, streamed)
            if nxt != _STATS["acc_rung"]:
                what = ladder[nxt]
                _log(f"PMD: accelerometer rung {_STATS['acc_rung']} -> {nxt} "
                     + (f"(ACC@{what}Hz)" if what is not None else "(no accelerometer, PPI only)")
                     + (" after a stall with the accelerometer alone silent" if stall else
                        f" after {streamed / 3600:.1f}h of clean streaming"))
                _STATS["acc_rung"] = nxt
                _save_acc_rate(_repo_root(), ladder[nxt])
            if streamed > 0.0:
                _STATS["pmd_retries"] = 0  # PMD produced frames: the retry budget is fresh
            if int(_STATS.get("data_posts", 0) or 0) > before:
                if barren:
                    _log(f"recovered after {barren} barren session(s)")
                barren = 0
                opened_barren = 0
            elif outcome in (_OUTCOME_BACKOFF, _OUTCOME_RELEASED):
                # The band was let go on purpose (or we are still waiting it out): not a
                # barren session, and not evidence against the transport or the adapter.
                pass
            else:
                barren += 1
                if _STATS.get("session_opened"):
                    opened_barren += 1
                _log(f"session produced no data (barren streak: {barren}, "
                     f"next transport: {_effective_mode(preferred_mode, opened_barren)})")
            fails = 0
        except Exception as exc:
            if granted and not _STATS.get("session_opened"):
                _refund_pmd_retry()
            fails += 1
            if not _releasing():     # a session that errored while letting go is not barren
                barren += 1
                if _STATS.get("session_opened"):
                    opened_barren += 1
            delay = min(args.retry_seconds * (2 ** min(fails - 1, 5)), _MAX_SESSION_BACKOFF_S)
            # If we saw the band this cycle, it is present and something transient is in the way.
            # Same if it was streaming to us minutes ago: a mid-night drop is retried promptly.
            _seen = float(_STATS.get("last_seen_at") or 0.0)
            _last_data = float(_STATS.get("last_data_at") or 0.0)
            if ((_seen > 0.0 and (time.monotonic() - _seen) < 120.0)
                    or (_last_data > 0.0 and (time.monotonic() - _last_data) < _RECENT_DATA_S)):
                delay = min(delay, _PRESENT_BACKOFF_S)
            # ALWAYS include the exception TYPE. asyncio.TimeoutError (and several bleak
            # errors) have an empty str(), so the old "session error ()" was literally
            # information-free -- it hid a connect timeout for 26 hours while looking like a
            # logged failure. A diagnostic that cannot distinguish a timeout from a refusal is
            # worse than none, because it looks like it is telling you something.
            _log(f"session error ({type(exc).__name__}: {exc or '<no message>'}); "
                 f"reconnecting in {delay:.0f}s (consecutive failures: {fails})")
            await asyncio.sleep(delay)


def main(argv=None) -> int:
    root = _repo_root()
    env = _load_env(root)
    token = os.environ.get("BCG_INGEST_TOKEN") or env.get("BCG_INGEST_TOKEN", "")

    p = argparse.ArgumentParser(description="Forward a Polar Verity Sense (BLE HR) to /hr/ingest")
    p.add_argument("--address", default=os.environ.get("SLEEPCTL_VERITY_ADDRESS"),
                   help="BLE MAC/address of the sensor (skip auto-discovery)")
    p.add_argument("--url", default=None, help="ingest URL (default localhost API + token)")
    p.add_argument("--token", default=token, help="BCG_INGEST_TOKEN (defaults from env/deploy\\.env)")
    p.add_argument("--scan", action="store_true",
                   help="list nearby Polar/heart-rate sensors and exit (no connection, no stream)")
    p.add_argument("--scan-seconds", type=float, default=10.0, help="--scan duration")
    p.add_argument("--source", default=_DEFAULT_SOURCE, help="source tag stored with the samples")
    p.add_argument("--batch-seconds", type=float, default=2.0, help="POST cadence")
    p.add_argument("--retry-seconds", type=float, default=10.0, help="reconnect backoff")
    p.add_argument("--connect-timeout", type=float, default=20.0,
                   help="seconds to wait for the BLE connect before giving up and retrying")
    p.add_argument("--hr-max-age", type=float, default=_HR_MAX_AGE_S,
                   help="do not forward a heart rate older than this many seconds (a frozen "
                        "reading must never be laundered into the pipeline as live physiology)")
    p.add_argument("--stall-seconds", type=float, default=_STALL_TIMEOUT_S,
                   help="end the session if no sensor data arrives for this long while the BLE "
                        "link is still up, forcing a full rescan/reconnect")
    p.add_argument("--mode", choices=("hr", "pmd", "auto"), default="auto",
                   help="hr: generic 0x180D only; pmd: Polar PMD (ACC+PPI) only; "
                        "auto: try PMD, fall back to the HR service (default)")
    p.add_argument("--acc-rate", type=int, default=52, help="PMD accelerometer sample rate (Hz)")
    p.add_argument("--acc-range", type=int, default=8, help="PMD accelerometer range (G)")
    p.add_argument("--acc-resolution", type=int, default=16, help="PMD accelerometer resolution (bits)")
    p.add_argument("--control-timeout", type=float, default=5.0,
                   help="seconds to wait for a PMD control-point response")
    p.add_argument("--pmd-grace-seconds", type=float, default=pmd.PMD_STARTUP_GRACE_S,
                   help="quiet period allowed after starting PPI before warning "
                        "(Polar: ~25s to the first PPI batch)")
    args = p.parse_args(argv)

    if args.scan:
        return _scan_main(args)

    if not args.url:
        base = os.environ.get("SLEEPCTL_HR_URL", "http://localhost:8000/hr/ingest")
        args.url = base + (f"?token={args.token}" if args.token else "")

    try:
        import bleak  # noqa: F401
    except Exception:
        _log("ERROR: 'bleak' is not installed. Run:  pip install bleak")
        return 2

    _log(f"Polar Verity forwarder starting (source={args.source}, mode={args.mode})")
    try:
        asyncio.run(_main_async(args, env))
    except KeyboardInterrupt:
        _log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
