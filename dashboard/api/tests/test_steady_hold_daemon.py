"""Steady hold through the real daemon: your chosen level, held steady on the measured surface
(LIVE), in Manual and during a hold of yours in Auto. Fake clock, fake Pod, own database."""
from __future__ import annotations

from datetime import datetime, timedelta

from sleepctl.controller.steady_hold import AUTH_COOL, AUTH_WARM, BAND_F, STEP_EVERY_MIN
from sleepctl.models import SensorFrame, SleepStage

from app import bridge
from test_thermal_strategy_daemon import RecPod, _fresh_db
from test_wake_night_e2e import Clock, _clock, _cmd, _daemon, _run  # noqa: F401

OWNER_F = 85.0


class Bed:
    """The surface follows the level on the bed (0.25 F per level above yours, at once) plus a
    night drift of its own; presence and a missing sensor can be scripted."""

    def __init__(self, drift, presence=lambda t: True, sensor=lambda t: True):
        self.drift, self.presence, self.sensor = drift, presence, sensor
        self.pod = None
        self.owner_level = None

    def __call__(self, t):
        lvl = self.pod.writes[-1][1] if self.pod.writes else 0
        own = self.owner_level if self.owner_level is not None else lvl
        surf = 86.0 + 0.25 * (lvl - own) + self.drift(t) if self.sensor(t) else None
        return SensorFrame(timestamp=t, stage=SleepStage.LIGHT, stage_confidence=0.8,
                           heart_rate=58.0, hrv=55.0, respiratory_rate=14.0, movement=0.05,
                           presence=self.presence(t), bed_temp_f=surf, room_temp_f=None,
                           data_age_seconds=20.0, device_level=lvl, target_level=lvl)


def _drop(start, total, over_min=90):
    def f(t):
        m = (t - start).total_seconds() / 60.0
        return -total * max(0.0, min(1.0, m / over_min))
    return f


def _setup(monkeypatch, tmp_path, name, bed, live=True):
    _fresh_db(monkeypatch, tmp_path, name)
    pod = RecPod(bed)
    bed.pod = pod
    d = _daemon(pod)
    d.cfg.tunables.surface_hold_live = live
    bed.owner_level = int(d.cycle.controller.thermal.to_level(OWNER_F))
    return d, pod


def _run_until(d, end, at=None):
    holds = []
    while Clock.t < end:
        if at and Clock.t in at:
            at[Clock.t](d)
        _run(d.control_tick())
        holds.append((Clock.t, dict(getattr(d, "_hold_status", {}) or {})))
        Clock.t += timedelta(minutes=1)
    return holds


def _hold_writes(pod, owner, since="00 00:00"):
    return [(t, lv) for t, lv in pod.writes if t >= since and lv != owner]


def test_manual_drift_down_is_warmed_back_bounded_and_rate_limited(monkeypatch, tmp_path):
    start = datetime(2026, 12, 4, 0, 0)
    bed = Bed(_drop(start, 2.5))
    d, pod = _setup(monkeypatch, tmp_path, "manual", bed)
    _cmd(d, "set_temp", {"target_f": OWNER_F, "manual": True})
    holds = _run_until(d, datetime(2026, 12, 4, 4, 0))
    own = bed.owner_level
    assert d.mode == "manual"
    ref = next(h["reference_f"] for _, h in holds if h.get("reference_f"))
    assert abs(ref - 86.0) < 0.05                       # what the level settled to, not "85"
    lv = [lv for _, lv in pod.writes]
    assert max(lv) > own and max(lv) <= own + AUTH_WARM
    late = [h for t, h in holds if t >= datetime(2026, 12, 4, 3, 0)]
    assert all(abs(h["error_f"]) <= BAND_F + 0.25 for h in late)       # back in the band
    stamps = [datetime.strptime("2026 12 " + t, "%Y %m %d %H:%M")
              for t, lv in pod.writes if lv != own]
    assert all((b - a).total_seconds() >= STEP_EVERY_MIN * 60 for a, b in zip(stamps, stamps[1:]))
    n = d.repo.conn.execute("SELECT COUNT(*) FROM events WHERE code='steady_hold_correction'"
                            ).fetchone()[0]
    assert n >= 1
    rt = bridge.read_runtime_state(d.repo.conn)
    hold = rt["extra"]["hold"]
    assert hold["live"] is True and hold["reference_f"] == ref and "measured_f" in hold
    # the learners keep YOUR choice: the manual target is untouched by the corrections
    assert d.manual_target_f == OWNER_F


