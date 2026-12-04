"""Request hygiene: finite numbers only, a 422 that always serializes, reads that survive a stored
NaN, no cross-site writes, and the home-network exemption judged by the real peer.

Regressions from the end-to-end test pass (bugs 4, 6, 9 and the forwarded-header check)."""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.request_safety import cors_origin_list, origin_allowed, strict_json_loads

JSON = {"content-type": "application/json"}


def _raw(client, method, path, text):
    return client.request(method, path, content=text.encode(), headers=JSON)


def _kv(key, raw_json):
    from app.db import get_repo
    repo = get_repo()
    try:
        repo.conn.execute("INSERT INTO settings_kv (key, value) VALUES (?, ?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, raw_json))
        repo.conn.commit()
    finally:
        repo.close()


# ------------------------------------------------------------------ NaN / Infinity
@pytest.mark.parametrize("text", ['{"target_f": NaN}', '{"target_f": Infinity}',
                                  '{"target_f": -Infinity}', '{"target_f": 1e999}'])
def test_a_raw_non_finite_token_is_a_422_not_a_500(auth_client, text):
    r = _raw(auth_client, "POST", "/tonight/temp", text)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["type"] == "json_invalid"


@pytest.mark.parametrize("path,body", [
    ("/gym/config", {"sufficient_sleep_h": "NaN"}),
    ("/gym/config", {"min_safe_sleep_h": "-inf"}),
    ("/tonight/temp", {"target_f": "nan"}),
    ("/tonight/temp/nudge", {"delta_f": "Infinity"}),
    ("/control/comfort-profile", {"neutral_f": "NaN", "cool_edge_f": 60, "warm_edge_f": 70}),
])
def test_string_nan_in_a_number_field_is_refused_and_nothing_is_stored(auth_client, path, body):
    method = "put" if path == "/gym/config" else "post"
    r = getattr(auth_client, method)(path, json=body)
    assert r.status_code == 422, r.text
    json.dumps(r.json(), allow_nan=False)          # the 422 itself is valid JSON
    assert auth_client.get("/gym/config").status_code == 200
    assert auth_client.get("/settings").status_code == 200


def test_the_422_handler_survives_bytes_and_nan_inputs(auth_client):
    r = auth_client.post("/tonight/temp", content=b"\xff\xfe\x00{",
                         headers={"content-type": "application/octet-stream"})
    assert r.status_code == 422
    json.dumps(r.json(), allow_nan=False)


def test_an_already_stored_nan_is_read_as_missing(auth_client):
    """A NaN stored before this fix made /gym/config, /settings and the plug config 500 forever."""
    _kv("gym_config", '{"enabled": false, "sufficient_sleep_h": NaN, "min_safe_sleep_h": Infinity}')
    _kv("wake_plug_config", '{"enabled": false, "max_on_min": NaN}')
    _kv("zz_legacy_nan", '{"x": NaN, "y": [1, -Infinity]}')
    try:
        g = auth_client.get("/gym/config")
        assert g.status_code == 200
        assert g.json()["config"]["sufficient_sleep_h"] == 7.0      # the default, not NaN
        assert g.json()["config"]["min_safe_sleep_h"] == 6.0
        p = auth_client.get("/wake/plug/config")
        assert p.status_code == 200 and p.json()["max_on_min"] == 45.0
        s = auth_client.get("/settings")
        assert s.status_code == 200
        assert s.json()["stored"]["zz_legacy_nan"] == {"x": None, "y": [1, None]}
        for path in ("/gym/advice", "/wake/plan"):
            assert auth_client.get(path).status_code == 200
    finally:
        for k in ("gym_config", "wake_plug_config", "zz_legacy_nan"):
            _kv(k, "{}")


def test_sample_streams_still_drop_bad_samples_instead_of_the_batch(auth_client):
    """BCG/HR/pod-raw ingest filters non-finite samples itself; one NaN must not 422 the batch."""
    r = _raw(auth_client, "POST", "/hr/ingest", '{"hr": 55, "rr": [1000, NaN, 1010]}')
    assert r.status_code == 200, r.text


def test_strict_json_loads():
    assert strict_json_loads(b'{"a": 1.5, "b": [1, 2]}') == {"a": 1.5, "b": [1, 2]}
    for bad in ('{"a": NaN}', "[Infinity]", "[-Infinity]", "[1e400]"):
        with pytest.raises(json.JSONDecodeError):
            strict_json_loads(bad)


# ------------------------------------------------------------------ bounds that used to 500
def test_unknown_experiment_metric_is_a_422(auth_client):
    r = auth_client.post("/experiments", json={"metric": "garbage"})
    assert r.status_code == 422 and "metric" in r.text


@pytest.mark.parametrize("path,method,body", [
    ("/experiments", "post", {"metric": "wake_events", "min_nights_per_arm": 10 ** 30}),
    ("/experiments", "post", {"metric": "wake_events", "washout_nights": 10 ** 30}),
    ("/efficacy/config", "put", {"block_nights": 10 ** 30}),
    ("/efficacy/config", "put", {"block_nights": 0}),
])
def test_huge_integers_are_bounded_not_sqlite_overflows(auth_client, path, method, body):
    r = getattr(auth_client, method)(path, json=body)
    assert r.status_code == 422, r.text


def test_sane_efficacy_config_still_saves(auth_client):
    r = auth_client.put("/efficacy/config", json={"block_nights": 4})
    assert r.status_code == 200 and r.json()["block_nights"] == 4


# ------------------------------------------------------------------ cross-site requests
def test_star_is_not_an_origin_list():
    assert cors_origin_list(["*"]) == []
    assert cors_origin_list(["https://a.example", " ", "*"]) == ["https://a.example"]


@pytest.mark.parametrize("origin,host,xfh,ok", [
    ("http://192.168.1.163:3000", "localhost:8000", "192.168.1.163:3000", True),   # Next proxy
    ("https://box.tail.ts.net", "box.tail.ts.net", "", True),
    ("https://box.tail.ts.net:443", "box.tail.ts.net", "", True),
    ("http://localhost:3000", "localhost:3000", "", True),
    ("https://evil.example", "localhost:8000", "192.168.1.163:3000", False),
    ("http://192.168.1.163:4000", "192.168.1.163:3000", "", False),               # other port
    ("null", "localhost:8000", "", False),
    ("file://", "localhost:8000", "", False),
])
def test_origin_allowed(origin, host, xfh, ok):
    assert origin_allowed(origin, host, xfh, []) is ok


def test_a_configured_origin_is_allowed():
    assert origin_allowed("https://other.example", "localhost:8000", "", ["https://other.example"])


def test_another_website_cannot_drive_the_bed(auth_client):
    from app.db import get_repo
    repo = get_repo()
    try:
        before = repo.conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
        for body in (json.dumps({"target_f": 60}).encode(),):
            # a no-cors fetch from another site: Origin set by the browser, no content-type
            r = auth_client.post("/tonight/temp", content=body,
                                 headers={"origin": "https://evil.example"})
            assert r.status_code == 403
            r = auth_client.post("/control/power-off", headers={"origin": "https://evil.example"})
            assert r.status_code == 403
        after = repo.conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
        assert after == before
    finally:
        repo.close()


def test_the_web_ui_through_its_proxy_and_header_less_phones_still_work(auth_client):
    via_next = {"origin": "http://192.168.1.163:3000", "x-forwarded-host": "192.168.1.163:3000"}
    assert auth_client.post("/tonight/mode", json={"mode": "auto"}, headers=via_next).status_code == 200
    # Health Auto Export / Shortcuts / the HDS watch app send no Origin at all
    assert auth_client.post("/tonight/mode", json={"mode": "auto"}).status_code == 200
    # reads are never refused by the origin check
    assert auth_client.get("/status", headers={"origin": "https://evil.example"}).status_code == 200


def test_no_cors_grant_to_another_site(auth_client):
    pre = auth_client.options("/tonight/temp", headers={
        "origin": "https://evil.example", "access-control-request-method": "POST",
        "access-control-request-headers": "content-type"})
    assert "access-control-allow-origin" not in {k.lower() for k in pre.headers}
    r = auth_client.get("/status", headers={"origin": "https://evil.example"})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}
    assert "access-control-allow-credentials" not in {k.lower() for k in r.headers}


