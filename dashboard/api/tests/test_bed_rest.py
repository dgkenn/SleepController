"""Nobody gets in: the bedtime wait is switched off. A bed someone may be in never is."""
from datetime import datetime, timedelta

import pytest

from app import bridge, services
from sleepctl.models import SensorFrame, SleepStage
from test_bedtime_curve_daemon import _daemon, _run

EVENING = datetime(2026, 12, 24, 20, 0)


class Live:
    """The bed's real-time sensor: True / False (empty) / None (no reading)."""

    def __init__(self):
        self.value = False

    def presence(self):
        return self.value

    def summary(self):
        return {}


class Pod:
    def __init__(self):
        self.d, self.repo, self.writes = _daemon()
        d = self.d
        self.on, self.offs, self.log = True, 0, []
        d.client.live = self.live = Live()
        d._log = lambda m, *a, **k: self.log.append(m)
        d._planned_bedtime = lambda now, evening: None
        d._guard_pod = self._guard
        self.t = EVENING
        d.client.now = lambda: self.t
        d.client.device_status = lambda: {"side_on": self.on}
        d._safe_device_status = lambda: {"side_on": self.on}

        async def set_level(level):
            self.writes.append(level)
            self.on = True
            d._last_commanded_level = level

        async def turn_off():
            self.offs += 1
            self.on = False
        d._set_level, d.client.turn_off_side = set_level, turn_off

    async def _guard(self, frame, now):
        return False

    def frame(self, **kw):
        return SensorFrame(timestamp=self.t, stage=SleepStage.UNKNOWN, **kw)

    def run(self, hours, **kw):
        end = self.t + timedelta(hours=hours)
        while self.t < end:
            self.t += timedelta(minutes=1)
            _run(self.d._hold_pre_bed_level(self.frame(**kw), self.t))


@pytest.fixture
def pod():
    def wipe(repo):
        repo.conn.execute("DELETE FROM settings_kv WHERE key IN ('bed_rest', 'presence', "
                          "'user_override_hold', 'app_hold', 'auto_max_f')")
        repo.conn.execute("DELETE FROM commands")
        repo.conn.commit()
    from app.db import get_repo
    wipe(get_repo())
    p = Pod()
    yield p
    wipe(p.repo)


def test_an_empty_bed_goes_off_three_hours_after_the_wait_started(pod):
    pod.run(2.9)
    assert pod.offs == 0 and pod.on
    pod.run(0.3)
    assert pod.offs == 1 and not pod.on
    assert any("bed is off for the night" in m for m in pod.log)
    assert pod.d._bed_rest_status()["resting"]
    n = len(pod.writes)
    pod.run(5)
    assert len(pod.writes) == n and pod.offs == 1 and not pod.on


def test_the_planned_bedtime_moves_it(pod):
    pod.d._planned_bedtime = lambda now, evening: datetime(2026, 12, 24, 23, 0).isoformat()
    pod.run(5.9)
    assert pod.offs == 0
    pod.run(0.2)
    assert pod.offs == 1


@pytest.mark.parametrize("live,frame", [(True, {}), (None, {}), (False, {"presence": True}),
                                        (False, {"heart_rate": 58.0})])
def test_someone_possibly_in_bed_is_never_switched_off(pod, live, frame):
    """Includes: the processed presence says False while the live sensor feels a person."""
    pod.live.value = live
    pod.run(8, **({"presence": False} | frame))
    assert pod.offs == 0 and pod.on


def test_a_still_sleeper_with_processed_presence_false_stays_on(pod):
    pod.live.value = True
    pod.run(9, presence=False)
    assert pod.offs == 0


def test_an_empty_reading_must_last(pod):
    pod.live.value = True
    pod.run(4)
    pod.live.value = False
    pod.run(0.4)                          # past the deadline, but empty for 24 minutes only
    assert pod.offs == 0
    pod.run(0.2)
    assert pod.offs == 1


@pytest.mark.parametrize("how", ["gets_in", "switched_on", "touch", "session"])
def test_it_starts_again(pod, how):
    pod.run(3.6)
    assert not pod.on
    n = len(pod.writes)
    if how == "gets_in":
        pod.live.value = True
    elif how == "switched_on":
        pod.on = True
    elif how == "touch":
        bridge.enqueue_command(pod.repo.conn, "power_on", {})
        pod.d.client.turn_on_side = lambda: _nothing()
        _run(pod.d._apply_commands())
    else:
        pod.d._lift_bed_rest("a session started")
    pod.run(0.1)
    assert pod.d._bed_resting() is False and len(pod.writes) > n and pod.on


async def _nothing():
    return None


def test_a_touch_restarts_the_clock(pod):
    pod.run(3.6)
    pod.d._bed_touched("nudge_temp", {})
    pod.run(2.9)
    assert pod.offs == 1
    pod.run(0.3)
    assert pod.offs == 2


def test_the_phone_saying_away_rests_the_bed_at_once(pod):
    services.presence_update(pod.repo, False, now=EVENING)
    pod.run(0.05)
    assert pod.offs == 1 and "away" in pod.log[-1]
    services.presence_update(pod.repo, True, now=pod.t)
    pod.run(0.05)
    assert pod.on


@pytest.mark.parametrize("live", [True, None])
def test_away_does_not_switch_off_a_bed_that_is_not_known_empty(pod, live):
    pod.live.value = live
    services.presence_update(pod.repo, False, now=EVENING)
    pod.run(1)
    assert pod.offs == 0


def test_resting_survives_a_restart(pod):
    pod.run(3.6)
    pod.d.__dict__.pop("_rest")
    assert pod.d._bed_resting()
