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
