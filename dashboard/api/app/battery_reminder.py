"""The evening Watch-battery reminder (docs/NO_WATCH.md).

About two hours before the usual bedtime, one push when the Watch will not last the night:
its last battery reading and how old it is, a measured drain rate when there is one, and the
hours until wake. One line says what to do. Called once a minute from the API's background
loop (``main._health_watchdog_loop``); never raises.

Figures. ``WEARABLE_FULL_RUNTIME_H`` (services) was MEASURED on the Polar armband and is not
used here. The Watch has its own two defaults below. They are estimates until the Watch's own
readings replace them (they are kept per source: ``wearable_battery:apple_watch`` and its
history): an Apple Watch Ultra lasts about 36 h on a normal day (Apple's figure), and the
overnight workout session costs roughly 10-15% a night (docs/NIGHT_SENSORS.md, Limits).

Rules: once an evening; not while a session runs; not when the notification switch
(``watch_battery``, Bed & alarm) is off; not in quiet hours (and it is not held for the
morning, a charge reminder is no use then); quiet when the bedtime is unknown, when the Watch
has never reported or has been silent for a week (it is not in use); an old reading (> 12 h)
is said to be old, and only sent when what we last knew was low enough that the night is in
doubt.
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime, timedelta, timezone
from typing import Optional

#: Percent of battery per hour, awake and wearing it normally (36 h from full, Apple's figure).
WATCH_DAY_DRAIN_PCT_H = 2.8
#: Percent per hour while the overnight workout session streams (docs: ~10-15% a night).
WATCH_NIGHT_DRAIN_PCT_H = 1.9
#: What should still be left at wake time.
RESERVE_PCT = 15.0
#: An old reading is sent on only when the projection is this much under the reserve too.
OLD_UNCERTAINTY_PCT = 15.0
OLD_READING_H = 12.0
ABANDONED_H = 7 * 24.0
LEAD_MIN = 120                  # reminder window opens this long before the usual bedtime
WINDOW_MIN = 75                 # ... and stays open this long
DEFAULT_SLEEP_H = 8.0
MEASURED_RATE_BOUNDS = (0.8, 8.0)

SENT_KV = "battery_reminder_sent"
BATTERY_KEY = "wearable_battery:apple_watch"
HISTORY_KEY = "wearable_battery_history:apple_watch"
TAG = "sleepctl-watch-battery"


def _kv(repo, key):
    try:
        row = repo.conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except Exception:
        return None


def _put(repo, key, value) -> None:
    repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, json.dumps(value)))
    repo.conn.commit()


def _local(ts: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(str(ts))
        if d.tzinfo is not None:
            d = d.astimezone().replace(tzinfo=None)
        return d
    except Exception:
        return None


# ------------------------------------------------------------------ the readings
def watch_battery(repo, now: Optional[datetime] = None) -> dict:
    """``{"pct", "ts", "age_h"}`` of the Watch's last report (empty when it never reported)."""
    d = _kv(repo, BATTERY_KEY) or {}
    pct = d.get("pct")
    if not isinstance(pct, (int, float)):
        return {}
    at = _local(d.get("ts"))
    now = now or datetime.now()
    age = None if at is None else max(0.0, (now - at).total_seconds() / 3600.0)
    return {"pct": float(pct), "ts": d.get("ts"), "age_h": age, "at": at}


def measured_rate(repo) -> Optional[float]:
    """Percent per hour from the Watch's own readings: a median of the last few DECLINES that
    span an hour or more (a rise is a charge and is skipped). None without any."""
    hist = _kv(repo, HISTORY_KEY) or []
    rates = []
    for a, b in zip(hist, hist[1:]):
        try:
            drop = float(a["pct"]) - float(b["pct"])
            hrs = (_local(b["ts"]) - _local(a["ts"])).total_seconds() / 3600.0
        except Exception:
            continue
        if drop > 0 and 1.0 <= hrs <= 30.0:
            r = drop / hrs
            if MEASURED_RATE_BOUNDS[0] <= r <= MEASURED_RATE_BOUNDS[1]:
                rates.append(r)
    if not rates:
        return None
    return float(statistics.median(rates[-6:]))


def project(pct: float, age_h: float, hours_to_bed: float, sleep_h: float,
            day_rate: Optional[float]) -> dict:
    """Where the Watch should be at wake time. ``day_rate`` is the measured rate (or None for
    the Watch's default); the night uses the larger of it and the overnight default."""
    day = day_rate if day_rate else WATCH_DAY_DRAIN_PCT_H
    night = max(day_rate or 0.0, WATCH_NIGHT_DRAIN_PCT_H)
    now_pct = max(0.0, pct - max(age_h or 0.0, 0.0) * day)
    at_wake = now_pct - max(hours_to_bed, 0.0) * day - sleep_h * night
    return {"now_pct": now_pct, "at_wake_pct": at_wake, "rate_measured": day_rate,
            "day_rate": day, "night_rate": night}


