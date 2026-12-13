def test_shift_plan_endpoints(auth_client):
    r = auth_client.post("/circadian/shift-plan", json={"shift_h": 5, "depart": "2026-12-20"})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["direction"] == "advance" and p["days"]
    assert auth_client.get("/circadian/shift-plan").json()["plan"]["shift_h"] == 5
    assert auth_client.post("/circadian/shift-plan",
                            json={"shift_h": 5, "depart": "soon"}).status_code == 422
    assert auth_client.post("/circadian/shift-plan",
                            json={"shift_h": 40, "depart": "2026-12-20"}).status_code == 422
    assert auth_client.delete("/circadian/shift-plan").json()["ok"]
    assert auth_client.get("/circadian/shift-plan").json()["plan"] is None
