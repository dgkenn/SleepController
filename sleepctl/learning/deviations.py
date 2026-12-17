"""The deviation grid for the app's Data tab (GET /datacenter/deviations, docs/DATA_TAB_V2.md D1).

One row per measure, one cell per night: how far that night was from the owner's own usual, as a
robust z-score ((value - median) / robust sd) against the last 90 nights up to the latest one.
Rows: every biomarker with a usual range (``sleepctl.biomarkers``), then the night measures
asleep, deep, rem, awake, onset and hr_dip. Read-only, best effort per row (a row that fails is
left out), never raises. Private (values and dates).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.learning import night_metrics as nm

DAYS = (14, 30, 60)
BASELINE_DAYS = 90
MIN_N = 7
Z_UNUSUAL = 2.0
#: (key, title, night_metrics column, good direction, smallest spread worth believing)
NIGHT_ROWS = (
    ("asleep", "Time asleep", "sleep_min", "higher", 10.0),
    ("deep", "Deep sleep", "deep_min", "higher", 8.0),
    ("rem", "REM sleep", "rem_min", "higher", 8.0),
    ("awake", "Time awake", "waso_min", "lower", 5.0),
    ("onset", "Time to fall asleep", "onset_latency_min", "lower", 4.0),
    ("hr_dip", "Heart rate dip", "hr_dip", "higher", 2.0),
)


def latest_night(conn, now: datetime) -> str:
    try:
        from sleepctl.learning import night_detail
        nd = night_detail.latest_night(conn, today=now.date())
    except Exception:
        nd = None
    return nd or (now.date() - timedelta(days=1)).isoformat()


def _tone(z: Optional[float], good: str) -> str:
    if z is None:
        return "none"
    if abs(z) < Z_UNUSUAL:
        return "usual"
    if good == "none":
        return "attention"
    favourable = z > 0 if good == "higher" else z < 0
    return "good" if favourable else "attention"


def _row(key: str, title: str, kind: str, good: str, dates: List[str],
         values: Dict[str, float], median: float, sd: float, nd: int) -> Optional[dict]:
    cells, unusual, any_value = [], 0, False
    for d in dates:
        v = values.get(d)
        if v is None:
            cells.append({"date": d, "value": None, "z": None, "tone": "none"})
            continue
        any_value = True
        z = round((v - median) / sd, 2)
        if abs(z) >= Z_UNUSUAL:
            unusual += 1
        cells.append({"date": d, "value": round(v, nd), "z": z, "tone": _tone(z, good)})
    if not any_value:
        return None
    return {"key": key, "title": title, "kind": kind, "good_direction": good, "cells": cells,
            "unusual": unusual}


def _biomarker_rows(conn, dates: List[str], end: str) -> List[dict]:
    from sleepctl.biomarkers import baseline as B
    from sleepctl.biomarkers import engine
    from sleepctl.biomarkers.catalog import MARKERS
    out = []
    for m in MARKERS:
        try:
            rows = engine.series(conn, m.key, days=BASELINE_DAYS + len(dates), end=end)
            if not rows:
                continue
            src = rows[-1][4].get("src")
            same = [(d, v) for d, v, _, _, meta in rows if meta.get("src") == src and d <= end]
            base = B.robust_baseline([v for d, v in same if d >= (
                date.fromisoformat(end) - timedelta(days=BASELINE_DAYS)).isoformat()], m.floor)
            if base["n"] < B.MIN_BASELINE_N:
                continue
            good = {"higher": "higher", "lower": "lower"}.get(m.good_direction, "none")
            r = _row(m.key, m.name, "biomarker", good, dates, dict(same), base["median"],
                     base["spread"], m.decimals + 1)
            if r:
                out.append(r)
        except Exception:
            continue
    return out


def _hr_dips(conn, dates: List[str]) -> Dict[str, float]:
    """The heart rate's overnight fall per night, as ``morning.hr_dip_pct`` defines it ((the
    night date's 10-20 h mean - the next 00-06 h mean) / the daytime mean, %), from one read of
    Apple heart rate instead of one per night."""
    from sleepctl.biomarkers import sources as S
    lo = S.day_window(dates[0])[0]
    hi = S.day_window((date.fromisoformat(dates[-1]) + timedelta(days=2)).isoformat())[0]
    day: Dict[str, List[float]] = {}
    night: Dict[str, List[float]] = {}
    for t, v, _ in S.apple(conn, "heart_rate", lo, hi):
        dt = datetime.fromtimestamp(t)
        if 10 <= dt.hour < 20:
            day.setdefault(dt.date().isoformat(), []).append(v)
        elif dt.hour < 6:
            night.setdefault((dt.date() - timedelta(days=1)).isoformat(), []).append(v)
    out = {}
    for d in dates:
        a, b = day.get(d) or [], night.get(d) or []
        if len(a) >= 10 and len(b) >= 10 and sum(a) > 0:
            dm = sum(a) / len(a)
            out[d] = round((dm - sum(b) / len(b)) / dm * 100.0, 1)
    return out


def _night_rows(conn, dates: List[str], end: str) -> List[dict]:
    table = nm.table(conn, days=BASELINE_DAYS + len(dates), today=date.fromisoformat(end)
                     + timedelta(days=1))
    out = []
    for key, title, col, good, floor in NIGHT_ROWS:
        try:
            if col == "hr_dip":
                vals = _hr_dips(conn, dates)
                hist = list(vals.values())
            else:
                vals = {d: x[col] for d, x in table.items() if x.get(col) is not None}
                hist = [v for d, v in vals.items() if d <= end]
            if len(hist) < MIN_N:
                continue
            band = nm.robust_band(hist)
            sd = max(band["spread"], 0.03 * abs(band["median"]), floor)
            r = _row(key, title, "night", good, dates, vals, band["median"], sd, 1)
            if r:
                out.append(r)
        except Exception:
            continue
    return out


def build(conn, days: int = 30, now: Optional[datetime] = None) -> dict:
    """``{days, generated, dates, rows, worst_dates}`` (docs/DATA_TAB_V2.md D1)."""
    now = now or datetime.now()
    end = latest_night(conn, now)
    dates = [(date.fromisoformat(end) - timedelta(days=k)).isoformat()
             for k in range(days - 1, -1, -1)]
    rows: List[dict] = []
    for fn in (_biomarker_rows, _night_rows):
        try:
            rows += fn(conn, dates, end)
        except Exception:
            pass
    rows.sort(key=lambda r: -r["unusual"])             # stable: catalogue order within a count
    count: Dict[str, int] = {}
    for r in rows:
        for c in r["cells"]:
            if c["z"] is not None and abs(c["z"]) >= Z_UNUSUAL:
                count[c["date"]] = count.get(c["date"], 0) + 1
    worst = sorted(count, key=lambda d: (-count[d], d), reverse=False)[:3]
    return {"days": days, "generated": now.isoformat(timespec="minutes"), "dates": dates,
            "rows": rows, "worst_dates": worst}


__all__ = ["build", "DAYS"]
