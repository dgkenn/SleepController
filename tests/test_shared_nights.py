"""Nights with a second person in the bed stay out of the stager's training."""
import json

import pytest

from sleepctl.learning import shared_nights as sn, wearable_consensus as wc
from sleepctl.ml import personal_stager as ps
from sleepctl.storage.repository import Repository


@pytest.fixture()
def conn(tmp_path):
    c = Repository(str(tmp_path / "s.db")).conn
    wc.ensure_schema(c)
    return c


def test_a_marked_night_teaches_nothing_until_unmarked(conn):
    for nd, t0 in (("2026-11-01", 0.0), ("2026-11-02", 86400.0)):
        for i in range(150):
            conn.execute("INSERT INTO consensus_hypnogram (night_date, epoch_unix, epoch_ts, epoch_s, stage, "
                         "confidence, apple) VALUES (?,?,'x',30,'light',0.9,'light')", (nd, t0 + 30.0 * i))
    conn.commit()
    assert len(ps.reference_labels(conn)) == 300 and len(wc.consensus_nights(conn)) == 2
    assert sn.mark(conn, "2026-11-01", True) == {"date": "2026-11-01", "shared": True, "why": "you"}
    assert min(ps.reference_labels(conn)) == 86400.0
    assert wc.consensus_nights(conn) == ["2026-11-02"] and wc.consensus_epochs(conn, "2026-11-01") == []
    sn.mark(conn, "2026-11-01", False)
    assert len(ps.reference_labels(conn)) == 300 and sn.nights(conn) == set()


def test_the_other_side_counts_after_an_hour_and_your_word_wins(conn):
    for _ in range(5):
        sn.note_side(conn, "2026-11-01", 10)
    assert not sn.nights(conn)
    sn.note_side(conn, "2026-11-01", 10)
    assert sn.view(conn, "2026-11-01")["why"] == "side"
    sn.mark(conn, "2026-11-01", False)
    assert sn.nights(conn) == set()


def test_a_bad_date_or_record_is_harmless(conn):
    with pytest.raises(ValueError):
        sn.mark(conn, "yesterday", True)
    sn.mark(conn, "2026-11-01", True)
    for bad in ("[]", "not json", '{"2026-11-01": 3}'):
        conn.execute("INSERT OR REPLACE INTO settings_kv (key, value) VALUES (?, ?)", (sn.KV_KEY, bad))
        assert sn.nights(conn) == set()


def test_it_is_never_in_what_is_published(conn):
    sn.mark(conn, "2026-11-01", True)
    assert "shared" not in json.dumps(wc.snapshot(conn)) + json.dumps(ps.status(conn, detail=True))
