"""The week in six numbers: is this project making your nights better?

* the bed did what you asked   your temperatures that were reached, % (``insight.night_facts``)
* changes by hand              how often you had to correct it, a night
* awakenings, time asleep      Apple's where it staged the night (``learning.night_metrics``)
* rested                       your own morning rating
* nights with a heart rate     the thing everything else is learned from

This week (the last seven finished nights) against the mean of the four weeks before. A number
needs ``MIN_NIGHTS`` nights, a comparison ``MIN_WEEKS`` earlier weeks; until then it says so.
``ops/freeze.json`` (no new features between two dates, so a change in the numbers means
something) and ``ops/changes.json`` (what was shipped, in the user's words) are shown beside it.
"""

from __future__ import annotations

import json
import os
import statistics
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sleepctl.insight import night_facts, outcomes
from sleepctl.learning import night_metrics as nm

WEEKS = 8
COMPARE_WEEKS = 4
MIN_WEEKS = 2
MIN_NIGHTS = 3
HR_GOOD = 0.7
CHANGES_DAYS = 14
OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "ops")

#: key, label, unit, better direction, a difference smaller than this is "same"
ITEMS = (
    ("bed_obeyed", "Bed did what you asked", "%", +1, 5.0),
    ("hand_changes", "Changes by hand", "a night", -1, 0.3),
    ("awakenings", "Awakenings", "a night", -1, 0.7),
    ("sleep_min", "Time asleep", "min", +1, 15.0),
    ("rested", "How rested you felt", "/10", +1, 0.5),
    ("heart_rate_nights", "Nights with a heart rate", "%", +1, 12.0),
)
_SHORT = {"bed_obeyed": "the bed following you", "hand_changes": "changes by hand",
          "awakenings": "awakenings", "sleep_min": "time asleep", "rested": "how rested you felt",
          "heart_rate_nights": "heart-rate coverage"}


