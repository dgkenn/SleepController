"""Which app catches awakenings we know happened. Synthetic nights."""
from __future__ import annotations

import json
import random
from datetime import datetime

import pytest

from sleepctl.learning import rater_strengths as rs, wearable_consensus as wc
from sleepctl.ml import personal_stager as ps
from sleepctl.storage.repository import Repository


@pytest.fixture()
def conn(tmp_path):
    c = Repository(str(tmp_path / "r.db")).conn
    wc.ensure_schema(c)
    return c


def fill(conn, *, eight_catches=0.8, eight_always=False, nights=6, wakes=4, seed=3):
    """Apple catches a quarter of the known awakenings; Eight Sleep ``eight_catches`` of them."""
    rnd = random.Random(seed)
    for j in range(nights):
        t0 = datetime(2026, 11, 1 + j, 23, 0).timestamp()
        at = {120 + 180 * k + rnd.randint(0, 40) for k in range(wakes)}
        apple = {k for k in at if rnd.random() < 0.25}
        eight = {k for k in at if rnd.random() < eight_catches}
        for i in range(900):
            near = lambda s: any(0 <= i - k < 6 for k in s)
            conn.execute("INSERT INTO consensus_hypnogram (night_date, epoch_unix, epoch_ts, epoch_s, "
                         "stage, confidence, apple, eightsleep, autosleep) VALUES (?,?,?,30,?,?,?,?,?)",
                         (f"2026-11-{1 + j:02d}", t0 + 30 * i, "x", "awake" if near(apple) else "light", 0.9,
                          "awake" if near(apple) else "light",
                          "awake" if near(eight) or (eight_always and i % 8 == 0) else "deep",
                          "awake" if near(apple) else "light"))
        for k in at:
            conn.execute("INSERT INTO events (ts, severity, code, message, data) VALUES (?,?,?,?,?)",
                         (datetime.fromtimestamp(t0 + 30 * k + 40).isoformat(), "info", "marker_vs_stage", "",
                          json.dumps({"kind": "manual_change", "declared_awake": True})))
    conn.commit()


def test_an_app_that_catches_what_apple_misses_helps_label_awake(conn):
    fill(conn)
    before = ps.reference_labels(conn)
    rep = rs.run(conn)
    assert rep["known"] == 24 and rep["helper"] == "eightsleep", rep
    r = rep["raters"]
    assert r["eightsleep"]["caught_share"] > r["apple"]["caught_share"]
    assert r["autosleep"]["caught_of_missed"] == 0            # a copy of Apple adds nothing
    after = ps.reference_labels(conn)
    gained = [t for t in after if after[t] != before[t]]
    assert gained and all(after[t] == "awake" for t in gained)
    assert "deep" not in after.values()                       # only its awake is taken


def test_an_app_that_says_awake_all_night_earns_nothing(conn):
    fill(conn, eight_catches=0.0, eight_always=True)
    rep = rs.run(conn)
    assert rep["raters"]["eightsleep"]["caught_share"] == 1.0
    assert rep["helper"] is None and rs.helper(conn) is None


def test_too_little_to_go_on(conn):
    assert rs.run(conn)["helper"] is None
    fill(conn, nights=1, wakes=3)
    assert rs.run(conn)["helper"] is None
