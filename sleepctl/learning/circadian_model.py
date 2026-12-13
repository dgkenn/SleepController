"""The body clock from a mathematical model, not just sleep midpoints.

``controller.circadian`` estimates phase from where recent sleep midpoints fell. This runs a
published limit-cycle model of the human circadian pacemaker (Hannay 2019 two-population,
through Arcascope's open-source ``circadian`` package in the sidecar environment, see
``ml.oss_sidecar``) on the sleeper's own LIGHT history, which is what actually moves the clock:

    light (lux, 10-min bins, last 14 days)
      = 0 while asleep (our nights, else Apple Health sleep)
      + indoor baseline by clock hour (250 lux by day, 60 in the evening)
      + outdoor daylight (Apple Health "time in daylight" minutes -> ~10,000 lux for that share)
      + a small activity term from steps on days with no daylight reading

The model returns CBTmin (core body temperature minimum) and DLMO (dim-light melatonin onset)
for every simulated day. Two things use them:

* **Natural wake** for nights with no alarm: the next CBTmin plus this sleeper's own gap
  between CBTmin and when they actually woke (median over the nights in the window). On a
  stable schedule this equals the habitual wake; after a schedule shift it moves with the clock
  the way the model says it does, instead of lagging two weeks behind a median.
* The **circadian view** (``/circadian``): DLMO and CBTmin clocks next to the midpoint estimate.

Stored in ``circadian_model`` (one row per day it ran). Everything degrades to the old behaviour:
no sidecar, under 7 days of usable history, or a model answer that does not fit -> nothing.
"""

from __future__ import annotations

import json
import statistics
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

BIN_MIN = 10
WINDOW_DAYS = 14
MIN_DAYS = 7
MIN_WAKES = 3
INDOOR_DAY_LUX = 250.0
INDOOR_EVENING_LUX = 60.0
DAYLIGHT_LUX = 10000.0
STEP_LUX_PER_100 = 60.0          # steps per 10-min bin -> extra lux (an outdoor-walk proxy)
STEP_LUX_CAP = 600.0
FRESH_H = 30.0                   # a stored run older than this is not used for steering
GAP_RANGE_H = (0.5, 5.0)         # a CBTmin->wake gap outside this is not physiology

DDL = """
CREATE TABLE IF NOT EXISTS circadian_model (
    day TEXT PRIMARY KEY,        -- local date it ran
    computed TEXT NOT NULL,      -- local ISO time
    model TEXT,
    cbtmin_clock TEXT,           -- latest CBTmin, HH:MM local
    dlmo_clock TEXT,             -- latest DLMO, HH:MM local
    natural_wake_clock TEXT,     -- next CBTmin + personal gap, HH:MM local
    gap_h REAL,
    n_days INTEGER,
    detail TEXT                  -- JSON: per-day markers, inputs used
)
"""


def ensure_schema(conn) -> None:
    conn.execute(DDL)


def _local(ts: str) -> Optional[datetime]:
    """Naive local datetime from an ISO string (with or without offset)."""
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None
    if d.tzinfo is not None:
        d = d.astimezone().replace(tzinfo=None)
    return d


def _sleep_intervals(conn, repo_nights, lo: datetime, hi: datetime) -> List[Tuple[datetime, datetime]]:
    out: List[Tuple[datetime, datetime]] = []
    for n in repo_nights or []:
        b, w = getattr(n, "bedtime", None), getattr(n, "wake_time", None)
        if b is not None and w is not None and w > b and (w - b) < timedelta(hours=16):
            out.append((b.replace(tzinfo=None), w.replace(tzinfo=None)))
    try:
        # health_sleep is UTC ISO; a naive datetime's astimezone() reads it as local time
        rows = conn.execute("SELECT start, end, stage FROM health_sleep WHERE end >= ? AND start <= ?",
                            ((lo - timedelta(days=1)).astimezone(timezone.utc).isoformat(),
                             hi.astimezone(timezone.utc).isoformat())).fetchall()
    except Exception:
        rows = []
    for s, e, stage in rows:
        if str(stage).lower() in ("awake", "in_bed", "inbed"):
            continue
        a, b = _local(s), _local(e)
        if a and b and b > a:
            out.append((a, b))
    return out


