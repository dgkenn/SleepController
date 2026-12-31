"""Off means off: a switch-off that fails is tried until the bed itself reads off."""
from datetime import datetime, timedelta, timezone

import pytest

from test_bed_prep import Idle
from test_bed_delivery_daemon import _run


class Down(Idle):
    """The write to switch the side off fails while ``down``; ``deaf``: accepted, nothing done."""

    def __init__(self, mp, session=False):
        super().__init__(mp, hour=23 if session else 14, present=session)
        import off_owed
        import app_hold
        mp.setattr(off_owed, "time", app_hold.time)
        self.d.repo.conn.execute("DELETE FROM settings_kv WHERE key='off_owed'")
        self.d.repo.conn.commit()
        self.bed.off = False
        self.d._session_running = lambda: session
        self.down = self.unheard = False
        self.asked = 0

        async def off():
            self.asked += 1
            if self.down:
                raise RuntimeError("503 Service Unavailable")
            if not self.unheard:
                self.offs += 1
                self.bed.off = True
        self.d.client.turn_off_side = off

    def between(self, seconds):
        """The run loop between control ticks: only what is due."""
        end = self.clock.t + timedelta(seconds=seconds)
        while self.clock.t < end:
            self.clock.on(2)
            if self.d._off_look_due():
                _run(self.d.off_tick())


@pytest.mark.parametrize("session", [False, True])
@pytest.mark.parametrize("kind", ["power_off", "stop"])
def test_the_internet_down_when_you_press_off(monkeypatch, kind, session):
    w = Down(monkeypatch, session)
    w.down = w.fail = True
    w.send(kind)
    w.run(600)
    assert not w.bed.off and w.d._off_pending()["kind"] == kind and w.asked >= 9
    w.down = w.fail = False
    w.between(14)
    assert w.bed.off and w.offs == 1              # within seconds of the bed answering again
    w.run(600)
    assert w.offs == 1 and w.d._off_pending() is None and w.bed.off


def test_a_bed_that_says_yes_and_stays_on_is_asked_again(monkeypatch):
    w = Down(monkeypatch)
    w.unheard = True
    w.send("power_off")
    w.run(180)
    assert not w.bed.off and w.asked >= 3
    w.unheard = False
    w.run(120)
    assert w.bed.off and w.d._off_pending() is None


def test_once_off_switching_it_on_in_the_eight_sleep_app_is_left_alone(monkeypatch):
    w = Down(monkeypatch)
    w.send("power_off")
    w.run(120)
    assert w.offs == 1 and w.d._off_pending() is None
    w.bed.off = False                             # by hand, in their app
    w.run(600)
    assert w.offs == 1 and not w.bed.off


def test_switching_it_on_here_ends_it(monkeypatch):
    w = Down(monkeypatch)
    w.down = True
    w.send("power_off")
    w.send("bed_prep", {"dial": 3})
    w.down = False
    w.run(300)
    assert w.offs == 0 and not w.bed.off and w.d._off_pending() is None


def test_it_is_still_owed_after_a_restart(monkeypatch):
    w = Down(monkeypatch)
    w.down = True
    w.send("stop")
    w.d.__dict__.pop("_off_owed")
    w.d.__dict__.pop("_off_tried_mono")
    w.down = False
    w.run(120)
    assert w.bed.off


def test_you_are_told_after_a_minute_and_only_once(monkeypatch):
    from app.services import _off_alert
    at = datetime(2026, 12, 31, 14, 0, tzinfo=timezone.utc)
    owed = {"kind": "stop", "since": at.isoformat()}
    assert _off_alert(owed, at + timedelta(seconds=30)) is None
    a = _off_alert(owed, at + timedelta(seconds=90))
    assert a["code"] == "bed_not_off" and a["once"] == at.isoformat() and "—" not in a["body"]
    assert _off_alert(None, at) is None and _off_alert({"since": "x"}, at) is None