# ------------------------------------------------------------------ the rule
def _wake_clock(repo) -> Optional[tuple]:
    """Tonight's required wake time as (hour, minute), or None."""
    try:
        from app import services
        iso = (services.schedule_brief(repo) or {}).get("required_wake_time")
        if not iso:
            return None
        d = _local(iso) or datetime.fromisoformat(str(iso))
        return d.hour, d.minute
    except Exception:
        return None


def _ago(age_h: float) -> str:
    if age_h < 1.0:
        return f"{max(1, int(round(age_h * 60)))} min ago"
    return f"{int(round(age_h))} h ago"


def _since(at: datetime, now: datetime) -> str:
    days = (now.date() - at.date()).days
    if days <= 0:
        return "this morning" if at.hour < 12 else "earlier today"
    if days == 1:
        return "yesterday"
    return at.strftime("%A")


def _window(now: datetime, onset_min: int):
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_min = (onset_min - LEAD_MIN) % 1440
    for back in (0, 1):
        day = midnight - timedelta(days=back)
        start = day + timedelta(minutes=start_min)
        if start <= now < start + timedelta(minutes=WINDOW_MIN):
            bed = start + timedelta(minutes=LEAD_MIN)
            return day.date().isoformat(), bed
    return None, None


def due(repo, now: Optional[datetime] = None) -> Optional[dict]:
    """``{"key", "title", "body", "facts"}`` when the reminder is due now, else None."""
    from app import notification_prefs, services
    now = now or datetime.now()
    try:
        if not notification_prefs.enabled(repo, "watch_battery"):
            return None
        if services._in_session(repo):
            return None
        onset = services._usual_onset_min(repo)
        if onset is None:
            return None
        key, bed = _window(now, int(onset))
        if key is None or (_kv(repo, SENT_KV) or {}).get("key") == key:
            return None
        b = watch_battery(repo, now)
        if not b or b.get("age_h") is None or b["age_h"] > ABANDONED_H:
            return None
        wake = _wake_clock(repo)
        if wake is None:
            wake_dt = bed + timedelta(hours=DEFAULT_SLEEP_H)
        else:
            wake_dt = bed.replace(hour=wake[0], minute=wake[1])
            while wake_dt <= bed + timedelta(hours=3):
                wake_dt += timedelta(days=1)
        hours_to_bed = max(0.0, (bed - now).total_seconds() / 3600.0)
        sleep_h = max(3.0, (wake_dt - bed).total_seconds() / 3600.0)
        rate = measured_rate(repo)
        p = project(b["pct"], b["age_h"], hours_to_bed, sleep_h, rate)
        old = b["age_h"] > OLD_READING_H
        threshold = RESERVE_PCT + (OLD_UNCERTAINTY_PCT if old else 0.0)
        if p["at_wake_pct"] >= threshold:
            return None
        wake_txt = f"{wake_dt.hour:02d}:{wake_dt.minute:02d}"
        pct = int(round(b["pct"]))
        if old:
            body = (f"I haven't heard from your Watch since {_since(b['at'], now)} (it was at "
                    f"{pct}% then), so I can't tell how much it has now. It may not last until "
                    f"{wake_txt}. Put it on its charger now.")
        else:
            rate_txt = (f", dropping about {int(round(rate))}% an hour" if rate else "")
            hrs = int(round(hours_to_bed + sleep_h))
            body = (f"Your Watch was at {pct}% {_ago(b['age_h'])}{rate_txt}. It likely won't "
                    f"last until {wake_txt} ({hrs} h away). Put it on its charger now.")
        return {"key": key, "title": "Charge your Watch before bed", "body": body,
                "facts": {"pct": pct, "age_h": round(b["age_h"], 1), "old": old,
                          "measured_rate": rate, "at_wake_pct": round(p["at_wake_pct"], 1),
                          "wake": wake_txt}}
    except Exception:
        return None


def tick(repo, now: Optional[datetime] = None) -> Optional[dict]:
    """Send the reminder if it is due. Returns what was sent (or None). Never raises."""
    now = now or datetime.now()
    try:
        d = due(repo, now)
        if d is None:
            return None
        from app import notification_prefs, services
        try:
            st = notification_prefs._stored(repo)
            if notification_prefs.in_quiet(st["quiet"], now):
                return None          # not held for the morning; the window may still be open
        except Exception:
            pass
        _put(repo, SENT_KV, {"key": d["key"], "at": now.isoformat(timespec="seconds")})
        services._phone_push(repo, d["title"], d["body"], tag=TAG, level="active")
        try:
            repo.log_event("wellness", "info", "watch_battery_reminder", d["body"][:200],
                           d["facts"])
        except Exception:
            pass
        return d
    except Exception:
        return None
