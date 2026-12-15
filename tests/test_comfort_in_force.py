"""The comfort band in force (sleepctl.learning.comfort_in_force) is what the controller steers
by, persisted so the health check and snapshot judge nights against it rather than against the
stored sweep. Synthetic numbers only."""
from __future__ import annotations

import sqlite3

from sleepctl.learning import comfort_in_force as cif


class _Repo:
    def __init__(self, stored=None, kv=True):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE comfort_profile (id INTEGER PRIMARY KEY, neutral_f REAL,"
                          " cool_edge_f REAL, warm_edge_f REAL, source TEXT)")
        if kv:
            self.conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
        if stored:
            self.conn.execute("INSERT INTO comfort_profile VALUES (1,?,?,?,?)", stored)


SWEEP = (60.0, 58.0, 60.5, "sweep")
CHOSEN = {"cool_edge_f": 75.0, "neutral_f": 77.0, "warm_edge_f": 80.5,
          "source": "revealed_choices", "revealed": True, "anchor_offset_f": 1.0}


def test_a_recorded_band_is_what_is_in_force_not_the_stored_sweep():
    r = _Repo(SWEEP)
    rec = cif.record(r.conn, CHOSEN, base={"neutral_f": 60.0, "cool_edge_f": 58.0,
                                          "warm_edge_f": 60.5, "source": "sweep"})
    assert rec and rec["user_chosen"] is True
    b = cif.band_in_force(r)
    assert (b["cool_edge_f"], b["neutral_f"], b["warm_edge_f"]) == (75.0, 77.0, 80.5)
    assert b["source"] == "revealed_choices" and b["recorded"] is True
    assert b["base"]["warm_edge_f"] == 60.5
    # the sweep row is the INPUT and is never overwritten by the output
    assert r.conn.execute("SELECT warm_edge_f FROM comfort_profile").fetchone()[0] == 60.5


def test_a_band_not_set_from_choices_is_not_user_chosen():
    r = _Repo(SWEEP)
    cif.record(r.conn, {"cool_edge_f": 59.0, "neutral_f": 61.0, "warm_edge_f": 61.5,
                        "source": "sweep"})
    assert cif.band_in_force(r)["user_chosen"] is False


def test_an_incomplete_band_is_not_recorded_and_keeps_the_earlier_record():
    r = _Repo(SWEEP)
    cif.record(r.conn, CHOSEN)
    assert cif.record(r.conn, {"neutral_f": 70.0}) is None
    assert cif.band_in_force(r)["neutral_f"] == 77.0


def test_without_a_record_the_stored_band_moved_by_the_anchor_is_used():
    b = cif.band_in_force(_Repo(SWEEP))
    assert b["recorded"] is False and b["user_chosen"] is False
    off = b.get("anchor_offset_f", 0.0)
    assert b["warm_edge_f"] == round(60.5 + off, 2) and b["source"] == "sweep"


def test_no_settings_table_and_no_band_are_both_handled():
    assert cif.band_in_force(_Repo(SWEEP, kv=False))["recorded"] is False
    assert cif.band_in_force(_Repo(None)) is None
    assert cif.band_in_force(_Repo((60.0, 58.0, None, "x"))) is None
    assert cif.record(_Repo(None, kv=False).conn, CHOSEN) is None
