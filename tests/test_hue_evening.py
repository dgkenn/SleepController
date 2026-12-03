"""The Hue wind-down never turns a light on; the path light only lights a dark room and only
switches off what it turned on."""
from sleepctl.adapters import hue
from sleepctl.adapters.hue import HueDawnDriver


def _bridge(monkeypatch, on=False):
    sent = []

    def req(method, url, body=None, timeout=4.0):
        if method == "GET":
            return {"state": {"on": on, "any_on": on}}
        sent.append(body)
        return [{"success": {}}]
    monkeypatch.setattr(hue, "_req", req)
    return sent


def test_wind_down_dims_without_switching_on(monkeypatch):
    sent = _bridge(monkeypatch)
    assert HueDawnDriver("1.2.3.4", "t", ["1"], kind="lights").wind_down(900)
    assert "on" not in sent[0] and sent[0]["ct"] == 454 and sent[0]["transitiontime"] == 9000


def test_path_light_lights_a_dark_room_and_undoes_only_itself(monkeypatch):
    sent = _bridge(monkeypatch, on=False)
    d = HueDawnDriver("1.2.3.4", "t", ["1"], kind="lights")
    assert d.path_light(False) is False and sent == []          # not ours: never off
    assert d.path_light(True) and sent[-1]["bri"] == 1 and sent[-1]["on"] is True
    assert d.path_light(False) and sent[-1]["on"] is False


def test_path_light_leaves_a_lit_room_alone(monkeypatch):
    sent = _bridge(monkeypatch, on=True)
    d = HueDawnDriver("1.2.3.4", "t", ["1"], kind="group")
    assert d.path_light(True) is False and sent == []
