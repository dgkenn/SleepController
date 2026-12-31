"""POST /usage and GET /usage (app/usage.py)."""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import date, timedelta

import pytest

from app import usage

TODAY = date(2026, 6, 10)


def test_counts_are_added_up():
    c = sqlite3.connect(":memory:")
    usage.add(c, "2026-06-09", {"tab.bed": 2, "health": 1}, TODAY)
    usage.add(c, "2026-06-09", {"tab.bed": 3}, TODAY)
    usage.add(c, "2026-06-10", {"tab.bed": 1}, TODAY)
    got = usage.totals(c, 30, TODAY)
    assert got["screens"] == [{"screen": "tab.bed", "n": 6, "last": "2026-06-10"},
                              {"screen": "health", "n": 1, "last": "2026-06-09"}]
    assert "travel" in got["never"] and "tab.bed" not in got["never"]
    assert usage.totals(c, 1, TODAY)["screens"] == [{"screen": "tab.bed", "n": 1,
                                                     "last": "2026-06-10"}]


@pytest.mark.parametrize("day,counts", [
    ("2026-06-10", {"Bad": 1}), ("2026-06-10", {"a" * 41: 1}), ("2026-06-10", {"1a": 1}),
    ("2026-06-10", {"ok": 0}), ("2026-06-10", {"ok": 10001}), ("2026-06-10", {"ok": 1.5}),
    ("2026-06-10", {"ok": True}), ("2026-06-10", {"ok": "3"}),
    ("2026-06-10", {f"s{i}": 1 for i in range(81)}),
    ("2026-06-12", {"ok": 1}), ("2026-05-10", {"ok": 1}), ("2026-13-01", {"ok": 1}),
    ("20260610", {"ok": 1}),
])
def test_nonsense_is_refused_and_stores_nothing(day, counts):
    c = sqlite3.connect(":memory:")
    with pytest.raises(ValueError):
        usage.add(c, day, {"fine": 1, **counts}, TODAY)
    assert usage.totals(c, 30, TODAY)["screens"] == []


def test_the_edges_are_accepted():
    c = sqlite3.connect(":memory:")
    for d in (TODAY - timedelta(days=30), TODAY + timedelta(days=1)):
        usage.add(c, d.isoformat(), {"a" * 40: 10000, "a_b.c9": 1}, TODAY)
    usage.add(c, TODAY.isoformat(), {f"s{i}": 1 for i in range(80)}, TODAY)


def test_the_routes(client, auth_client):
    body = {"day": date.today().isoformat(), "counts": {"tab.today": 2}}
    r = auth_client.post("/usage", json=body)
    assert r.status_code == 200 and r.json() == {"ok": True}
    got = auth_client.get("/usage?days=30").json()
    assert any(s["screen"] == "tab.today" and s["n"] >= 2 for s in got["screens"])
    assert auth_client.post("/usage", json={**body, "counts": {"NO": 1}}).status_code == 422
    client.cookies.clear()
    assert client.get("/usage").status_code == 401
    assert client.post("/usage", json=body).status_code == 401


def test_the_known_screens_are_the_apps():
    root = os.path.join(os.path.dirname(__file__), "..", "..", "..", "ios", "App")
    if not os.path.isdir(root):
        pytest.skip("no iOS sources here")
    found = set()
    for folder, _, files in os.walk(root):
        for name in files:
            if name.endswith(".swift"):
                with open(os.path.join(folder, name), encoding="utf-8") as fh:
                    found.update(re.findall(r'\.countsOpen\("([^"]+)"\)', fh.read()))
    assert found == set(usage.KNOWN_SCREENS)
