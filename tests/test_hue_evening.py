"""The Hue wind-down never turns a light on. The path light lights only the room's dimmable
bulbs (never the therapy lamp or a plug), only when they are all off, and switches off only a
bulb still at its own brightness."""
from sleepctl.adapters import hue
from sleepctl.adapters.hue import HueDawnDriver

LIGHTS = {"7": {"on": False, "bri": 1, "ct": 400}, "8": {"on": False, "bri": 200},
          "4": {"on": False}}                       # 4: an on/off plug (the therapy lamp)


def _bridge(monkeypatch, lights=None):
    lights = {k: dict(v) for k, v in (lights or LIGHTS).items()}
    sent = []

    def req(method, url, body=None, timeout=4.0):
        parts = url.split("/")
        if method == "GET" and "/groups/" in url:
            return {"lights": list(lights), "state": {"any_on": any(v["on"] for v in lights.values())}}
        if method == "GET":
            return {"state": lights[parts[-1]]}
        sent.append((parts[-2] if parts[-1] == "state" else parts[-1], body))
        if parts[-1] == "state":
            lights[parts[-2]].update({k: v for k, v in body.items() if k != "transitiontime"})
        return [{"success": {}}]
    monkeypatch.setattr(hue, "_req", req)
    return sent, lights


def test_wind_down_dims_without_switching_on(monkeypatch):
    sent, _ = _bridge(monkeypatch)
    assert HueDawnDriver("1.2.3.4", "t", ["1"], kind="group").wind_down(900)
    body = sent[0][1]
    assert "on" not in body and body["ct"] == 454 and body["transitiontime"] == 9000


def test_path_light_lights_only_dimmable_bulbs_and_never_the_lamp(monkeypatch):
    sent, lights = _bridge(monkeypatch)
    d = HueDawnDriver("1.2.3.4", "t", ["1"], kind="group", therapy_ids=["4"])
    lit = d.path_on()
    assert sorted(lit) == ["7", "8"]
    assert {lid for lid, _ in sent} == {"7", "8"}
    assert all(b["bri"] == 1 and b["on"] for _, b in sent)
    assert "ct" not in dict(sent)["8"]                # a white-only bulb gets no colour
    assert d.path_off(lit) == 2 and not lights["7"]["on"] and not lights["8"]["on"]


def test_a_lit_room_is_left_alone_and_a_bulb_turned_up_is_yours(monkeypatch):
    sent, lights = _bridge(monkeypatch, {"7": {"on": True, "bri": 120}, "8": {"on": False, "bri": 1}})
    d = HueDawnDriver("1.2.3.4", "t", ["1"], kind="group")
    assert d.path_on() == [] and sent == []
    sent, lights = _bridge(monkeypatch, {"7": {"on": False, "bri": 1}})
    d = HueDawnDriver("1.2.3.4", "t", ["7"], kind="lights")
    lit = d.path_on()
    lights["7"]["bri"] = 180                          # turned up by hand
    assert d.path_off(lit) == 0 and lights["7"]["on"]
