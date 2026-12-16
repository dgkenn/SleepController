"""Regression tests: one rested scale, check-ins that clear and land on the right night, and
ingest paths that keep non-finite, implausible, reversed or path-bearing data out."""
import json
import math
import os
import zipfile

import pytest

from app import apple_export, apple_health, services, wake_review


@pytest.fixture()
def repo(tmp_path):
    from sleepctl.storage.repository import Repository
    from app import db as app_db
    r = Repository(str(tmp_path / "integrity.db"), check_same_thread=False)
    r.conn.executescript(app_db._DASHBOARD_DDL)
    return r


@pytest.fixture()
def conn(tmp_path):
    from app import db as app_db
    c = app_db.connect(str(tmp_path / "ingest.db"))
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _no_consensus(monkeypatch):
    monkeypatch.setattr(apple_health, "kick_consensus", lambda force=False: "disabled")
    monkeypatch.setattr(apple_export, "kick_consensus", lambda force=False: "disabled")


# ------------------------------------------------------------------ 1. one rested scale
def test_wake_review_rested_is_stored_on_the_check_in_scale(repo):
    from sleepctl.learning import felt
    wake_review.save_review(repo, {"night_date": "2026-11-28", "rested": 5})
    services.submit_checkin(repo, {"date": "2026-11-29", "rested": 6})
    got = felt.ratings(repo.conn)
    assert got["2026-11-28"]["rested"] == 10.0          # 5/5, fully rested
    assert got["2026-11-29"]["rested"] == 6.0           # a check-in is already 0..10
    wake_review.save_review(repo, {"night_date": "2026-11-30", "rested": 1})
    assert repo.get_context("2026-11-30").subjective_quality == 0.0
    # the review's own table keeps the answer as given
    assert wake_review.get_review(repo, "2026-11-28")["rested"] == 5


def test_legacy_review_ratings_are_rescaled_once(repo):
    """Reviews saved before the fix wrote 1..5 into the 0..10 column: repaired once."""
    from sleepctl.learning import felt
    from sleepctl.models import ContextRecord
    repo.conn.execute("INSERT INTO wake_review (night_date, ts, rested) VALUES (?,?,?)",
                      ("2026-11-01", "2026-11-02T07:00:00", 4))
    repo.save_context(ContextRecord(date="2026-11-01", subjective_quality=4.0))   # legacy write
    repo.save_context(ContextRecord(date="2026-11-02", subjective_quality=4.0))   # a check-in
    repo.conn.commit()
    assert felt.ratings(repo.conn)["2026-11-01"]["rested"] == 7.5
    assert felt.ratings(repo.conn)["2026-11-02"]["rested"] == 4.0
    assert felt.fix_legacy_review_scale(repo.conn) == 0           # once only
    assert repo.get_context("2026-11-01").subjective_quality == 7.5


# --------------------------------------------------- 2. check-in factors are the whole set
def test_check_in_factors_can_be_unticked(repo):
    date = "2026-11-20"
    services.submit_checkin(repo, {"date": date, "rested": 4, "factors": {
        "caffeine": True, "alcohol": True, "late_work": True, "illness": True, "travel": True,
        "stress": True}})
    ctx = repo.get_context(date)
    assert ctx.alcohol and ctx.late_night_work and ctx.stress == 8.0
    # re-submitted with only caffeine ticked: every other chip is now a "no"
    services.submit_checkin(repo, {"date": date, "rested": 5, "factors": {"caffeine": True}})
    ctx = repo.get_context(date)
    assert ctx.caffeine is True
    assert (ctx.alcohol, ctx.late_night_work, ctx.illness, ctx.travel) == (False,) * 4
    assert ctx.stress == 0.0
    # no factors at all (an older client): the chips are left as they were
    services.submit_checkin(repo, {"date": date, "rested": 6})
    assert repo.get_context(date).caffeine is True


