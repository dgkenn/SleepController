"""The public health snapshot never carries a night's stage minutes, in any check's text."""

from app.health_snapshot import _copy_checks, _scrub


def test_personal_checks_withhold_detail_and_remedy():
    out = _copy_checks([{"id": "staging_plausibility", "status": "warn",
                         "detail": "rem 196.5 min vs Apple 88", "remedy": "rem (196.5 min) rest on"}])
    assert "196" not in str(out)


def test_stage_minutes_are_scrubbed_from_any_check():
    out = _copy_checks([{"id": "other", "status": "warn", "title": "t",
                         "detail": "deep 42 min, REM (101.5 min)", "remedy": "ok"}])
    assert "42" not in out[0]["detail"] and "101" not in out[0]["detail"]
    assert _scrub("5 jumps at 08:02") == "5 jumps at 08:02"      # other numbers untouched


def test_bed_exit_times_are_not_published_in_the_log_tail(tmp_path):
    from app import health_snapshot as hs
    (tmp_path / "daemon.log").write_text(
        "03:12:01 path light on (out of bed): 2 bulb(s)\n03:20:44 path light off (back in bed)\n"
        "03:21:00 room lights: evening wind-down (warm, dim) from 20:27\n")
    out = hs._log_tails(str(tmp_path))
    assert out["daemon"] == ["03:21:00 room lights: evening wind-down (warm, dim) from 20:27"]
