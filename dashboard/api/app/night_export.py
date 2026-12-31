"""Full-detail night-data publisher for the always-on Windows control machine.

Mirrors ``health_snapshot.py`` / ``publish-health.ps1`` exactly, except this one is NOT
scrubbed: the user explicitly decided their physiology data being public is fine, and that
minimizing how often they have to touch the laptop matters more than keeping it private. So
this publishes full per-night detail -- raw sensor samples, reconstructed sleep architecture,
Perfect Sleep Index, sleep-onset signals (including whether the accelerometer/stillness signal
contributed), staging transitions, wake detection, and thermal interventions -- to a public
``night-data`` branch of the same repo, in the clear, no encryption. An off-box Claude session
reads it with a plain ``git fetch origin night-data`` -- no key, no script run by hand, no
laptop interaction beyond what the watchdog already does automatically.

``scripts/publish-night-data.ps1`` calls this on the same cadence as publish-health.ps1.

Everything here is defensive in the same spirit as health_snapshot.py: a bad db path, an
import hiccup, an empty night -- none of it should crash the publish. On a hard failure
``write_export`` still writes a minimal error file before signalling failure via
``SystemExit(1)`` (the PS layer decides success by exit code).
"""

from __future__ import annotations

import json
import re
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Optional

SCHEMA = "sleepctl.night_data/v1"


