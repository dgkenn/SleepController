"""Apple Watch live heart rate over Wi-Fi via the Health Data Server watch app."""


def test_a_heart_rate_reading_is_ingested(auth_client):
    r = auth_client.put("/hds", json={"data": "heartRate:61"})
    assert r.status_code == 200, r.text
    assert r.json().get("ok") is True


def test_other_data_types_are_ignored(auth_client):
    assert auth_client.put("/hds", json={"data": "calories:12"}).json()["ignored"] == "calories"


def test_a_malformed_reading_is_a_400(auth_client):
    assert auth_client.put("/hds", json={"data": "nonsense"}).status_code == 400
    assert auth_client.put("/hds", json={"data": "heartRate:abc"}).status_code == 400


def test_the_reading_is_stored_as_the_apple_watch(auth_client):
    from app.db import get_repo
    auth_client.put("/hds", json={"data": "heartRate:63"})
    row = get_repo().conn.execute(
        "SELECT hr, source FROM sensor_samples ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == 63 and row[1] == "apple_watch"


def test_the_native_hds_port_takes_the_watch_apps_put():
    """The watch app with just an IP sends to 3476: same PUT / {"data": "heartRate:NN"}."""
    import json as _json
    import urllib.request
    from app import hds_port
    got = []

    def ingest(data):
        if data == "bad":
            raise ValueError("expected heartRate:NN")
        got.append(data)
        return {"ok": True}

    try:
        from http.server import ThreadingHTTPServer
        import threading
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hds_port._handler(ingest))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        srv_port = srv.server_address[1]

        def put(body):
            req = urllib.request.Request(f"http://127.0.0.1:{srv_port}/", method="PUT",
                                         data=_json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=3) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
        assert put({"data": "heartRate:58"}) == 200 and got == ["heartRate:58"]
        assert put({"data": "bad"}) == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_native_port_is_off_under_test_and_when_set_to_zero(monkeypatch):
    from app import hds_port
    hds_port._server = None
    assert hds_port.start(lambda d: {}) is None                 # pytest is running
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("SLEEPCTL_HDS_PORT", "0")
    assert hds_port.start(lambda d: {}) is None


def test_what_reaches_the_port_is_recorded_without_values(tmp_path):
    import json as _json
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    from app import hds_port
    hds_port._seen.clear()
    hds_port.seen_file = str(tmp_path / "hds_seen.json")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), hds_port._handler(lambda d: {"ok": True}))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        for method, body in (("POST", b'{"data": "heartRate:57"}'), ("PUT", b"heartRate:58")):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/x", method=method, data=body)
            urllib.request.urlopen(req, timeout=3).read()
        rows = _json.loads((tmp_path / "hds_seen.json").read_text())
        assert {(r["method"], r["outcome"]) for r in rows} == {("POST", "ok (heartRate)"),
                                                                ("PUT", "ok (heartRate)")}
        # No heart-rate VALUE is kept. Each row also carries the wall-clock time it was logged,
        # so the values are looked for in the fields a request could have put them in: the whole
        # file contained "57" whenever the clock's own minute or second did.
        for r in rows:
            assert set(r) == {"ip", "method", "path", "outcome", "last_logged"}
            said = _json.dumps({k: v for k, v in r.items() if k != "last_logged"})
            assert "57" not in said and "58" not in said
    finally:
        srv.shutdown()
        srv.server_close()
        hds_port.seen_file = None