# ------------------------------------------------------------------ forwarded headers (login ON)
LAN_FWD = {"x-forwarded-host": "192.168.1.163:3000", "x-forwarded-for": "192.168.1.42"}


@pytest.mark.parametrize("peer,headers,exempt", [
    ("127.0.0.1", LAN_FWD, True),                       # the Next proxy relaying a LAN phone
    ("192.168.1.42", {}, True),                         # a LAN device calling the API directly
    ("8.8.8.8", LAN_FWD, False),                        # forged headers from a non-proxy peer
    ("100.101.102.103", LAN_FWD, False),                # a tailnet peer forging LAN headers
    ("127.0.0.1", {**LAN_FWD, "tailscale-funnel-request": "?1"}, False),
    ("192.168.1.42", {"tailscale-user-login": "x@example.com"}, False),
])
def test_forwarded_headers_are_trusted_only_from_the_local_proxy(peer, headers, exempt):
    c = TestClient(app, client=(peer, 50000))
    assert (c.get("/auth/me", headers=headers).status_code == 200) is exempt


# ------------------------------------------------------------------ consensus run off-request
def test_consensus_run_returns_at_once_and_runs_in_the_background(auth_client, monkeypatch):
    from app import apple_health
    from sleepctl.learning import wearable_consensus
    ran = []

    def slow_run(repo, **kw):
        time.sleep(1.5)
        ran.append(repo is not None)
        return {"report": {}}

    monkeypatch.setattr(wearable_consensus, "run", slow_run)
    t0 = time.monotonic()
    r = auth_client.post("/staging/consensus/run")
    assert r.status_code == 200, r.text
    assert time.monotonic() - t0 < 1.0
    assert r.json() == {"status": "started", "started": True}
    deadline = time.monotonic() + 30
    while apple_health._consensus_lock.locked() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ran == [True]
