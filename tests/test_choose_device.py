"""With an old and a new Pod on one account, drive the one that is actually plugged in."""

from sleepctl.adapters.eightsleep_direct import choose_device

OLD, NEW = "pod2", "pod3"


def test_current_pod_online_is_kept():
    st = {OLD: {"online": True}, NEW: {"online": True, "lastHeard": "2026-12-01T00:00:00Z"}}
    assert choose_device(OLD, [OLD, NEW], st)[0] == OLD


def test_offline_current_pod_gives_way_to_the_online_one():
    st = {OLD: {"online": False}, NEW: {"online": True}}
    dev, why = choose_device(OLD, [OLD, NEW], st)
    assert dev == NEW and "offline" in why


def test_nothing_online_keeps_current():
    assert choose_device(OLD, [OLD, NEW], {OLD: {}, NEW: {}})[0] == OLD


def test_override_wins():
    st = {OLD: {"online": True}, NEW: {"online": False}}
    assert choose_device(OLD, [OLD, NEW], st, " pod3 ")[0] == NEW


def test_a_pod_plugged_in_after_start_up_is_picked_up_without_a_restart():
    import asyncio
    from sleepctl.adapters import eightsleep_direct as ed

    online = {"pod2": False, "pod3": False}

    class Fake(ed.EightSleepDirectClient):
        def __init__(self):
            self._device_id, self._device_ids, self._device = "pod2", ["pod2", "pod3"], {}
            self.sensor_inventory = {}
            self._device_recheck_at = 0.0

        async def _request(self, method, url, **kw):
            did = url.rsplit("/", 1)[-1]
            return {"result": {"online": online[did], "modelString": did.upper()}}

    c = Fake()
    c.DEVICE_RECHECK_S = 0
    asyncio.run(c.update_device())
    assert c._device_id == "pod2"                 # nothing online yet: stay
    online["pod3"] = True                         # the new Pod is plugged in
    asyncio.run(c.update_device())
    assert c._device_id == "pod3"
    assert c.sensor_inventory["device_model"] == "POD3"
    assert "offline" in c.sensor_inventory["device_choice"]


def test_a_removed_pod_is_replaced_by_the_accounts_current_one():
    import asyncio
    from sleepctl.adapters import eightsleep_direct as ed

    class Fake(ed.EightSleepDirectClient):
        def __init__(self):
            self._device_id, self._device_ids, self._device = "pod2", ["pod2"], {}
            self.sensor_inventory = {}
            self._device_recheck_at = 0.0

        async def _request(self, method, url, **kw):
            if url.endswith("/users/me"):
                return {"user": {"devices": ["pod3"], "currentDevice": {"id": "pod3"}}}
            if url.endswith("/devices/pod2"):
                raise ed.EightSleepRequestError("404 not found")
            return {"result": {"online": True, "modelString": "Pod 3"}}

    c = Fake()
    c.DEVICE_RECHECK_S = 0
    asyncio.run(c.update_device())               # the old Pod fails -> re-read the account
    assert c._device_id == "pod3"
    asyncio.run(c.update_device())
    assert c._device.get("modelString") == "Pod 3"
