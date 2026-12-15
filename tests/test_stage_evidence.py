"""Phone and Watch evidence on the live stage (sleepctl/controller/stage_evidence.py)."""
from datetime import datetime, timedelta

from sleepctl.controller.stage_evidence import adjust
from sleepctl.models import SleepStage as S

NOW = datetime(2026, 12, 15, 2, 0, 0)


def ev(kind, s_ago):
    return {"kind": kind, "ts": NOW - timedelta(seconds=s_ago)}


def br(cv, s_ago=30):
    return {"rate_bpm": 14.0, "cv": cv, "t": (NOW - timedelta(seconds=s_ago)).timestamp()}


def test_a_pickup_or_talking_is_awake_whatever_the_heart_says():
    assert adjust((S.DEEP, 0.8, "openvitals"), [ev("pickup", 40)], None, NOW)[:2] == (S.AWAKE, 0.85)
    assert adjust((S.LIGHT, 0.5, "openvitals"), [ev("speech", 90)], None, NOW)[2] == "openvitals+phone_awake"
    # an old pickup says nothing now
    assert adjust((S.DEEP, 0.8, "ov"), [ev("pickup", 600)], None, NOW)[0] is S.DEEP


def test_snoring_means_asleep():
    st, conf, src = adjust((S.AWAKE, 0.5, "ov"), [ev("snore", 60)], None, NOW)
    assert st is S.LIGHT and src == "ov+snore"
    # a confident awake (moving, heart up) is left alone
    assert adjust((S.AWAKE, 0.9, "ov"), [ev("snore", 60)], None, NOW)[0] is S.AWAKE
    # a pickup beats snoring (someone else snores; you picked up the phone)
    assert adjust((S.LIGHT, 0.6, "ov"), [ev("snore", 30), ev("pickup", 30)], None, NOW)[0] is S.AWAKE


def test_wrist_breathing_regularity():
    assert adjust((S.AWAKE, 0.4, "ov"), [], br(0.06), NOW)[0] is S.LIGHT
    assert adjust((S.REM, 0.4, "ov"), [], br(0.06), NOW)[0] is S.LIGHT
    assert adjust((S.DEEP, 0.5, "ov"), [], br(0.4), NOW)[0] is S.LIGHT
    # sure labels and stale breathing are left alone
    assert adjust((S.REM, 0.8, "ov"), [], br(0.06), NOW)[0] is S.REM
    assert adjust((S.AWAKE, 0.4, "ov"), [], br(0.06, s_ago=900), NOW)[0] is S.AWAKE


def test_nothing_new_changes_nothing():
    assert adjust((S.LIGHT, 0.7, "ov"), [], None, NOW) == (S.LIGHT, 0.7, "ov")
