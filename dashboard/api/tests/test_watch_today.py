from datetime import datetime, timedelta, timezone

from app import services
from app.db import get_repo


def test_watch_today_shape(auth_client):
    r = auth_client.get("/watch/today")
    assert r.status_code == 200, r.text
    d = r.json()
    for k in ("generated", "caffeine_mg", "daylight_min", "daylight_goal_min", "drinks"):
        assert k in d


def test_caffeine_cutoff_and_today_totals():
    repo = get_repo()
    now = datetime(2026, 12, 14, 15, 0)
    try:
        repo.conn.execute("DELETE FROM apple_health WHERE metric IN ('dietary_caffeine','time_in_daylight')")
        for h, mg in ((8, 95), (13, 63)):
            ts = now.replace(hour=h).astimezone().astimezone(timezone.utc).isoformat()
            repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                              "VALUES (?, 'dietary_caffeine', ?, '{}', '')", (ts, mg))
        y = (now - timedelta(days=1)).replace(hour=9).astimezone().astimezone(timezone.utc).isoformat()
        repo.conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                          "VALUES (?, 'dietary_caffeine', 200, '{}', '')", (y,))
        repo.conn.commit()
        late = services.watch_today(repo, {"tonight": {"in_bed_by": "00:30"}}, now=now)
        early = services.watch_today(repo, {"tonight": {"in_bed_by": "21:30"}}, now=now)
        assert late["caffeine_mg"] == 158 and late["caffeine_last"] == "13:00"   # not yesterday's
        assert late["caffeine_cutoff"] == "14:00"        # never later than 2 pm
        assert early["caffeine_cutoff"] == "13:30"       # 8 h before a 21:30 bedtime
    finally:
        repo.conn.execute("DELETE FROM apple_health WHERE metric = 'dietary_caffeine'")
        repo.conn.commit()
        repo.close()


def test_alarm_off_endpoint_queues_the_command(auth_client):
    r = auth_client.post("/tonight/alarm-off")
    assert r.status_code == 200, r.text
    repo = get_repo()
    try:
        row = repo.conn.execute("SELECT type FROM commands ORDER BY id DESC LIMIT 1").fetchone()
        assert row[0] == "alarm_off"
    finally:
        repo.close()