def test_a_new_tap_resets_the_loop_and_wins(monkeypatch, tmp_path):
    start = datetime(2026, 12, 4, 0, 0)
    bed = Bed(_drop(start, 2.5))
    d, pod = _setup(monkeypatch, tmp_path, "tap", bed)
    _cmd(d, "set_temp", {"target_f": OWNER_F, "manual": True})
    tap_at = datetime(2026, 12, 4, 2, 30)
    new_level = int(d.cycle.controller.thermal.to_level(88.0))

    def tap(d):
        _cmd(d, "set_temp", {"target_f": 88.0, "manual": True})
        bed.owner_level = new_level
    holds = _run_until(d, datetime(2026, 12, 4, 2, 45), at={tap_at: tap})
    before = [h for t, h in holds if t == tap_at - timedelta(minutes=1)][0]
    assert before["correction_levels"] > 0
    after = [lv for t, lv in pod.writes if t >= "04 02:30"]
    assert after and after[0] == new_level                      # their level, at once
    assert all(lv == new_level for lv in after)                 # settling: no correction yet
    assert d._hold_status["status"] == "settling" and d._hold_status["owner_level"] == new_level


def test_empty_bed_or_no_sensor_means_no_corrections(monkeypatch, tmp_path):
    start = datetime(2026, 12, 4, 0, 0)
    for name, bed in (("empty", Bed(_drop(start, 2.5), presence=lambda t: False)),
                      ("nosensor", Bed(_drop(start, 2.5), sensor=lambda t: False))):
        d, pod = _setup(monkeypatch, tmp_path, name, bed)
        _cmd(d, "set_temp", {"target_f": OWNER_F, "manual": True})
        _run_until(d, datetime(2026, 12, 4, 3, 0))
        assert {lv for _, lv in pod.writes} == {bed.owner_level}
        assert d.repo.conn.execute("SELECT COUNT(*) FROM events WHERE code="
                                   "'steady_hold_correction'").fetchone()[0] == 0


def test_switched_off_the_manual_level_is_written_exactly_as_before(monkeypatch, tmp_path):
    start = datetime(2026, 12, 4, 0, 0)
    bed = Bed(_drop(start, 2.5))
    d, pod = _setup(monkeypatch, tmp_path, "off", bed, live=False)
    _cmd(d, "set_temp", {"target_f": OWNER_F, "manual": True})
    _run_until(d, datetime(2026, 12, 4, 3, 0))
    assert {lv for _, lv in pod.writes} == {bed.owner_level}
    assert d._hold_status["status"].startswith("off")


def test_a_hold_of_yours_in_auto_is_kept_steady_and_the_guard_does_not_fight_it(
        monkeypatch, tmp_path):
    start = datetime(2026, 12, 3, 22, 30)
    bed = Bed(_drop(start, 2.0))
    d, pod = _setup(monkeypatch, tmp_path, "auto", bed)
    d.cfg.tunables.user_override_hold_min = 240.0
    # your 85 F is above Auto's 78 F limit, and a correction may not warm past the higher of the
    # limit and your level (test_auto_limit.py). Off here: this is about the hold itself.
    d.repo.conn.execute("INSERT OR REPLACE INTO settings_kv (key, value) VALUES ('auto_max_f', '0')")
    d.repo.conn.commit()

    def tap(d):
        _cmd(d, "set_temp", {"target_f": OWNER_F})       # Auto, in a session: a held change
    _run_until(d, datetime(2026, 12, 4, 0, 30), at={datetime(2026, 12, 3, 22, 10): tap})
    uo = d._user_override
    assert d.mode == "auto" and uo and uo["level"] == bed.owner_level
    since = [(t, lv) for t, lv in pod.writes if t >= "03 22:10"]
    assert since[0][1] == bed.owner_level
    hold_lv = [lv for _, lv in since[1:]]
    assert hold_lv and max(hold_lv) > bed.owner_level            # the hold warmed it
    assert max(hold_lv) <= bed.owner_level + AUTH_WARM
    assert min(hold_lv) >= bed.owner_level - AUTH_COOL
    # the guard saw our own writes as ours: no new "you changed the bed", no re-assert fight
    def count(code):
        return d.repo.conn.execute("SELECT COUNT(*) FROM events WHERE code = ?",
                                   (code,)).fetchone()[0]
    assert count("user_override_adopted") == 1                  # the tap itself, only
    assert count("external_override_reasserted") == 0
    assert count("steady_hold_correction") == len(hold_lv)
    assert d._hold_status["status"] == "holding"
