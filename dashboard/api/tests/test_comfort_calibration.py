"""Tonight's comfort comes from what the sleeper chose (comfort_revealed), not a summer sweep."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from sleepctl.learning import comfort_revealed as cr
from test_live_daemon import _daemon


def test_last_nights_manual_choice_recentres_tonights_neutral_and_band():
    d, client, repo = _daemon()
    conn = repo.conn
    conn.execute("DELETE FROM settings_kv WHERE key = ?", (cr.KV_KEY,))
    y = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    start, end = y.replace(hour=23), (y + timedelta(days=1)).replace(hour=5, minute=30)
    t, ids = start, []
    while t < end:
        cur = conn.execute(
            "INSERT INTO state_history (ts, state, mode, target_temp_f, extra) VALUES (?,?,?,?,?)",
            (t.isoformat(), "maintenance", "manual", 76.5,
             json.dumps({"manual_target_f": 76.5, "power_on": True})))
        ids.append(cur.lastrowid)
        t += timedelta(minutes=1)
    conn.commit()
    try:
        ctl = d.cycle.controller
        d._attach_profiles(ctl)
        rev = d._comfort_revealed
        assert rev and rev["neutral_f"] >= 76.0
        assert abs(ctl.thermal.profile.neutral_f - rev["neutral_f"]) < 1e-6
        band = ctl.comfort_profile
        assert band["warm_edge_f"] >= rev["neutral_f"] + 3.0
        assert band["cool_edge_f"] == round(rev["neutral_f"] - 2.0, 2)
    finally:
        conn.execute(f"DELETE FROM state_history WHERE id IN ({','.join('?' * len(ids))})", ids)
        conn.execute("DELETE FROM settings_kv WHERE key = ?", (cr.KV_KEY,))
        conn.commit()
