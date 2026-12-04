"""The snooze endpoint queues the command and bounds the minutes."""
def test_the_snooze_endpoint_queues_and_validates(auth_client):
    r = auth_client.post("/tonight/snooze", json={"minutes": 5})
    assert r.status_code == 200 and r.json()["queued"] == "snooze"
    assert auth_client.post("/tonight/snooze", json={}).status_code == 200
    assert auth_client.post("/tonight/snooze", json={"minutes": 0}).status_code == 422
    assert auth_client.post("/tonight/snooze", json={"minutes": 99}).status_code == 422
