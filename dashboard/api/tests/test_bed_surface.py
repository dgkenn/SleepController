"""/status bed_surface: Eight Sleep's measured bed surface, or null rather than wrong."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from test_bed_delivery_daemon import Bed, _setup

from app import services


def _ago(minutes):
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


def _daemon_with(monkeypatch, reading=(84.34, None), side="left", mine="left"):
    bed = Bed(-20, side=side)
    d, repo, clock, _ = _setup(monkeypatch, bed)
    at = reading[1] or _ago(40)
    d.client.bed_surface_reading = lambda: (reading[0], at)
    from sleepctl.controller import split_sides
    split_sides.set_sleep_side(repo.conn, mine)
    return d, bed, repo, at


def test_published_only_with_someone_in_bed_on_your_side(monkeypatch):
    d, bed, repo, at = _daemon_with(monkeypatch)
    assert d._bed_surface(bed.frame()) == {"f": 84.3, "at": at.isoformat()}
    empty = bed.frame()
    empty.presence = False
    assert d._bed_surface(empty) is None
    d2, bed2, repo2, _ = _daemon_with(monkeypatch, side="right", mine="left")
    assert d2._bed_surface(bed2.frame()) is None          # somebody else's side
    d2.client.device_status = lambda: {"side": "left"}    # who is on which side: unknown
    assert d2._bed_surface(bed2.frame()) is None
    from sleepctl.controller import split_sides
    split_sides.set_sleep_side(repo.conn, None)


def test_status_drops_it_when_old_or_the_box_is_stale():
    def rt(minutes, **kw):
        return {"stale": False, "extra": {"bed_surface": {"f": 84.3,
                                                         "at": _ago(minutes).isoformat()}}, **kw}
    got = services.bed_surface(rt(40))
    assert got["f"] == 84.3 and 39 <= got["age_min"] <= 41
    assert datetime.fromisoformat(got["at"]).utcoffset() is not None
    assert services.bed_surface(rt(181)) is None
    assert services.bed_surface(rt(40, stale=True)) is None
    assert services.bed_surface({"extra": {}}) is None
    out = rt(40)
    out["extra"]["bed_presence"] = False
    assert services.bed_surface(out) is None


def test_status_carries_the_key():
    from app.db import get_repo
    repo = get_repo()
    assert "bed_surface" in services.build_status(repo)
    repo.close()