def _file(name: str, default):
    try:
        with open(os.path.join(OPS, name), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def freeze(today: date) -> Optional[dict]:
    """The feature freeze, from the day it is announced until it ends."""
    f = _file("freeze.json", {})
    try:
        lo, hi = date.fromisoformat(f["from"]), date.fromisoformat(f["to"])
    except (KeyError, TypeError, ValueError):
        return None
    if today > hi:
        return None
    return {"from": lo.isoformat(), "to": hi.isoformat(), "on": lo <= today,
            "text": f"No new features until {hi.day} {hi:%B}, only fixes, so a change in these "
                    "numbers means something."}


def changes(today: date, days: int = CHANGES_DAYS) -> List[dict]:
    lo = (today - timedelta(days=days)).isoformat()
    rows = [c for c in _file("changes.json", []) if isinstance(c, dict) and c.get("text")
            and lo <= str(c.get("date")) <= today.isoformat()]
    return [{"date": str(c["date"]), "text": str(c["text"])}
            for c in sorted(rows, key=lambda c: str(c["date"]), reverse=True)]


def _nights(conn, lo: date, hi: date) -> Dict[str, dict]:
    """``{night: {measure: value}}`` for every night from ``lo`` to ``hi``."""
    facts = night_facts.load(conn, lo.isoformat())
    try:
        tab = nm.table(conn, days=(hi - lo).days + 2, today=hi + timedelta(days=1))
    except Exception:
        tab = {}
    rated = outcomes._ratings(conn, lo.isoformat())
    out: Dict[str, dict] = {}
    for i in range((hi - lo).days + 1):
        d = (lo + timedelta(days=i)).isoformat()
        x, f = tab.get(d) or {}, facts.get(d) or {}
        per_h, asleep = x.get("awakenings_per_h"), x.get("sleep_min")
        out[d] = {"asked": f.get("asked"), "ok": f.get("ok"), "slow": f.get("slow"),
                  "hand_changes": f.get("hand_changes"), "hr_share": f.get("hr_share"),
                  "sleep_min": asleep, "rested": rated.get(d),
                  "awakenings": per_h * asleep / 60.0 if per_h is not None and asleep else None}
    return out


def _week(rows: List[dict]) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    asked = sum(r["asked"] or 0 for r in rows)
    if asked and sum(1 for r in rows if r["asked"] is not None) >= MIN_NIGHTS:
        ok, slow = sum(r["ok"] or 0 for r in rows), sum(r["slow"] or 0 for r in rows)
        out["bed_obeyed"] = {
            "value": 100.0 * ok / asked, "nights": sum(1 for r in rows if r["asked"]),
            "text": f"{ok} of {asked} change{'' if asked == 1 else 's'}"
                    + (f", {slow} slowly" if slow else "")}
    for key in ("hand_changes", "awakenings", "sleep_min", "rested"):
        v = [r[key] for r in rows if r[key] is not None]
        if len(v) >= MIN_NIGHTS:
            out[key] = {"value": statistics.fmean(v), "nights": len(v),
                        "text": f"{len(v)} nights"}
    hr = [r["hr_share"] for r in rows if r["hr_share"] is not None]
    if len(hr) >= MIN_NIGHTS:
        good = sum(1 for v in hr if v >= HR_GOOD)
        out["heart_rate_nights"] = {"value": 100.0 * good / len(hr), "nights": len(hr),
                                    "text": f"{good} of {len(hr)} nights"}
    return out


def _join(words: List[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def headline(items: List[dict]) -> str:
    better = [_SHORT[i["key"]] for i in items if i["change"] == "better"]
    worse = [_SHORT[i["key"]] for i in items if i["change"] == "worse"]
    if not better and not worse:
        return ("About the same as your last weeks." if any(i["change"] == "same" for i in items)
                else "Collecting: a comparison needs a few weeks of nights.")
    return " ".join(([f"Better: {_join(better)}."] if better else [])
                    + ([f"Worse: {_join(worse)}."] if worse else []))


def build(conn, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now()
    to = (now - timedelta(hours=12)).date() - timedelta(days=1)       # the last finished night
    first = to - timedelta(days=7 * WEEKS - 1)
    nights = _nights(conn, first, to)
    weeks = []
    for w in range(WEEKS):
        lo = first + timedelta(days=7 * w)
        weeks.append((lo, _week([nights[(lo + timedelta(days=i)).isoformat()] for i in range(7)])))
    cur = weeks[-1][1]
    items = []
    for key, label, unit, better, same in ITEMS:
        it = cur.get(key) or {}
        v = it.get("value")
        prev = [wk[key]["value"] for _, wk in weeks[-1 - COMPARE_WEEKS:-1] if key in wk]
        before = statistics.fmean(prev) if len(prev) >= MIN_WEEKS else None
        change = "new"
        if v is not None and before is not None:
            diff = (v - before) * better
            change = "same" if abs(diff) < same else "better" if diff > 0 else "worse"
        items.append({"key": key, "label": label, "unit": unit,
                      "value": None if v is None else round(v, 1),
                      "before": None if before is None else round(before, 1), "change": change,
                      "nights": it.get("nights", 0), "text": it.get("text") or "not enough nights yet"})
    # weeks before the first night on record are left out, not shown as empty
    k = next((i for i, (_, wk) in enumerate(weeks) if wk), len(weeks))
    today = now.date()
    return {"available": any(i["value"] is not None for i in items), "headline": headline(items),
            "week": {"from": weeks[-1][0].isoformat(), "to": to.isoformat(),
                     "nights": max([i["nights"] for i in items] or [0])},
            "items": items,
            "weeks": [{"from": lo.isoformat(),
                       "values": {key: round(x["value"], 1) for key, x in wk.items()}}
                      for lo, wk in weeks[k:]],
            "freeze": freeze(today), "changes": changes(today)}


__all__ = ["ITEMS", "build", "changes", "freeze", "headline"]