# ------------------------------------------------ 3. the check-in lands on last night
def _session(repo, night, n=30, state="maintain"):
    repo.conn.executemany(
        "INSERT INTO raw_samples (ts, night_date, stage, controller_state) VALUES (?,?,?,?)",
        [(f"{night}T23:{i:02d}:00", night, "light", state) for i in range(n)])
    repo.conn.commit()


def test_check_in_goes_to_the_recorded_night_before_close_out(repo):
    from sleepctl.models import NightSummary
    repo.save_night_summary(NightSummary(date="2026-12-01", total_sleep_min=400, wake_events=3))
    _session(repo, "2026-12-02")                        # recorded, not closed out yet
    _session(repo, "2026-12-03", state="idle")          # idle ticks are not a session
    st = services.checkin_status(repo)
    assert st["date"] == "2026-12-02" and st["due"] is True and st["last_night"] is None
    out = services.submit_checkin(repo, {"rested": 2, "factors": {"alcohol": True}})
    assert out["date"] == "2026-12-02"
    assert repo.get_context("2026-12-02").subjective_quality == 2
    assert repo.get_context("2026-12-01") is None
    # an explicit date still wins
    services.submit_checkin(repo, {"date": "2026-12-01", "rested": 7})
    assert repo.get_context("2026-12-01").subjective_quality == 7


def test_check_in_uses_the_closed_night_when_it_is_the_newest(repo):
    from sleepctl.models import NightSummary
    _session(repo, "2026-12-01")
    repo.save_night_summary(NightSummary(date="2026-12-01", total_sleep_min=400, wake_events=3))
    st = services.checkin_status(repo)
    assert st["date"] == "2026-12-01" and st["last_night"] is not None


# ----------------------------------------------------- 5. non-finite / implausible values
def _hae(metric, qty, units="ms"):
    return {"data": {"metrics": [{"name": metric, "units": units, "data": [
        {"date": "2026-11-21 03:14:00 -0500", "qty": qty}]}]}}


@pytest.mark.parametrize("metric,qty,units", [
    ("heart_rate_variability", "1e999", "ms"), ("heart_rate_variability", "-inf", "ms"),
    ("heart_rate_variability", "nan", "ms"), ("heart_rate_variability", 900, "ms"),
    ("heart_rate", 10, "count/min"), ("heart_rate", 400, "count/min"),
    ("respiratory_rate", 90, "count/min"), ("blood_oxygen_saturation", 30, "%"),
    ("apple_sleeping_wrist_temperature", 60.0, "degC"), ("breathing_disturbances", 500, "count"),
])
def test_health_auto_export_rejects_non_finite_and_implausible(conn, metric, qty, units):
    out = apple_health.ingest(conn, _hae(metric, qty, units))
    assert out["stored"] == {} and out["skipped"] == 1
    assert conn.execute("SELECT COUNT(*) FROM apple_health").fetchone()[0] == 0


def test_health_auto_export_keeps_plausible_values(conn):
    for metric, qty, units in (("heart_rate_variability", 61.5, "ms"),
                               ("blood_oxygen_saturation", 0.95, "%"),
                               ("apple_sleeping_wrist_temperature", 95.5, "degF")):
        assert apple_health.ingest(conn, _hae(metric, qty, units))["stored"] == {metric: 1}


def test_a_stored_inf_is_purged_and_the_doctor_report_serialises(conn):
    conn.execute("INSERT INTO apple_health (ts, metric, value, extra, received) "
                 "VALUES ('2026-11-21T08:00:00+00:00', 'heart_rate_variability', ?, '{}', 'x')",
                 (math.inf,))
    conn.commit()
    apple_health.ingest(conn, _hae("heart_rate_variability", 50))
    vals = [r[0] for r in conn.execute("SELECT value FROM apple_health")]
    assert vals and all(math.isfinite(v) for v in vals)


