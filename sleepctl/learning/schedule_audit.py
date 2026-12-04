"""Sleep debt, regularity and tonight's bedtime, from the Watch's MEASURED sleep.

Feeling unrefreshed has two common, unglamorous causes before anything medical: not enough
sleep (time in bed is not time asleep) and an irregular schedule. The controller's own nightly
summaries are its estimate; this audit uses Apple's sleep stages instead:

* **sleep debt**: need minus measured sleep, summed over the last ``HORIZON`` nights (a long
  night pays some back), plus the average per night;
* **regularity**: the Sleep Regularity Index (Phillips et al. 2017: the chance of being in the
  same state, asleep or awake, at the same clock time on consecutive days, scaled -100..100;
  in a large cohort a lower SRI predicted mortality more strongly than sleep duration did,
  Windred et al. 2024), the spread of sleep onset and wake time, and social jet lag (weekend
  vs weekday mid-sleep);
* **tonight's bedtime**: wake time minus your need, minus how long you usually take to fall
  asleep, minus a share of the debt (repaid over about a week, at most an hour a night).

Private (never in the health snapshot).
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from sleepctl.learning import recovery
from sleepctl.learning.wearable_consensus import recent_nights

NEED_MIN = 480.0
HORIZON = 14
EPOCH_S = 300
DEFAULT_LATENCY_MIN = 15.0
MAX_EXTRA_MIN = 60.0
REPAY_NIGHTS = 7.0


def _nights(conn, limit: int, today: Optional[date] = None) -> List[dict]:
    """Apple-STAGED nights from the last ``limit`` days (counted back from ``today``).

    The same nights the plan uses (``recovery.watch_measured_nights``): "the last 14 stored
    nights" reached back months over a gap, and a partial sync that is one unstaged "asleep"
    block measures neither the whole night nor when you fell asleep, so the card showed a
    different debt and bedtime from the one the controller planned with."""
    today = today or date.today()
    out = []
    for nd, lo, hi in recent_nights(conn, limit=limit * 2 + 4):
        try:
            age = (today - datetime.fromisoformat(str(nd)[:10]).date()).days
        except ValueError:
            continue
        if age > limit:
            break           # newest first: everything after this is older still
        ref = recovery.night_outcomes(conn, lo, hi)
        if ref is None:
            continue
        if not ((ref.get("deep_min") or 0) + (ref.get("rem_min") or 0)
                + (ref.get("light_min") or 0)) > 0:
            continue        # Apple did not stage it (an "asleep"-only block)
        segs = recovery._apple_segments(conn, lo, hi)
        sleep = [(a, b) for a, b, s in segs if s in ("core", "deep", "rem", "asleep")]
        in_bed = [a for a, _, s in segs if s == "in_bed" and a <= ref["onset_unix"]]
        latency = (ref["onset_unix"] - min(in_bed)) / 60.0 if in_bed else None
        out.append({"night": nd, "onset": ref["onset_unix"], "final": ref["final_unix"],
                    "tst_min": ref["total_sleep_min"], "sleep": sleep,
                    "latency_min": latency if latency is not None and latency < 120 else None})
        if len(out) >= limit:
            break
    return sorted(out, key=lambda n: n["night"])


def _clock(t: float) -> float:
    """Minutes past 18:00 (an evening-centred clock, so 23:30 and 00:30 are an hour apart)."""
    d = datetime.fromtimestamp(t)
    return ((d.hour * 60 + d.minute) - 18 * 60) % 1440


def _fmt(m: float) -> str:
    m = int(round(m)) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def sri(nights: List[dict]) -> Optional[float]:
    """Sleep Regularity Index over consecutive night pairs (noon-to-noon days)."""
    by = {n["night"]: n for n in nights}
    scores = []
    for n in nights:
        nxt = by.get((datetime.fromisoformat(n["night"]) + timedelta(days=1)).date().isoformat())
        if nxt is None:
            continue
        base = datetime.fromisoformat(n["night"]).replace(hour=12).timestamp()
        same = tot = 0
        for k in range(0, 86400, EPOCH_S):
            t1, t2 = base + k, base + k + 86400
            s1 = any(a <= t1 < b for a, b in n["sleep"])
            s2 = any(a <= t2 < b for a, b in nxt["sleep"])
            same += s1 == s2
            tot += 1
        scores.append(same / tot)
    if not scores:
        return None
    return round(-100.0 + 200.0 * statistics.fmean(scores), 1)


def _hhmm_to_min(s: str) -> Optional[int]:
    try:
        hh, mm = str(s)[:5].split(":")
        return int(hh) * 60 + int(mm)
    except Exception:
        return None


def audit(conn, wake_time: Optional[str] = None, need_min: float = NEED_MIN,
          wake_is_usual: bool = False, latency_fallback_min: Optional[float] = None,
          today: Optional[date] = None) -> dict:
    nights = _nights(conn, HORIZON, today=today)
    out: Dict = {"nights": len(nights), "need_h": round(need_min / 60.0, 1)}
    if not nights:
        out["message"] = "No nights with Watch sleep yet."
        return out
    tst = [n["tst_min"] for n in nights]
    # The same debt the controller plans with (benchmarks.sleep_debt_min: the last 14 days,
    # recent nights weighted most), so the card and the plan never show two numbers.
    from types import SimpleNamespace
    from sleepctl.benchmarks import sleep_debt_min
    debt = float(sleep_debt_min([SimpleNamespace(date=n["night"], total_sleep_min=n["tst_min"])
                                 for n in nights], need_min=int(need_min)))
    out.update({
        "avg_sleep_h": round(statistics.fmean(tst) / 60.0, 2),
        "debt_h": round(debt / 60.0, 1),
        "short_nights": sum(1 for x in tst if x < need_min - 60),
    })
    onsets = [_clock(n["onset"]) for n in nights]
    wakes = [_clock(n["final"]) for n in nights]
    mids = [(_clock(n["onset"]) + ((n["final"] - n["onset"]) / 120.0)) for n in nights]
    out["onset_mean"] = _fmt(statistics.fmean(onsets) + 18 * 60)
    out["wake_mean"] = _fmt(statistics.fmean(wakes) + 18 * 60)
    out["onset_sd_min"] = round(statistics.pstdev(onsets)) if len(onsets) >= 3 else None
    out["wake_sd_min"] = round(statistics.pstdev(wakes)) if len(wakes) >= 3 else None
    out["sri"] = sri(nights)
    free = [m for n, m in zip(nights, mids) if datetime.fromisoformat(n["night"]).weekday() in (4, 5)]
    work = [m for n, m in zip(nights, mids) if datetime.fromisoformat(n["night"]).weekday() not in (4, 5)]
    out["social_jetlag_min"] = (round(abs(statistics.fmean(free) - statistics.fmean(work)))
                                if len(free) >= 2 and len(work) >= 2 else None)
    lat = [n["latency_min"] for n in nights if n["latency_min"] is not None]
    # Apple's in-bed-to-asleep when it records in-bed time; else the controller's measured
    # onset latency (the same the plan uses); else a default.
    latency = (statistics.median(lat) if len(lat) >= 3 else
               float(latency_fallback_min) if latency_fallback_min is not None
               else DEFAULT_LATENCY_MIN)
    out["latency_min"] = round(latency)

    findings = []
    if out["avg_sleep_h"] < need_min / 60.0 - 0.5:
        findings.append(f"You average {out['avg_sleep_h']:.1f} h asleep against an {need_min / 60:.0f} h "
                        f"need: {out['debt_h']} h of sleep debt (recent nights count most).")
    if out["sri"] is not None and out["sri"] < 70:
        findings.append(f"Regularity {out['sri']:.0f}/100: your sleep times move around a lot "
                        "(a steady schedule is one of the strongest levers on how rested you feel).")
    if out["onset_sd_min"] is not None and out["onset_sd_min"] > 60:
        findings.append(f"Sleep onset varies by about {out['onset_sd_min']} min night to night.")
    if out["social_jetlag_min"] is not None and out["social_jetlag_min"] >= 60:
        findings.append(f"Weekend sleep runs {out['social_jetlag_min']} min off weekdays "
                        "(social jet lag).")
    out["findings"] = findings

    wake = _hhmm_to_min(wake_time) if wake_time else None
    if wake is not None:
        extra = min(MAX_EXTRA_MIN, debt / REPAY_NIGHTS) if debt >= 120 else 0.0
        extra = 15.0 * round(extra / 15.0)
        asleep_by = (wake - need_min - extra) % 1440
        in_bed_by = (asleep_by - latency) % 1440
        out["tonight"] = {
            "wake": _fmt(wake), "asleep_by": _fmt(asleep_by), "in_bed_by": _fmt(in_bed_by),
            "extra_for_debt_min": int(extra), "wake_is_usual": bool(wake_is_usual),
            "lights_down_by": _fmt(in_bed_by - 60),
        }
        what = (f"your usual {_fmt(wake)} wake (no alarm set yet)" if wake_is_usual
                else f"your {_fmt(wake)} alarm")
        msg = f"In bed by {_fmt(in_bed_by)} to be asleep by {_fmt(asleep_by)} for {what}"
        if extra:
            msg += f" ({int(extra)} min extra to pay back the debt)"
        out["message"] = msg + "."
    return out


__all__ = ["audit", "sri"]