def _iso(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat()


def _naive_local(ts) -> datetime:
    """Parse an ISO stamp to a NAIVE LOCAL datetime (aware stamps are converted to local)."""
    t = datetime.fromisoformat(str(ts))
    return t.astimezone().replace(tzinfo=None) if t.tzinfo is not None else t


def _build_repo(db_path: str):
    """Open a sleepctl ``Repository`` (with the dashboard-only tables applied) over ``db_path``.

    wake_log and friends are dashboard tables, not base sleepctl schema -- mirrors
    health_snapshot.py's ``_build_repo`` exactly so this reads the same tables the API does.
    """
    from sleepctl.storage.repository import Repository
    from app import db as app_db

    repo = Repository(db_path, check_same_thread=False)
    repo.conn.row_factory = sqlite3.Row
    try:
        repo.conn.executescript(app_db._DASHBOARD_DDL)
        app_db._apply_migrations(repo.conn)
        repo.conn.commit()
    except Exception:
        pass
    return repo


def _recent_night_dates(conn, limit: int) -> list:
    rows = conn.execute(
        "SELECT DISTINCT night_date FROM raw_samples WHERE night_date IS NOT NULL "
        "ORDER BY night_date DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [r["night_date"] for r in rows]




def _actigraphy_epochs(conn, lo_iso: str, hi_iso: str, epoch_s: float = 30.0,
                       max_epochs: int = 2000) -> list:
    """30-second aggregates of the dense accelerometer batches between two UTC instants:
    max and mean PIM, zero-crossing sum, batch count, median breathing rate (confident batches
    only), any gait, any marker. Epoch times are UTC epoch seconds."""
    try:
        rows = conn.execute(
            "SELECT ts, pim, zcm, resp_brpm, resp_conc, gait, marker, fs, gx, gy, gz FROM actigraphy "
            "WHERE ts >= ? AND ts <= ? ORDER BY ts ASC", (lo_iso, hi_iso)).fetchall()
    except Exception:
        return []
    buckets: dict = {}
    for r in rows:
        try:
            t = datetime.fromisoformat(str(r["ts"])).timestamp()
        except Exception:
            continue
        k = int(t // epoch_s) * int(epoch_s)
        b = buckets.setdefault(k, {"t": k, "n": 0, "pim_max": 0.0, "pim_sum": 0.0, "zcm": 0,
                                   "resp": [], "gait": 0, "marker": 0, "fs": None,
                                   "g": [0.0, 0.0, 0.0], "ng": 0})
        b["n"] += 1
        try:
            if r["gx"] is not None:
                b["g"][0] += float(r["gx"]); b["g"][1] += float(r["gy"] or 0.0)
                b["g"][2] += float(r["gz"] or 0.0); b["ng"] += 1
        except Exception:
            pass
        if r["pim"] is not None:
            b["pim_max"] = max(b["pim_max"], float(r["pim"]))
            b["pim_sum"] += float(r["pim"])
        if r["zcm"] is not None:
            b["zcm"] += int(r["zcm"])
        if r["resp_brpm"] is not None and (r["resp_conc"] or 0) >= 0.35:
            b["resp"].append(float(r["resp_brpm"]))
        if r["gait"]:
            b["gait"] = 1
        if r["marker"]:
            b["marker"] = 1
        if r["fs"] is not None:
            b["fs"] = r["fs"]
    out = []
    prev_g = None
    for k in sorted(buckets)[-max_epochs:]:
        b = buckets[k]
        resp = sorted(b["resp"])
        g = ([round(v / b["ng"], 3) for v in b["g"]] if b["ng"] else None)
        # A rotation of the gravity vector over TURN_DEG between epochs is a posture change --
        # on an upper-arm band, the trunk turning or the arm moving off the body.
        turn = 0
        if g is not None and prev_g is not None and _angle_deg(g, prev_g) >= TURN_DEG:
            turn = 1
        if g is not None:
            prev_g = g
        out.append({"t": b["t"], "n": b["n"], "pim_max": round(b["pim_max"], 3),
                    "pim_mean": round(b["pim_sum"] / b["n"], 3) if b["n"] else None,
                    "zcm": b["zcm"], "resp_brpm": (resp[len(resp) // 2] if resp else None),
                    "gait": b["gait"], "marker": b["marker"], "fs": b["fs"],
                    "g": g, "turn": turn})
    return out


TURN_DEG = 30.0


def _angle_deg(a, b) -> float:
    import math
    na = math.sqrt(sum(v * v for v in a)); nb = math.sqrt(sum(v * v for v in b))
    if na <= 1e-9 or nb <= 1e-9:
        return 0.0
    c = sum(x * y for x, y in zip(a, b)) / (na * nb)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def _posture_summary(epochs: list) -> dict:
    """Turns per hour and where the breathing rate was measurable, by how the arm lay."""
    if not epochs:
        return {"turns": 0, "epochs": 0}
    turns = sum(1 for e in epochs if e.get("turn"))
    hours = max(1e-6, len(epochs) * 30.0 / 3600.0)
    by_orient: dict = {}
    for e in epochs:
        g = e.get("g")
        if not g:
            continue
        ax = max(range(3), key=lambda i: abs(g[i]))
        key = ("+" if g[ax] >= 0 else "-") + "xyz"[ax]
        d = by_orient.setdefault(key, {"epochs": 0, "with_resp": 0})
        d["epochs"] += 1
        if e.get("resp_brpm") is not None:
            d["with_resp"] += 1
    for d in by_orient.values():
        d["resp_fraction"] = round(d["with_resp"] / d["epochs"], 2) if d["epochs"] else None
    return {"turns": turns, "turns_per_hour": round(turns / hours, 2), "epochs": len(epochs),
            "by_orientation": by_orient}

def _normalize_reason(reason: str) -> str:
    """Collapse a decision reason to its pattern: numbers out, the data-quality suffix out."""
    r = re.sub(r"\[data_quality=[^\]]*\]", "", reason or "")
    r = re.sub(r"\d+(\.\d+)?", "#", r)
    return re.sub(r"\s+", " ", r).strip()[:120]


def build_night_export(repo, night_date: str) -> dict:
    """Build the full-detail export for one night. Never raises -- degrades to partial data."""
    from sleepctl.loop.night_rollup import reconstruct_night_summary
    from sleepctl.benchmarks import perfect_sleep_index, NightMode

    conn = repo.conn
    # Imported here rather than at module scope: this module is also run standalone by the
    # publisher, where `app` may not be importable until sys.path is set up above.
    try:
        from app import bridge as bridge_mod
    except Exception:
        bridge_mod = None
    out = {"schema": SCHEMA, "night_date": night_date, "generated_utc": _iso(None)}
    # THE TWO CLOCKS IN THIS FILE, AND WHY THE OFFSET HAS TO SHIP WITH THEM.
    # `raw_samples.ts` is a NAIVE LOCAL string and `hrv_windows[].t` is absolute epoch seconds
    # (see the convention at the top of storage/schema.py). On the box those reconcile for free,
    # because Python resolves a naive timestamp against the system clock and the box IS in the
    # recording timezone. Anywhere else -- a UTC container reading this file, which is the entire
    # point of publishing it -- the naive read is silently off by the whole UTC offset and every
    # epoch gets someone else's heart rate. Read that way, 2026-08-27 reported a mean SLEEPING
    # heart rate of 104 bpm against 69 bpm awake, which is the only thing that gave it away.
    try:
        out["local_utc_offset_s"] = int(
            datetime.now().astimezone().utcoffset().total_seconds())
    except Exception:
        pass

    # ---- 1. raw samples (the full sensor time series) ------------------------------------
    try:
        rows = conn.execute(
            "SELECT ts, stage, stage_confidence, heart_rate, hrv, respiratory_rate, movement, "
            "presence, bed_temp_f, commanded_level, controller_state, wake_event "
            "FROM raw_samples WHERE night_date = ? ORDER BY id ASC",
            (night_date,),
        ).fetchall()
        out["raw_samples"] = [dict(r) for r in rows]
        n = len(rows)
        out["sensor_capture"] = {
            "n_samples": n,
            "heart_rate_present": sum(1 for r in rows if r["heart_rate"] is not None),
            "movement_present": sum(1 for r in rows if r["movement"] is not None),
            "usable_stage_present": sum(1 for r in rows if r["stage"] not in (None, "unknown")),
            "first_ts": rows[0]["ts"] if rows else None,
            "last_ts": rows[-1]["ts"] if rows else None,
        }
    except Exception as exc:
        out["raw_samples_error"] = repr(exc)
        rows = []

    first_ts = rows[0]["ts"] if rows else None
    last_ts = rows[-1]["ts"] if rows else None

    # ---- 1b. which sensors covered the night (Watch / phone fallback / nothing) -----------
    # 2026-12-15: the Watch streamed only 01:37-06:28 of a 23:00-07:21 night and nothing said
    # so. Minutes with a worn Watch, with the nightstand phone, with neither, and the gaps.
    try:
        from app import night_coverage
        out["signal_coverage"] = night_coverage.for_night(conn, night_date)
    except Exception as exc:
        out["signal_coverage_error"] = repr(exc)

    # ---- 2. reconstructed architecture + Perfect Sleep Index ------------------------------
    try:
        night = reconstruct_night_summary(repo, night_date)
        out["architecture"] = {
            "total_sleep_min": night.total_sleep_min, "deep_min": night.deep_min,
            "rem_min": night.rem_min, "light_min": night.light_min,
            "sleep_onset_latency_min": night.sleep_onset_latency_min,
            "waso_min": night.waso_min, "wake_events": night.wake_events,
            "sleep_efficiency": night.sleep_efficiency, "avg_hr": night.avg_hr,
            "avg_hrv": night.avg_hrv, "avg_respiratory_rate": night.avg_respiratory_rate,
        }
        if night.total_sleep_min:
            psi = perfect_sleep_index(night, NightMode.NORMAL)
            out["perfect_sleep_index"] = psi
    except Exception as exc:
        out["architecture_error"] = repr(exc)

    # ---- 2b. sleep-onset detection (which signals fired, incl. accelerometer/stillness) ---
    try:
        onset_rows = conn.execute(
            "SELECT ts, message, data FROM events WHERE category='sleep' "
            "AND code='onset_confirmed' AND ts >= ? AND ts <= ? ORDER BY ts ASC",
            (first_ts, last_ts),
        ).fetchall() if first_ts and last_ts else []
        onset_events = []
        for r in onset_rows:
            try:
                d = json.loads(r["data"]) if r["data"] else {}
            except Exception:
                d = {}
            signals = d.get("signals") or []
            onset_events.append({
                "ts": r["ts"], "confidence": d.get("confidence"),
                "latency_min": d.get("latency_min"), "signals": signals,
                "accelerometer_contributed": "stillness" in signals,
            })
        out["onset_events"] = onset_events
    except Exception as exc:
        out["onset_events_error"] = repr(exc)

    # ---- 3. staging + wake detection -------------------------------------------------------
    try:
        stage_counts = Counter(r["stage"] or "None" for r in rows)
        prev = None
        transitions = []
        for r in rows:
            if r["stage"] != prev:
                transitions.append({"ts": r["ts"], "stage": r["stage"],
                                    "confidence": r["stage_confidence"]})
                prev = r["stage"]
        # WHICH path produced each label: the learned stager alone, the deep corroboration, the
        # autonomic REM/deep rescorer, or the actigraphy wake override. A night that reads
        # 207 min REM / 1 min deep (2026-09-19) is only diagnosable if the record says which
        # channel said so, and this is the one place the per-tick source is kept.
        src_counts: Counter = Counter()
        released = 0
        try:
            for r2 in conn.execute(
                    "SELECT log_payload FROM decisions WHERE night_date = ? AND state IN "
                    "('induction','maintenance','wake_recovery','wake_window')", (night_date,)):
                try:
                    pl2 = json.loads(r2[0]) if r2[0] else {}
                except Exception:
                    continue
                src_counts[str(pl2.get("stage_source") or "none")] += 1
                if (pl2.get("preemption") or {}).get("settle_released"):
                    released += 1
        except Exception:
            pass
        out["staging"] = {
            "stage_distribution": dict(stage_counts),
            "stage_sources": dict(src_counts),
            "transitions": transitions,
            "wake_events": [{"ts": r["ts"], "stage": r["stage"]} for r in rows if r["wake_event"]],
            "settle_released_ticks": released,
        }
        wl = conn.execute("SELECT * FROM wake_log WHERE date = ?", (night_date,)).fetchone()
        out["wake_log"] = dict(wl) if wl else None
    except Exception as exc:
        out["staging_error"] = repr(exc)

    # ---- 3b. thermal exposure -----------------------------------------------------------------
    # A night can be entirely inside the comfort band at every instant and still be far too cold,
    # because nothing about a single reading captures how LONG the bed sat there. 2026-08-24 held
    # 65-67F for four straight hours and the user reported waking from cold. Publish the measured
    # comfort edges alongside the actual exposure so that is visible off-box instead of inferred.
    try:
        prof = None
        for getter in ("get_comfort_profile",):
            fn = getattr(repo, getter, None)
            if callable(fn):
                try:
                    prof = fn()
                except Exception:
                    prof = None
                break
        out["comfort_profile"] = prof
        # ...and the band the controller actually steered by (the stored one moved by the
        # morning anchor and re-centred on your own choices). The cool-edge exposure below is
        # judged against it: against the summer sweep a night on your own 80-85 F band reads as
        # "never near the cool edge" when it may have sat on it all night.
        try:
            from sleepctl.learning.comfort_in_force import band_in_force
            in_force = band_in_force(repo)
        except Exception:
            in_force = None
        out["comfort_band_in_force"] = in_force
        from sleepctl.controller.calibration import level_to_fahrenheit

        levels = [(r["ts"], r["commanded_level"], r["controller_state"])
                  for r in rows if r["commanded_level"] is not None]
        maint = [lv for _, lv, st in levels if st in ("maintenance", "wake_recovery")]
        exposure = {"n_commanded": len(levels)}
        if maint:
            temps = [level_to_fahrenheit(int(lv)) for lv in maint]
            exposure.update({
                "maintenance_min_f": round(min(temps), 1),
                "maintenance_mean_f": round(sum(temps) / len(temps), 1),
                "maintenance_max_f": round(max(temps), 1),
            })
            cool_edge = ((in_force or {}).get("cool_edge_f") if isinstance(in_force, dict)
                         else None)
            if cool_edge is None and isinstance(prof, dict):
                cool_edge = prof.get("cool_edge_f")
            if cool_edge is not None:
                near = sum(1 for t in temps if t <= float(cool_edge) + 1.0)
                exposure["minutes_within_1F_of_cool_edge"] = near
                exposure["frac_at_cool_edge"] = round(near / len(temps), 3)
        out["thermal_exposure"] = exposure
    except Exception as exc:
        out["thermal_exposure_error"] = repr(exc)

    # ---- 4. thermal steering ----------------------------------------------------------------
    try:
        iv = conn.execute(
            "SELECT ts, controller_state, action, magnitude_f, reason, held, reverted "
            "FROM interventions WHERE night_date = ? ORDER BY id ASC",
            (night_date,),
        ).fetchall()
        out["interventions"] = [dict(r) for r in iv]
        out["interventions_summary"] = {
            "n": len(iv),
            "by_action": dict(Counter(r["action"] for r in iv)),
            "by_controller_state": dict(Counter(r["controller_state"] for r in iv)),
        }
    except Exception as exc:
        out["interventions_error"] = repr(exc)
    # Which experimental arm the night ran under. A SHAM night of the efficacy micro-trial is a
    # deliberate fixed-neutral hold; without this a reader cannot tell it from a broken night.
    try:
        trow = conn.execute("SELECT arm, eligible, seed FROM efficacy_trials WHERE night_date = ?",
                            (night_date,)).fetchone()
        out["trial_arms"] = {"efficacy": ({"arm": trow["arm"], "eligible": bool(trow["eligible"]),
                                           "seed": trow["seed"]} if trow else None)}
    except Exception as exc:
        out["trial_arms"] = {"error": repr(exc)}

    # ---- 5. awakening PRE-EMPTION -------------------------------------------------------
    # Whether prevention actually ran, read straight from the per-tick decision payload. The
    # `interventions` ledger above records a narrower class of correction, so a pre-emptive
    # nudge that resolved to a small or held command left NO trace in this export at all --
    # which is why answering "did prevention fire?" previously meant re-running the whole night
    # through the controller offline. It is the most important question this system answers
    # about itself, so it belongs in the night's own record.
    try:
        drows = conn.execute(
            "SELECT ts, state, action, target_level, target_temp_f, thermal_intent, reason, "
            "log_payload FROM decisions WHERE night_date = ? ORDER BY id ASC",
            (night_date,)).fetchall()
        ticks = []
        reason_hist: dict = {}
        for r in drows:
            try:
                pl = json.loads(r["log_payload"]) if r["log_payload"] else {}
            except Exception:
                continue
            if r["state"] in ("maintenance", "wake_recovery"):
                key = _normalize_reason(r["reason"] or "")
                reason_hist[key] = reason_hist.get(key, 0) + 1
            pre = pl.get("preemption") or {}
            if not pre.get("preempting"):
                continue
            ticks.append({
                "ts": r["ts"], "state": r["state"], "action": r["action"],
                "target_level": r["target_level"],
                "target_f": r["target_temp_f"], "intent": r["thermal_intent"],
                "reason": (r["reason"] or "")[:200],
                "wake_risk": pre.get("wake_risk"),
                "risk_reasons": pre.get("risk_reasons") or [],
                "precursor_score": pre.get("precursor_score"),
                "precursor_reasons": pre.get("precursor_reasons") or [],
                "wake_window_preempt": pre.get("wake_window_preempt"),
            })
        # Saturation of each RISK REASON across ALL maintenance ticks, not just the pre-empting
        # ones. Counting reasons only on ticks that pre-empted cannot distinguish "this signal
        # identifies the risky moments" from "this signal is always on" -- and on 2026-08-27
        # `recurring_wake_window` appeared on 294/294 pre-empting ticks with no way to tell
        # which it was. A reason present on nearly every maintenance tick is not evidence.
        reason_ticks: Counter = Counter()
        maint_seen = 0
        for r in drows:
            if str(r["state"]) not in ("maintenance", "wake_recovery"):
                continue
            maint_seen += 1
            try:
                pl = json.loads(r["log_payload"]) if r["log_payload"] else {}
            except Exception:
                continue
            pre = pl.get("preemption") or {}
            for x in set(pre.get("risk_reasons") or []):
                reason_ticks[x] += 1
        # Score distributions across ALL maintenance ticks, and the DEAD ZONE before pre-emption
        # first engages. Recording scores only on ticks that pre-empted cannot answer the
        # question that matters when prevention is absent: were the precursors near-miss (so the
        # threshold is wrong) or flat (so there was genuinely nothing to act on)?
        #
        # On 2026-08-27 pre-emption did not engage until 00:49, 92 minutes after maintenance
        # began at 23:17, and five awakening ticks fell inside that gap. It is structural: for
        # the first 70 minutes after onset the only vulnerability term available is light_stage
        # (+0.10) against a 0.5 threshold -- cycle_boundary needs 70 min, back_half 270, the
        # circadian window 03:30. Whether that gap needs closing depends on the scores inside it.
        risk_scores, prec_scores = [], []
        maint_before_preempt = wakes_before_preempt = 0
        seen_preempt = False
        first_pre_ts = ticks[0]["ts"] if ticks else None
        for r in drows:
            if str(r["state"]) not in ("maintenance", "wake_recovery"):
                continue
            try:
                pl = json.loads(r["log_payload"]) if r["log_payload"] else {}
            except Exception:
                continue
            pre = pl.get("preemption") or {}
            if pre.get("wake_risk") is not None:
                risk_scores.append(float(pre["wake_risk"]))
            if pre.get("precursor_score") is not None:
                prec_scores.append(float(pre["precursor_score"]))
            if pre.get("preempting"):
                seen_preempt = True
            if not seen_preempt:
                maint_before_preempt += 1
                if (pl.get("wake_signals") or pl.get("should_wake")):
                    wakes_before_preempt += 1

        def _pcts(xs):
            if not xs:
                return None
            xs = sorted(xs)
            def q(f):
                return round(xs[min(len(xs) - 1, int(f * len(xs)))], 3)
            return {"n": len(xs), "p50": q(0.5), "p90": q(0.9), "max": round(xs[-1], 3)}

        out["risk_score_distribution"] = _pcts(risk_scores)
        out["precursor_score_distribution"] = _pcts(prec_scores)
        out["preemption_dead_zone"] = {
            "maintenance_ticks_before_first_preempt": maint_before_preempt,
            "wake_signal_ticks_in_that_window": wakes_before_preempt,
            "first_preempt_ts": first_pre_ts,
        }
        in_maint = [r for r in drows if str(r["state"]) in ("maintenance", "wake_recovery")]
        out["preemption_events"] = ticks
        # The onset detector's working state on every induction tick until it confirmed, and
        # the setpoint profile the thermal targets were anchored to. 2026-09-07 needed both.
        onset_trace, profile_seen = [], None
        for r in drows:
            try:
                pl = json.loads(r["log_payload"]) if r["log_payload"] else {}
            except Exception:
                continue
            if profile_seen is None and pl.get("thermal_profile"):
                profile_seen = pl.get("thermal_profile")
            o = pl.get("onset")
            if o and len(onset_trace) < 400:
                onset_trace.append({"ts": r["ts"], "stage": pl.get("stage"),
                                    "conf": pl.get("stage_confidence"), "signals": o.get("signals"),
                                    "run_len": o.get("run_len"), "hits": o.get("transition_hits"),
                                    "awake_hr_ref": o.get("awake_hr_ref"),
                                    "entry_ref_n": o.get("entry_ref_n"),
                                    # Why the last run that had progressed ended, and this
                                    # tick's breathing-irregularity reading: the two fields
                                    # that turn "onset was 96 min late" into a cause.
                                    "last_break": o.get("last_break"),
                                    "resp_cv": o.get("resp_cv")})
        out["onset_trace"] = onset_trace
        breaks: dict = {}
        for t in onset_trace:
            b = t.get("last_break") or {}
            why = str(b.get("why") or "").split(" (")[0]
            if why:
                rec = breaks.setdefault(why, {"n": 0, "max_run_len": 0})
                rec["n"] += 1
                rec["max_run_len"] = max(rec["max_run_len"], int(b.get("run_len") or 0))
        out["onset_breaks"] = breaks
        out["thermal_profile"] = profile_seen
        # Every INDUCTION tick as the controller saw it (stage, confidence, source, heart rate,
        # data quality, dense-history depth). The onset trace above needs the new per-tick
        # detector state; this one reads fields every decision has always carried, so it also
        # answers for nights recorded before the detector was instrumented.
        induction = []
        for r in drows:
            if r["state"] != "induction" or len(induction) >= 900:
                continue
            try:
                pl = json.loads(r["log_payload"]) if r["log_payload"] else {}
            except Exception:
                continue
            dq = pl.get("data_quality") or {}
            wi = pl.get("wearable_inputs") or {}
            induction.append({
                "ts": r["ts"], "stage": pl.get("stage"), "conf": pl.get("stage_confidence"),
                "src": pl.get("stage_source"), "hr": pl.get("heart_rate"),
                "mov": pl.get("movement"), "age_s": pl.get("data_age_seconds"),
                "dq": dq.get("score"), "dq_why": dq.get("reasons"), "hist_n": wi.get("hr_history_n"),
                "mib": pl.get("minutes_in_bed"), "action": r["action"],
                "reason": (r["reason"] or "")[:90],
            })
        out["induction_trace"] = induction
        # Breathing rate: how often it was available, from which sensor, at what confidence,
        # and how the two estimators agreed when both spoke. The number to optimise.
        resp_n = 0
        by_src: dict = {}
        confs: list = []
        for r in drows:
            try:
                pl = json.loads(r["log_payload"]) if r["log_payload"] else {}
            except Exception:
                continue
            src = pl.get("respiratory_rate_source")
            if pl.get("respiratory_rate") is not None:
                resp_n += 1
            if src:
                by_src[src] = by_src.get(src, 0) + 1
            if pl.get("respiratory_rate_conf") is not None:
                confs.append(float(pl["respiratory_rate_conf"]))
        confs.sort()
        out["respiration_summary"] = {
            "ticks": len(drows), "ticks_with_rate": resp_n,
            "by_source": by_src,
            "median_confidence": (confs[len(confs) // 2] if confs else None),
            "agreement_fraction": (round(by_src.get("rsa+acc", 0) / max(1, sum(by_src.values())), 3)
                                   if by_src else None),
        }
        # Why each maintenance tick did what it did, as a pattern histogram. The events above
        # say WHAT the pre-empt wanted; this says which layer (clamp, cap, guardrail, data
        # quality, stabilizer) had the last word -- the question 2026-09-07 could not answer.
        out["decision_reasons"] = {
            "maintenance": sorted(({"reason": k, "n": v} for k, v in reason_hist.items()),
                                  key=lambda d: -d["n"])[:12],
        }
        out["risk_reason_saturation"] = {
            k: {"ticks": v, "frac_of_maintenance": round(v / maint_seen, 3) if maint_seen else None}
            for k, v in reason_ticks.most_common()
        }
        out["preemption_summary"] = {
            "n_decisions": len(drows),
            "n_in_maintenance": len(in_maint),
            "n_preempting": len(ticks),
            "by_action": dict(Counter(t["action"] for t in ticks)),
            "risk_reasons": dict(Counter(
                x for t in ticks for x in (t["risk_reasons"] or []))),
            "precursor_reasons": dict(Counter(
                x for t in ticks for x in (t["precursor_reasons"] or []))),
        }
    except Exception as exc:
        out["preemption_error"] = repr(exc)

    # ---- 5b. HRV FEATURE WINDOWS (the Verity's richest signal) ---------------------------
    # The armband streams true beat-to-beat PPI and we persist every interval, but until now the
    # only thing that ever read them was RMSSD and RSA respiration -- the full HRV feature set
    # reached nothing at all. Topalidis et al. (Sensors 2023;23:9077) hit kappa 0.75 on THIS
    # sensor from intervals alone, so this is the largest unused signal we have.
    #
    # Exported per epoch (not as raw intervals, which would be ~29k rows a night) so the
    # autonomic sleep/wake channel can be CALIBRATED against real nights before it is allowed to
    # drive anything. That gate is the whole reason it ships disabled.
    try:
        from sleepctl.ml.sleep_wake import AUTONOMIC_FEATURE_NAMES, windows_from_ibis
        # Bounded by THIS night's window, not by "the last 24 hours". The export covers a rolling
        # 14-night history, so a now-relative query would silently return nothing for every night
        # but the most recent -- and would have looked like "this night had no IBIs" rather than
        # like a bug.
        #
        # Crossing a convention boundary here, deliberately: `raw_samples.ts` is NAIVE LOCAL and
        # `rr_intervals.ts` is AWARE UTC (see the timestamp convention at the top of
        # storage/schema.py). Comparing them directly is the exact mistake that docstring warns
        # about, so the local bounds are converted before they are used.
        rr = []
        if first_ts and last_ts:
            try:
                lo_local = datetime.fromisoformat(str(first_ts))
                hi_local = datetime.fromisoformat(str(last_ts))
                lo = lo_local.astimezone(timezone.utc).isoformat()
                hi = hi_local.astimezone(timezone.utc).isoformat()
            except Exception:
                lo = hi = None
            if lo and hi:
                for r in conn.execute(
                        "SELECT ts, rr_ms FROM rr_intervals WHERE ts >= ? AND ts <= ? "
                        "ORDER BY ts ASC", (lo, hi)).fetchall():
                    try:
                        t0 = datetime.fromisoformat(str(r["ts"])).timestamp()
                        vals = json.loads(r["rr_ms"])
                    except Exception:
                        continue
                    t = t0
                    for v in vals:
                        rr.append((t, float(v)))
                        t += float(v) / 1000.0
        if rr:
            feats, starts = windows_from_ibis(rr)
            keep = set(AUTONOMIC_FEATURE_NAMES)
            out["hrv_windows"] = [
                {"t": round(float(ts), 1),
                 **{k: round(float(v), 4) for k, v in f.items() if k in keep}}
                for ts, f in zip(starts, feats) if f
            ]
            out["hrv_windows_summary"] = {
                "n_intervals": len(rr),
                "n_windows": len(out["hrv_windows"]),
                "features": sorted(keep),
            }
        else:
            out["hrv_windows_summary"] = {"n_intervals": 0, "n_windows": 0}
    except Exception as exc:
        out["hrv_windows_error"] = repr(exc)

    # ---- 5b2. GAIT ANCHORS (independent objective wake evidence) --------------------------
    # The validation layer has never had an anchor source. `eval/wake_anchors` needs evidence
    # this system did not produce, and every wake signal we have reads motion AMPLITUDE -- so
    # amplitude cannot validate it without circularity. Cadence is read by nothing, and
    # sustained rhythmic locomotion is near-certain evidence of being awake and out of bed.
    try:
        if first_ts and last_ts:
            lo = datetime.fromisoformat(str(first_ts)).astimezone(timezone.utc).isoformat()
            hi = datetime.fromisoformat(str(last_ts)).astimezone(timezone.utc).isoformat()
            if bridge_mod is not None:
                out["gait_anchors"] = bridge_mod.gait_anchors(conn, lo, hi)
                # DECLARED anchors rank above inferred ones -- they are the only evidence that
                # can settle a disagreement between two inferences.
                out["marker_anchors"] = bridge_mod.marker_anchors(conn, lo, hi)
            # What the stager said at each DECLARED-awake instant: the only wake-detection
            # score that rests on a fact rather than another inference.
            # events.ts is NAIVE LOCAL, like raw_samples -- NOT the UTC bounds the actigraphy
            # tables above take. Comparing it to UTC strings shifted the window by the zone
            # offset and silently dropped the night's markers. Older bridge rows were stamped in
            # UTC, so fetch with a day of slack and filter on the parsed local instant.
            lo_l, hi_l = _naive_local(first_ts), _naive_local(last_ts)
            rows = conn.execute(
                "SELECT ts, data FROM events WHERE code = 'marker_vs_stage' AND ts >= ? AND ts <= ? "
                "ORDER BY ts ASC",
                ((lo_l - timedelta(days=1)).isoformat(),
                 (hi_l + timedelta(days=1)).isoformat())).fetchall()
            in_night = []
            for r in rows:
                try:
                    t = _naive_local(r["ts"])
                except Exception:
                    continue
                if lo_l <= t <= hi_l:
                    in_night.append((t, r))
            rows = [r for _t, r in sorted(in_night, key=lambda x: x[0])]
            audit = []
            for r in rows:
                try:
                    data = json.loads(r["data"]) if r["data"] else {}
                except Exception:
                    data = {}
                st = data.get("stage_at_marker")
                audit.append({"ts": r["ts"], "stage_at_marker": st, "scored_awake": st == "awake",
                              "kind": data.get("kind")})
            # The accelerometer night at 30-second resolution: enough to audit wake detection,
            # restlessness ramps, breathing and gait the next morning without the box.
            out["actigraphy_epochs"] = _actigraphy_epochs(conn, lo, hi)
            out["posture_summary"] = _posture_summary(out["actigraphy_epochs"])
            out["marker_audit"] = {
                "n": len(audit),
                "n_scored_awake": sum(1 for a in audit if a["scored_awake"]),
                "agreement": (round(sum(1 for a in audit if a["scored_awake"]) / len(audit), 2)
                              if audit else None),
                "markers": audit[:100],
            }
    except Exception as exc:
        out["gait_anchors_error"] = repr(exc)

    # ---- 5c. SLEEP/WAKE DETECTOR in SHADOW MODE ------------------------------------------
    # The dedicated detector runs here and its verdicts are published, but nothing acts on them.
    # Building a detector and wiring it to nothing is precisely how `hrv_features` came to exist
    # unused for months, and turning one loose on the control path before it has been measured
    # against real nights is the other failure. Shadow mode is the step between: it makes the
    # comparison against our live staging computable, per night, from the published record.
    try:
        from sleepctl.ml.sleep_wake import SleepWakeDetector
        wins = out.get("hrv_windows") or []
        if wins:
            starts = [w["t"] for w in wins]
            feats = [{k: v for k, v in w.items() if k != "t"} for w in wins]
            # Align the night's own actigraphy and HR onto those epochs.
            by_min: dict = {}
            for smp in out.get("raw_samples") or []:
                if str(smp.get("controller_state")) in ("idle", "None"):
                    continue
                try:
                    key = int(datetime.fromisoformat(str(smp["ts"])).timestamp() // 60)
                except Exception:
                    continue
                slot = by_min.setdefault(key, {"mv": 0.0, "hr": None, "ours": None})
                if smp.get("movement") is not None:
                    slot["mv"] = max(slot["mv"], float(smp["movement"]) * 1000.0)
                if smp.get("heart_rate") is not None:
                    slot["hr"] = float(smp["heart_rate"])
                st = str(smp.get("stage"))
                if st == "awake":
                    slot["ours"] = True
                elif st in ("light", "deep", "rem") and slot["ours"] is None:
                    slot["ours"] = False
            counts, hrs, ours = [], [], []
            for t in starts:
                slot = by_min.get(int(t // 60)) or {}
                counts.append(slot.get("mv") or 0.0)
                hrs.append(slot.get("hr"))
                ours.append(slot.get("ours"))
            res = SleepWakeDetector().score_night(feats, counts=counts, hr=hrs)
            judged = [(r, o) for r, o in zip(res, ours) if o is not None]
            agree = sum(1 for r, o in judged if r.awake == o)
            out["sleep_wake_shadow"] = {
                "n_epochs": len(res),
                "n_comparable": len(judged),
                "agreement_with_live_staging": (round(agree / len(judged), 3) if judged else None),
                "detector_awake": sum(1 for r in res if r.awake),
                "live_awake": sum(1 for _r, o in judged if o),
                # Where the detector sees wake and the live path does not. That direction is the
                # one that matters: it is the under-called WASO the reference algorithms found.
                "detector_wake_live_sleep": sum(1 for r, o in judged if r.awake and not o),
                "live_wake_detector_sleep": sum(1 for r, o in judged if o and not r.awake),
                "autonomic_enabled": SleepWakeDetector.AUTONOMIC_DEFAULT,
            }
    except Exception as exc:
        out["sleep_wake_shadow_error"] = repr(exc)

    # ---- 5d. BED EXIT --------------------------------------------------------------------
    # Published every tick, not only when it fires. The question worth answering from a night is
    # how CLOSE the detector ran to its threshold during ordinary restless hours -- a detector
    # that only reports its own firings can never be shown to be safe, only to have acted.
    try:
        brows = conn.execute(
            "SELECT ts, log_payload FROM decisions WHERE night_date = ? ORDER BY id ASC",
            (night_date,)).fetchall()
        events, judged, near = [], 0, 0
        max_conf = 0.0
        blocked: Counter = Counter()
        for r in brows:
            try:
                pl = json.loads(r["log_payload"]) if r["log_payload"] else {}
            except Exception:
                continue
            why = pl.get("bed_entry_blocked")
            if why:
                blocked[str(why)] += 1
            be = pl.get("bed_exit")
            if not be:
                continue
            judged += 1
            conf = float(be.get("confidence") or 0.0)
            max_conf = max(max_conf, conf)
            if conf > 0:
                near += 1
            if be.get("out_of_bed"):
                events.append({"ts": str(r["ts"]), **be})
        out["bed_exit_events"] = events
        out["bed_exit_summary"] = {
            "ticks_judged": judged,
            "ticks_with_any_evidence": near,
            "max_confidence": round(max_conf, 3),
            "exits": len(events),
            "entries_blocked": dict(blocked),
        }
    except Exception as exc:
        out["bed_exit_error"] = repr(exc)
    # Mid-night bed exits that PAUSED the night (controller._track_night_pause): how many, and
    # for how long in total -- the time away is wake after sleep onset, not a second night.
    try:
        prow = conn.execute(
            "SELECT ts FROM decisions WHERE night_date = ? AND reason LIKE '%night paused%' "
            "ORDER BY id ASC", (night_date,)).fetchall()
        times = [datetime.fromisoformat(str(r["ts"])) for r in prow]
        pauses, last = 0, None
        for t in times:
            if last is None or (t - last).total_seconds() > 180:
                pauses += 1
            last = t
        out["night_pauses"] = {"n": pauses, "paused_ticks": len(times)}
    except Exception as exc:
        out["night_pauses_error"] = repr(exc)

    # ---- 6. in-night STEERING ------------------------------------------------------------
    # Same reasoning as pre-emption above: the steerer's per-tick verdict was already in the
    # decision payload but never exported, so "how did steering do?" could only be answered by
    # REPLAYING the night offline -- and the replay recomputes staging from scratch, which on
    # 2026-08-27 produced 312 min of REM against the live 69.8 min. Steering decisions are
    # driven by the deep/REM deficits, so a replay disagreeing that badly about the hypnogram
    # cannot say anything reliable about the steerer. Read the real verdicts instead.
    try:
        srows = conn.execute(
            "SELECT ts, state, action, log_payload FROM decisions WHERE night_date = ? "
            "ORDER BY id ASC", (night_date,)).fetchall()
        maneuvers: Counter = Counter()
        active = defending = judged = 0
        first_deep = last = None
        for r in srows:
            try:
                pl = json.loads(r["log_payload"]) if r["log_payload"] else {}
            except Exception:
                continue
            st = pl.get("steering") or {}
            if not st:
                continue
            if st.get("reason") is not None:
                judged += 1
            m = st.get("maneuver")
            if m:
                maneuvers[m] += 1
            if st.get("active"):
                active += 1
            if st.get("defending"):
                defending += 1
            if first_deep is None and st.get("deep_min_so_far") is not None:
                first_deep = st.get("deep_min_so_far")
            last = st
        out["steering_summary"] = {
            "n_decisions": len(srows),
            "n_judged": judged,
            "maneuvers": dict(maneuvers),
            "n_acquiring": active,
            "n_defending": defending,
            "final": last,
        }
    except Exception as exc:
        out["steering_error"] = repr(exc)

    # ---- 6b. DECLARED AWAKENINGS from the morning note -------------------------------------
    # "awake 00:15-00:25, up 3:10" is ground truth the same way a tap is, only coarser, and it
    # exists on the nights the sleeper forgot to tap. Scored against the stages held inside.
    try:
        from sleepctl.learning.declared_awakenings import score_declared
        out["declared_awakenings"] = score_declared(repo, night_date)
    except Exception as exc:
        out["declared_awakenings_error"] = repr(exc)

    # ---- 7. STAGE PLAUSIBILITY -----------------------------------------------------------
    # No polysomnography here, so accuracy is unmeasurable; plausibility is not. Each called
    # stage is judged against its physiological signature in this same night's signals
    # (sleepctl/eval/stage_consistency). 2026-09-19: 104 min of REM whose breathing was
    # MORE regular than light sleep's. The latest verdict is kept in settings_kv so the
    # diagnostics battery and the health snapshot can say it without rebuilding the night.
    try:
        from sleepctl.eval.stage_consistency import stage_consistency
        sc = stage_consistency(out)
        out["staging_consistency"] = sc
        # Exports run over the recent nights in whatever order; only a night at least as new
        # as the one already recorded may replace it (2026-09-20: the 09-07 night, exported
        # last, overwrote the 09-19 verdict in the health snapshot).
        prev_date = None
        try:
            row = conn.execute("SELECT value FROM settings_kv WHERE key='staging_consistency_latest'").fetchone()
            prev_date = (json.loads(row[0]) or {}).get("night_date") if row and row[0] else None
        except Exception:
            prev_date = None
        if sc.get("n_epochs") and (prev_date is None or str(night_date) >= str(prev_date)):
            conn.execute(
                "INSERT INTO settings_kv (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("staging_consistency_latest",
                 json.dumps({"night_date": night_date, "summary": sc.get("summary"),
                             "verdicts": sc.get("verdicts"), "shares": sc.get("shares"),
                             "outside_norms": sc.get("outside_norms"),
                             "n_epochs": sc.get("n_epochs")})))
            conn.commit()
    except Exception as exc:
        out["staging_consistency_error"] = repr(exc)

    return out


def export_bytes(export: dict) -> bytes:
    """Deterministic, stable-ordered JSON encoding (+ trailing newline) for git-friendly diffs."""
    return json.dumps(export, indent=2, sort_keys=True, default=str).encode("utf-8") + b"\n"


def _write_error_file(out_path: str, exc: BaseException) -> None:
    payload = {"schema": SCHEMA, "error": repr(exc), "generated_utc": _iso(None)}
    try:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    except Exception:
        pass
    with open(out_path, "wb") as fh:
        fh.write(export_bytes(payload))


# ------------------------------------------------------------------ the side files
EVENTS_HOURS = 72
EVENTS_MAX = 2000
#: What the box did, not how the sleeper is: wellness, check-ins, sleep, presence and
#: experiment events are never published.
EVENT_CATEGORIES = ("alert", "backup", "device", "lifecycle", "lights", "remote_action",
                    "repair", "self_test", "sensor", "state", "thermal", "wake")
_PRIVATE_EVENT = re.compile(
    r"report|illness|health|marker|check.?in|meal|comfort|wellness|onset|awaken|shared|"
    r"second person|two people|other side|both sides|partner|pod_side_moved", re.I)
_ADDRESS = re.compile(r"https?://\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:ts\.net|local|com|net|org|io|sh)\b\S*"
                      r"|\b\d{1,3}(?:\.\d{1,3}){3}\b")


def public_events(conn, now: Optional[datetime] = None) -> list:
    """The last three days of operational events, scrubbed. No ``data``: it holds readings."""
    from app import health_snapshot
    since = ((now or datetime.now()) - timedelta(hours=EVENTS_HOURS)).isoformat()
    marks = ",".join("?" * len(EVENT_CATEGORIES))
    rows = conn.execute(
        f"SELECT ts, category, severity, code, message FROM events WHERE ts >= ? AND category "
        f"IN ({marks}) ORDER BY ts DESC, id DESC LIMIT ?",
        (since, *EVENT_CATEGORIES, EVENTS_MAX)).fetchall()

    def clean(v):
        if v is None:
            return None
        text = health_snapshot._scrub(health_snapshot.scrub(str(v)))
        return _ADDRESS.sub("[address]", text)[:300]

    keys = ("ts", "category", "severity", "code", "message")
    return [{k: clean(v) for k, v in zip(keys, tuple(r))} for r in reversed(rows)
            if not _PRIVATE_EVENT.search(f"{r[3]} {r[4]}")]


def _scorecard_file(conn) -> dict:
    from sleepctl.insight import scorecard
    return scorecard.build(conn)


def _usage_file(conn) -> dict:
    from app import usage
    return {"days": 30, "screens": {s["screen"]: s["n"] for s in usage.totals(conn)["screens"]}}


def _write_side_files(conn, out_dir: str) -> None:
    """scorecard.json, usage.json, events.json. One that fails is left out, never fatal."""
    for name, build in (("scorecard.json", _scorecard_file), ("usage.json", _usage_file),
                        ("events.json", lambda c: {"events": public_events(c)})):
        try:
            data = export_bytes(build(conn))
            with open(os.path.join(out_dir, name), "wb") as fh:
                fh.write(data)
        except Exception as exc:
            sys.stderr.write(f"night_export: {name} skipped: {type(exc).__name__}\n")


def write_exports(db_path: str, out_dir: str, nights: int = 14) -> list:
    """Write one JSON file per recent night_date into ``out_dir``; return the paths written.

    A normal empty/partial night is a success (exit 0). A HARD failure (couldn't open the DB)
    still writes a minimal error file and raises ``SystemExit(1)`` so the PS layer records FAIL.
    """
    repo = None
    try:
        repo = _build_repo(db_path)
        dates = _recent_night_dates(repo.conn, nights)
        os.makedirs(out_dir, exist_ok=True)
        paths = []
        for d in dates:
            export = build_night_export(repo, d)
            path = os.path.join(out_dir, f"night-{d}.json")
            with open(path, "wb") as fh:
                fh.write(export_bytes(export))
            paths.append(path)
        _write_side_files(repo.conn, out_dir)
        return paths
    except Exception as exc:
        try:
            _write_error_file(os.path.join(out_dir, "error.json"), exc)
        except Exception:
            pass
        raise SystemExit(1)
    finally:
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.stderr.write("usage: python -m app.night_export <db_path> <out_dir> [nights]\n")
        raise SystemExit(2)
    _db_path = sys.argv[1]
    _out_dir = sys.argv[2]
    _nights = int(sys.argv[3]) if len(sys.argv) > 3 else 14
    _paths = write_exports(_db_path, _out_dir, nights=_nights)
    for p in _paths:
        print(p)