def test_the_shortcut_rejects_huge_and_out_of_range_numbers(conn):
    out = apple_health.ingest_shortcut(conn, {
        "kind": "hrv", "start": ["2026-11-21T03:00:00-05:00", "2026-11-21T03:05:00-05:00"],
        "value": ["9" * 400, "61"], "source": "Apple Watch"})
    assert out["stored"] == 1 and out["skipped"] == 1
    assert [r[0] for r in conn.execute("SELECT value FROM apple_health")] == [61.0]


def test_synced_samples_reject_non_finite(conn):
    n = apple_health.ingest_synced(conn, "hrv", [("2026-11-21T03:00:00-05:00", "inf", "Watch"),
                                                 ("2026-11-21T03:05:00-05:00", 55, "Watch")])
    assert n == 1


XML = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="en_US">
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Apple Watch" startDate="2026-11-20 23:30:00 -0500" endDate="2026-11-21 03:10:00 -0500" value="HKCategoryValueSleepAnalysisAsleepCore"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Apple Watch" startDate="2026-11-21 05:00:00 -0500" endDate="2026-11-21 04:00:00 -0500" value="HKCategoryValueSleepAnalysisAsleepDeep"/>
 <Record type="HKQuantityTypeIdentifierHeartRateVariabilitySDNN" sourceName="Apple Watch" unit="ms" startDate="2026-11-21 00:20:00 -0500" endDate="2026-11-21 00:20:00 -0500" value="inf"/>
 <Record type="HKQuantityTypeIdentifierHeartRateVariabilitySDNN" sourceName="Apple Watch" unit="ms" startDate="2026-11-21 00:25:00 -0500" endDate="2026-11-21 00:25:00 -0500" value="NaN"/>
 <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Apple Watch" unit="count/min" startDate="2026-11-21 00:30:00 -0500" endDate="2026-11-21 00:30:00 -0500" value="999"/>
 <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Apple Watch" unit="count/min" startDate="2026-11-21 00:35:00 -0500" endDate="2026-11-21 00:35:00 -0500" value="54"/>
