"""The Pod's own stages: parsed from trends, stored once, and counted as a gated rater."""

import sqlite3

from sleepctl.adapters.eightsleep_direct import session_segments
from sleepctl.learning import wearable_consensus as wc

DAYS = [{"day": "2026-12-01", "sessions": [{
    "ts": "2026-12-01T04:00:00Z",
    "stages": [{"stage": "awake", "duration": 600}, {"stage": "light", "duration": 1800},
               {"stage": "out", "duration": 300}, {"stage": "deep", "duration": 1200},
               {"stage": "rem", "duration": 900}]}]}]


def test_segments_are_consecutive_and_drop_out_of_bed():
    segs = session_segments(DAYS)
    assert [g["stage"] for g in segs] == ["awake", "light", "deep", "rem"]
    assert segs[0]["start"].startswith("2026-12-01T04:00:00")
    assert segs[1]["end"].startswith("2026-12-01T04:40:00")
    assert segs[2]["start"].startswith("2026-12-01T04:45:00")      # after 5 min out of bed


def test_stored_once_and_read_as_the_eightsleep_rater():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT, "
                 "received TEXT)")
    segs = session_segments(DAYS)
    assert wc.store_pod_hypnogram(conn, segs) == 4
    assert wc.store_pod_hypnogram(conn, segs) == 0
    from datetime import datetime
    lo = datetime.fromisoformat("2026-12-01T04:00:00+00:00").timestamp()
    got = wc._segments(conn, lo, lo + 3 * 3600)
    assert [c for _, _, c in got["eightsleep"]] == ["awake", "light", "deep", "rem"]
    assert got["apple"] == []


def test_the_pod_must_earn_its_vote():
    assert "eightsleep" in wc.GATED and "eightsleep" in wc.REFERENCES
    assert wc.source_kind("Eight Sleep") == "eightsleep"
    assert wc.source_kind("Apple Watch") == "apple"


def test_a_restaged_night_replaces_the_stale_stages():
    """Regression: Eight Sleep re-stages a night it is still processing; INSERT OR IGNORE kept
    both versions and the consensus rater read the stale one."""
    from datetime import datetime, timezone

    def day(stages):
        return [{"day": "2026-11-21", "sessions": [{"ts": "2026-11-21T04:00:00Z", "stages": [
            {"stage": s, "duration": d} for s, d in stages]}]}]
    other = [{"day": "2026-11-23", "sessions": [{"ts": "2026-11-23T04:00:00Z",
                                                  "stages": [{"stage": "deep", "duration": 900}]}]}]
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT, "
                 "received TEXT)")
    assert wc.store_pod_hypnogram(conn, session_segments(other)) == 1
    assert wc.store_pod_hypnogram(conn, session_segments(
        day([("light", 3600), ("deep", 1800)]))) == 2
    final = session_segments(day([("light", 3600), ("light", 1800), ("rem", 1800)]))
    assert wc.store_pod_hypnogram(conn, final) == 2          # the first light hour is unchanged
    assert wc.store_pod_hypnogram(conn, final) == 0          # re-read unchanged: nothing new
    rows = conn.execute("SELECT start, stage FROM pod_sleep WHERE start LIKE '2026-11-21%' "
                        "ORDER BY start").fetchall()
    assert [st for _, st in rows] == ["light", "light", "rem"]
    t = datetime(2026, 11, 21, 5, 15, tzinfo=timezone.utc).timestamp()
    segs = wc._segments(conn, t - 7200, t + 7200)["eightsleep"]
    assert wc._label_at(segs, t) == "light"
    # another night is never touched by this one's re-stage
    assert conn.execute("SELECT COUNT(*) FROM pod_sleep WHERE start LIKE '2026-11-23%'"
                        ).fetchone()[0] == 1