def _health_series(conn, metric: str, lo: datetime, hi: datetime) -> List[Tuple[datetime, float]]:
    try:
        rows = conn.execute("SELECT ts, value FROM apple_health WHERE metric = ? ORDER BY ts",
                            (metric,)).fetchall()
    except Exception:
        return []
    out = []
    for ts, v in rows:
        d = _local(ts)
        if d is not None and lo <= d < hi and v is not None:
            out.append((d, float(v)))
    return out


def build_light(conn, nights, now: Optional[datetime] = None, days: int = WINDOW_DAYS
                ) -> Optional[dict]:
    """``{"start": datetime, "lux": [...], "asleep": [...], "days_with_data": n}`` (10-min bins)."""
    now = (now or datetime.now()).replace(second=0, microsecond=0)
    start = (now - timedelta(days=days)).replace(hour=0, minute=0)
    n_bins = int((now - start).total_seconds() // (BIN_MIN * 60))
    if n_bins < MIN_DAYS * 24 * 60 // BIN_MIN:
        return None
    asleep = [False] * n_bins
    for a, b in _sleep_intervals(conn, nights, start, now):
        i0 = max(0, int((a - start).total_seconds() // (BIN_MIN * 60)))
        i1 = min(n_bins, int((b - start).total_seconds() // (BIN_MIN * 60)) + 1)
        for i in range(i0, i1):
            asleep[i] = True
    daylight = [0.0] * n_bins
    day_has_daylight: Dict[str, bool] = {}
    for d, minutes in _health_series(conn, "time_in_daylight", start, now):
        i = int((d - start).total_seconds() // (BIN_MIN * 60))
        left = max(0.0, minutes)
        while left > 0 and 0 <= i < n_bins:
            take = min(left, BIN_MIN - daylight[i])
            daylight[i] += take
            left -= take
            i += 1
        day_has_daylight[d.date().isoformat()] = True
    steps = [0.0] * n_bins
    for d, v in _health_series(conn, "step_count", start, now):
        i = int((d - start).total_seconds() // (BIN_MIN * 60))
        if 0 <= i < n_bins:
            steps[i] += max(0.0, v)
    lux: List[float] = []
    sleep_days = set()
    for i in range(n_bins):
        t = start + timedelta(minutes=i * BIN_MIN)
        if asleep[i]:
            lux.append(0.0)
            sleep_days.add((t - timedelta(hours=12)).date())
            continue
        h = t.hour + t.minute / 60.0
        base = INDOOR_DAY_LUX if 7.0 <= h < 19.0 else (INDOOR_EVENING_LUX if h >= 19.0 or h < 1.0
                                                       else 20.0)
        val = base + DAYLIGHT_LUX * min(1.0, daylight[i] / BIN_MIN)
        if not day_has_daylight.get(t.date().isoformat()):
            val += min(STEP_LUX_CAP, STEP_LUX_PER_100 * steps[i] / 100.0)
        lux.append(round(val, 1))
    if len(sleep_days) < MIN_DAYS - 1:
        return None
    return {"start": start, "lux": lux, "asleep": asleep, "days_with_sleep": len(sleep_days),
            "days_with_daylight": len(day_has_daylight)}


def _clock(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def _min_of_day(dt: datetime) -> float:
    return dt.hour * 60.0 + dt.minute


def run(conn, nights, now: Optional[datetime] = None, sidecar=None) -> Optional[dict]:
    """Run the model now and store the result. Returns the stored row as a dict, or None."""
    now = now or datetime.now()
    light = build_light(conn, nights, now)
    if light is None:
        return None
    if sidecar is None:
        from sleepctl.ml import oss_sidecar as sidecar
    start: datetime = light["start"]
    hours = [i * BIN_MIN / 60.0 for i in range(len(light["lux"]))]
    out = sidecar.circadian_phase(hours, light["lux"], start_clock_h=0.0)
    if not out:
        return None
    burn_in = 3 * 24.0              # the first days only entrain the model's starting state
    cbt = [start + timedelta(hours=h) for h in out.get("cbtmin_h") or [] if h >= burn_in]
    dlmo = [start + timedelta(hours=h) for h in out.get("dlmo_h") or [] if h >= burn_in]
    if not cbt:
        return None
    # Personal gap: when this sleeper actually woke after each modelled CBTmin.
    gaps = []
    for n in nights or []:
        w = getattr(n, "wake_time", None)
        if w is None:
            continue
        w = w.replace(tzinfo=None)
        prior = [c for c in cbt if timedelta(0) < w - c < timedelta(hours=8)]
        if prior:
            g = (w - prior[-1]).total_seconds() / 3600.0
            if GAP_RANGE_H[0] <= g <= GAP_RANGE_H[1]:
                gaps.append(g)
    gap = statistics.median(gaps) if len(gaps) >= MIN_WAKES else None
    nxt = cbt[-1]
    while nxt < now - timedelta(hours=6):
        nxt += timedelta(hours=24)
    natural = (nxt + timedelta(hours=gap)) if gap is not None else None
    row = {
        "day": now.date().isoformat(), "computed": now.replace(microsecond=0).isoformat(),
        "model": out.get("model") or "Hannay19TP",
        "cbtmin_clock": _clock(cbt[-1]), "dlmo_clock": _clock(dlmo[-1]) if dlmo else None,
        "natural_wake_clock": _clock(natural) if natural else None,
        "gap_h": round(gap, 2) if gap is not None else None,
        "n_days": light["days_with_sleep"],
        "detail": {"cbtmin": [c.isoformat(timespec="minutes") for c in cbt[-10:]],
                   "dlmo": [d.isoformat(timespec="minutes") for d in dlmo[-10:]],
                   "n_gaps": len(gaps), "days_with_daylight": light["days_with_daylight"]},
    }
    ensure_schema(conn)
    conn.execute("INSERT OR REPLACE INTO circadian_model (day, computed, model, cbtmin_clock, "
                 "dlmo_clock, natural_wake_clock, gap_h, n_days, detail) VALUES (?,?,?,?,?,?,?,?,?)",
                 (row["day"], row["computed"], row["model"], row["cbtmin_clock"],
                  row["dlmo_clock"], row["natural_wake_clock"], row["gap_h"], row["n_days"],
                  json.dumps(row["detail"])))
    conn.commit()
    return row


def latest(conn, now: Optional[datetime] = None, fresh_h: float = FRESH_H) -> Optional[dict]:
    """The newest stored run, if it is at most ``fresh_h`` hours old."""
    try:
        ensure_schema(conn)
        r = conn.execute("SELECT day, computed, model, cbtmin_clock, dlmo_clock, "
                         "natural_wake_clock, gap_h, n_days, detail FROM circadian_model "
                         "ORDER BY computed DESC LIMIT 1").fetchone()
    except Exception:
        return None
    if r is None:
        return None
    keys = ("day", "computed", "model", "cbtmin_clock", "dlmo_clock", "natural_wake_clock",
            "gap_h", "n_days", "detail")
    row = dict(zip(keys, tuple(r)))
    try:
        age_h = ((now or datetime.now()) - datetime.fromisoformat(row["computed"])).total_seconds() / 3600.0
    except Exception:
        return None
    if age_h > fresh_h:
        return None
    try:
        row["detail"] = json.loads(row["detail"] or "{}")
    except Exception:
        row["detail"] = {}
    return row


def natural_wake_min_of_day(conn, now: Optional[datetime] = None) -> Optional[float]:
    row = latest(conn, now)
    clk = (row or {}).get("natural_wake_clock")
    if not clk:
        return None
    hh, mm = (int(x) for x in clk.split(":"))
    m = hh * 60.0 + mm
    return m if 3 * 60 <= m < 13 * 60 else None


_refreshing = threading.Lock()


def refresh_in_background(open_conn, nights, min_age_h: float = 20.0) -> bool:
    """Run the model on its own thread (the subprocess takes a few seconds) when the stored run
    is older than ``min_age_h``. ``open_conn()`` returns a NEW connection for that thread.
    Returns True when a run was started."""
    if not _refreshing.acquire(blocking=False):
        return False
    try:
        conn = open_conn()
        try:
            if latest(conn, fresh_h=min_age_h) is not None:
                _refreshing.release()
                return False
        finally:
            conn.close()
    except Exception:
        _refreshing.release()
        return False

    def _go():
        try:
            c = open_conn()
            try:
                run(c, nights)
            finally:
                c.close()
        except Exception:
            pass
        finally:
            _refreshing.release()

    threading.Thread(target=_go, name="circadian-model", daemon=True).start()
    return True


__all__ = ["build_light", "run", "latest", "natural_wake_min_of_day", "refresh_in_background"]