</HealthData>
"""


def test_the_full_export_rejects_non_finite_implausible_and_reversed(conn, tmp_path):
    p = tmp_path / "export.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("apple_health_export/export.xml", XML)
    st = apple_export.import_export(conn, str(p), consensus=False)
    assert st["sleep_segments"] == 1                     # the reversed deep segment is dropped
    assert st["points"] == {"heart_rate": 1}
    assert [r[0] for r in conn.execute("SELECT value FROM apple_health")] == [54.0]


# ------------------------------------------------------- 9. reversed sleep segments
def test_reversed_segments_are_rejected_by_both_sleep_ingests(conn):
    hae = {"data": {"metrics": [{"name": "sleep_analysis", "data": [
        {"startDate": "2026-11-21 02:00:00 -0500", "endDate": "2026-11-21 01:00:00 -0500",
         "value": "Core", "source": "Watch"},
        {"startDate": "2026-11-21 02:00:00 -0500", "endDate": "2026-11-21 02:00:00 -0500",
         "value": "Deep", "source": "Watch"},
        {"startDate": "2026-11-21 02:00:00 -0500", "endDate": "2026-11-21 03:00:00 -0500",
         "value": "REM", "source": "Watch"}]}]}}
    assert apple_health.ingest(conn, hae)["sleep_segments"] == 1
    out = apple_health.ingest_shortcut(conn, {
        "kind": "sleep", "start": ["2026-11-22T02:00:00-05:00", "2026-11-22T02:00:00-05:00"],
        "end": ["2026-11-22T01:00:00-05:00", "2026-11-22T03:00:00-05:00"],
        "value": ["Core", "Deep"], "source": "Watch"})
    assert out["stored"] == 1 and out["skipped_because"] == {"end not after start": 1}
    rows = conn.execute("SELECT start, end FROM health_sleep").fetchall()
    assert len(rows) == 2 and all(e > s for s, e in rows)


# ---------------------------------------------- 10. no exception message in the snapshot
def test_public_summary_carries_only_the_export_error_type(conn):
    # A path that does not exist, and short: the stored detail is the first 160 characters of
    # the message, and under a long temp directory (tmp_path) the folder name looked for
    # below was cut off the end of it.
    missing = os.path.join("C_Users_someone", "apple-export.zip")
    assert not os.path.exists(missing)
    done = {}

    def get_conn():
        return conn
    import threading
    real_thread = threading.Thread

    class Inline(real_thread):
        def start(self):
            self.run()
            done["ran"] = True
    threading.Thread = Inline
    try:
        apple_export.import_in_background(get_conn, str(missing))
    finally:
        threading.Thread = real_thread
    assert done.get("ran")
    st = apple_export.status(conn)
    assert st["state"] == "error" and st["error"] == "FileNotFoundError"
    assert "C_Users_someone" in st["detail"]             # kept for the token-gated status
    pub = apple_health.summary(conn)["export_import"]
    assert pub["error"] == "FileNotFoundError" and "detail" not in pub
    assert "C_Users_someone" not in json.dumps(apple_health.summary(conn))
    # a status stored by the old importer ("Type: message") is cut to the type
    apple_export._set_status(conn, {"state": "error",
                                    "error": "OSError: [Errno 13] C:\\Users\\someone\\x.zip"})
    assert apple_health.summary(conn)["export_import"]["error"] == "OSError"


# ------------------------------------------------------------ 7. malformed BCG times
def test_bcg_sample_rate_skips_malformed_times():
    assert services._fs_from_times(["zz", None, True, float("inf")]) is None
    assert services._fs_from_times([0, "1e9", "x", 2e9]) == pytest.approx(1.0)


def test_bcg_ingest_with_bad_times_is_not_a_500(auth_client):
    for t in ("zz", None, "1e999"):
        body = {"payload": [{"name": "accelerometer", "time": t, "values": {"x": 1, "y": 2,
                                                                            "z": 3}}]}
        r = auth_client.post("/bcg/ingest", json=body)
        assert r.status_code == 200, r.text


# ------------------------------------------------ 8. check-in / wake-review validation
@pytest.mark.parametrize("body", [
    '{"date": "2026-11-20", "rested": NaN}', '{"date": "2026-11-20", "rested": 1e308}',
    '{"date": "2026-11-20", "rested": -1}', '{"date": "2026-11-20", "grogginess": 11}',
    '{"date": "2026-11-20", "daytime_energy": Infinity}',
    '{"date": "2026-11-20", "awakenings_felt": 21}',
    '{"date": "2026-11-20", "awakenings_felt": -1}',
])
def test_check_in_rejects_non_finite_and_out_of_range(auth_client, body):
    r = auth_client.post("/checkin", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text


def test_check_in_accepts_the_scale_ends(auth_client):
    r = auth_client.post("/checkin", json={"date": "2026-11-19", "rested": 10, "grogginess": 0,
                                           "daytime_energy": 7.5, "awakenings_felt": 20})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("body", [
    {"rested": 99}, {"rested": 0}, {"rested": 2.5}, {"temperature": "lava"},
])
def test_wake_review_rejects_out_of_set_answers(auth_client, body):
    r = auth_client.post("/tonight/wake-review", json={"night_date": "2026-11-18", **body})
    assert r.status_code == 422, r.text


def test_wake_review_rejects_a_nan_rating_with_a_422(auth_client):
    r = auth_client.post("/tonight/wake-review", content='{"rested": NaN}',
                         headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text


def test_wake_review_accepts_its_own_choices(auth_client):
    r = auth_client.post("/tonight/wake-review", json={
        "night_date": "2026-11-18", "rested": 5, "temperature": "bit_warm"})
    assert r.status_code == 200, r.text
