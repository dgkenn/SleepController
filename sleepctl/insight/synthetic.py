"""Fully SYNTHETIC nights for the insight-spine tests (engine and API). No real data.

``fill(conn, today, nights, ...)`` writes, for each of the ``nights`` nights before ``today``:
an Apple-staged reference night (``night_reference``), the controller's rollup with a bedtime
and a time to fall asleep (``nightly_summaries``), a morning check-in (``context``: the alcohol
chip and a "rested" rating) and a little day data in ``apple_health``.

* ``alcohol`` = "random" (about a third of the nights, seeded), "alternate" (every other
  night) or "none";
* ``effect`` = what an alcohol night costs: ``{"deep": minutes of deep sleep lost,
  "waso": minutes awake added, "wakes": awakenings added, "rested": rating points lost}``;
* ``noise`` = False makes every outcome a fixed 4-night pattern that is IDENTICAL on drinking
  and sober nights under ``alcohol="alternate"`` (with ``nights`` a multiple of 4): the
  textbook "no effect for you" dataset.

Daylight alternates 40 / 60 minutes night by night, so with ``noise=False`` and
``alcohol="none"`` it is a second textbook "no effect" factor.

``tables(conn)`` creates what the engine's own schema leaves to the API (``apple_health``,
``settings_kv``, ...), so a bare ``storage.schema.connect(":memory:")`` works.
"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone
from typing import Optional

EXTRA_TABLES = """
CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT);
"""


def tables(conn) -> None:
    from sleepctl.biomarkers import synthetic as bio
    from sleepctl.learning import recovery
    conn.executescript(bio.DASHBOARD_TABLES)
    conn.executescript(EXTRA_TABLES)
    recovery.ensure_schema(conn)
    conn.commit()


def fill(conn, today: date, nights: int = 60, seed: int = 0, alcohol: str = "random",
         effect: Optional[dict] = None, noise: bool = True, rated: bool = True) -> None:
    tables(conn)
    rnd = random.Random(seed)
    eff = {"deep": 0.0, "waso": 0.0, "wakes": 0.0, "rested": 0.0, **(effect or {})}
    for k in range(nights):
        d = today - timedelta(days=nights - k)
        nd = d.isoformat()
        drank = {"random": rnd.random() < 0.35, "alternate": k % 2 == 1,
                 "none": False}[alcohol]
        step = (k // 2) % 2                      # the fixed pattern: same on both alternating arms
        g = (lambda mu, sd: rnd.gauss(mu, sd)) if noise else (lambda mu, sd: mu + sd * (step - 0.5))
        deep = g(95, 10) - (eff["deep"] if drank else 0.0)
        waso = max(0.0, g(22, 6) + (eff["waso"] if drank else 0.0))
        wakes = max(0, int(round(g(2.0, 0.8) + (eff["wakes"] if drank else 0.0))))
        total = g(440, 20)
        rested = max(0.0, min(10.0, g(7.0, 1.0) - (eff["rested"] if drank else 0.0)))
        conn.execute(
            "INSERT OR REPLACE INTO night_reference (date, deep_min, rem_min, light_min, "
            "total_sleep_min, sleep_efficiency, waso_min, wake_events, hr_min, hrv_mean, "
            "resp_mean, recovery_score, source, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (nd, deep, g(100, 10), 230.0, total, total / (total + waso + 15.0), waso, wakes,
             g(52, 2), g(55, 6), g(14, 0.4), g(60, 8), "apple", ""))
        conn.execute("INSERT OR REPLACE INTO nightly_summaries (date, bedtime, "
                     "sleep_onset_latency_min) VALUES (?,?,?)",
                     (nd, f"{nd}T23:{10 + 5 * step:02d}:00", g(15, 4)))
        conn.execute("INSERT OR REPLACE INTO context (date, alcohol, caffeine, stress, "
                     "subjective_quality) VALUES (?,?,?,?,?)",
                     (nd, int(drank), 0, 3.0, rested if rated else None))
        noon = datetime(d.year, d.month, d.day, 12).astimezone(timezone.utc)
        conn.execute("INSERT OR REPLACE INTO apple_health (ts, metric, value, extra, received) "
                     "VALUES (?,?,?,?,?)", (noon.isoformat(), "time_in_daylight",
                                            40.0 + 20.0 * (k % 2), "{}", "synthetic"))
    conn.commit()


__all__ = ["fill", "tables"]
