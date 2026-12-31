#!/usr/bin/env python3
"""Which iOS UI tests run in which emulator lane (.github/workflows/ios.yml, job ``ui``).

    ui_shards.py check                     every test lands in exactly one lane, no stale names
    ui_shards.py matrix [--set quick] [--only Class/test,...]     the job's matrix, as JSON

The iPhone tests are split into three lanes of about equal time (measured 2026-12-31). Lanes 1
and 2 name their tests; lane 3 runs everything else, so a NEW test runs there without anyone
touching this file. Move names between the lists when the lanes drift apart (each lane's times
are in its "Press every button" log). PhoneGlitchTests keeps its own lane and an untouched bed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GLITCH = "PhoneGlitchTests"

IPHONE_1 = [
    "PhoneFlowTests/testAlarmOffWithNothingArmed",
    "PhoneFlowTests/testDialTaps",
    "PhoneFlowTests/testPreheatAndStop",
    "PhoneFlowTests/testSplitSidesSaysWhatToSetUpFirst",
    "PhoneScreensTests/testBedCheckin",
    "PhoneScreensTests/testBedControlManual",
    "PhoneScreensTests/testBedReport",
    "PhoneScreensTests/testBedSetup",
    "PhoneScreensTests/testBedWindDown",
    "PhoneScreensTests/testDataTrends",
    "PhoneScreensTests/testHomeAlarmRinging",
    "PhoneScreensTests/testHomeEvening",
    "PhoneScreensTests/testHomeMorning",
    "PhoneScreensTests/testNightTimeline",
    "PhoneScreensTests/testPulseCheck",
    "PhoneScreensTests/testRightNowThroughTheDay",
    "PhoneScreensTests/testTodayClock",
    "PhoneScreensTests/testTodayRest",
    "QuickLogFlowTests/testNotificationSwitchReachesTheBox",
    "SettingsScreensTests/testYourData",
]

IPHONE_2 = [
    "PhoneFlowTests/testAlarmFromRingingToUp",
    "PhoneFlowTests/testAutoLimitSwitch",
    "PhoneFlowTests/testCheckin",
    "PhoneFlowTests/testDialChangeShowsTheHoldingLine",
    "PhoneFlowTests/testMorningLimitStepper",
    "PhoneScreensTests/testAlarmEditor",
    "PhoneScreensTests/testBedControl",
    "PhoneScreensTests/testBedPlan",
    "PhoneScreensTests/testBedSessionNight",
    "PhoneScreensTests/testCantSleep",
    "PhoneScreensTests/testDataBiomarkers",
    "PhoneScreensTests/testExperiments",
    "PhoneScreensTests/testHealth",
    "PhoneScreensTests/testHomeDay",
    "PhoneScreensTests/testLastNight",
    "PhoneScreensTests/testSleepTab",
    "PhoneScreensTests/testSystem",
    "PhoneScreensTests/testSystemNights",
    "PhoneScreensTests/testTodayIntake",
    "PhoneScreensTests/testTodayYourDay",
    "QuickLogFlowTests/testLogAMealAndUndo",
]

#: ~15 minutes a lane: the screens and flows that matter most (``--set quick``)
QUICK_IPHONE = [
    "PhoneScreensTests/testHomeDay",              # home
    "PhoneFlowTests/testDialTaps",                # change the temperature
    "PhoneFlowTests/testAlarmFromRingingToUp",    # alarm
    "PhoneScreensTests/testSleepTab",             # the Data tab opens
    "PhoneScreensTests/testSettings",             # Settings opens
]
QUICK_WATCH = ["WatchScreensTests/testWatchDay"]  # the Watch's home


def _iphone(shard, only="", skip="", kit="", limit=100):
    return {"shard": shard, "mode": "uitest", "kit": kit, "only": only, "skip": skip,
            "history": 60, "limit": limit}


def matrix(test_set: str = "all", only: str = "") -> list:
    """The ``include`` list of the workflow's matrix."""
    only = ",".join(p.strip() for p in only.split(",") if p.strip())
    lanes = [{"shard": "glitch", "mode": "uitest", "kit": "1", "only": GLITCH, "skip": "",
              "history": 0, "limit": 40}]
    if only:                                  # asked for by name: one iPhone lane, those tests
        lanes.append(_iphone("iphone", only=only, skip=GLITCH, kit="1", limit=200))
    elif test_set == "quick":
        lanes.append(_iphone("iphone-quick", only=",".join(QUICK_IPHONE), limit=40))
    else:
        named = IPHONE_1 + IPHONE_2
        lanes += [_iphone("iphone-1", only=",".join(IPHONE_1)),
                  _iphone("iphone-2", only=",".join(IPHONE_2)),
                  _iphone("iphone-3", skip=",".join([GLITCH] + named), kit="1")]
    lanes.append({"shard": "watch", "mode": "watchuitest", "kit": "",
                  "only": ",".join(QUICK_WATCH) if test_set == "quick" else "", "skip": "",
                  "history": 0, "limit": 100})
    return lanes


# --------------------------------------------------------------------------- check
_CLASS = re.compile(r"^\s*(?:(?:public|final|private|internal)\s+)*(class|extension)\s+(\w+)\s*(?::\s*(\w+))?")
_TEST = re.compile(r"^\s*(?:(?:public|final|internal|override|@MainActor)\s+)*func\s+(test\w*)\s*\(\s*\)")


def _scan(folder: str):
    """``({class: superclass}, [(class, testMethod)])`` for the Swift files under ``folder``."""
    parents, methods = {}, []
    for dirpath, _, files in os.walk(folder):
        for name in sorted(files):
            if not name.endswith(".swift"):
                continue
            current = None
            with open(os.path.join(dirpath, name), encoding="utf-8") as fh:
                for line in fh:
                    m = _CLASS.match(line)
                    if m and m.group(2) != "func":
                        current = m.group(2)
                        if m.group(1) == "class":
                            parents[current] = m.group(3)
                    m = _TEST.match(line)
                    if m and current:
                        methods.append((current, m.group(1)))
    return parents, methods


def swift_tests(folder: str, *shared: str) -> list:
    """``Class/testName`` for every XCTest method under ``folder``; ``shared`` folders are read
    for the base classes only (the Watch target compiles UITests/Crawler.swift too)."""
    parents, methods = _scan(folder)
    for extra in shared:
        parents = {**_scan(extra)[0], **parents}

    def is_test_class(cls):
        seen = set()
        while cls and cls not in seen:
            if cls == "XCTestCase":
                return True
            seen.add(cls)
            cls = parents.get(cls)
        return False

    return sorted({f"{c}/{t}" for c, t in methods if is_test_class(c)})


def selected(lane: dict, tests: list) -> list:
    """What xcodebuild's -only-testing / -skip-testing leave of ``tests`` for this lane."""
    def hit(test, names):
        return any(test == n or test.startswith(n + "/") for n in names)
    only = [n for n in lane["only"].split(",") if n]
    skip = [n for n in lane["skip"].split(",") if n]
    return [t for t in tests if (not only or hit(t, only)) and not hit(t, skip)]


def check(root: str = ROOT) -> list:
    """Problems, empty when every iPhone and Watch UI test runs in exactly one lane."""
    problems = []
    phone = swift_tests(os.path.join(root, "ios", "UITests"))
    watch = swift_tests(os.path.join(root, "ios", "WatchUITests"),
                        os.path.join(root, "ios", "UITests"))
    if not phone or not watch:
        return ["no UI tests found: has ios/UITests or ios/WatchUITests moved?"]
    lanes = matrix()
    for tests, mode in ((phone, "uitest"), (watch, "watchuitest")):
        for t in tests:
            where = [lane["shard"] for lane in lanes if lane["mode"] == mode and t in selected(lane, tests)]
            if len(where) != 1:
                problems.append(f"{t} runs in {len(where)} lanes {where}")
    for name, names, tests in (("IPHONE_1", IPHONE_1, phone), ("IPHONE_2", IPHONE_2, phone),
                               ("QUICK_IPHONE", QUICK_IPHONE, phone), ("QUICK_WATCH", QUICK_WATCH, watch)):
        problems += [f"{name} names a test that does not exist: {n}" for n in names if n not in tests]
        problems += [f"{name} names {n} twice" for n in sorted(set(names)) if names.count(n) > 1]
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="The UI test lanes.")
    ap.add_argument("command", choices=["check", "matrix"])
    ap.add_argument("--set", dest="test_set", choices=["all", "quick"], default="all")
    ap.add_argument("--only", default="")
    a = ap.parse_args(argv)
    if a.command == "matrix":
        print(json.dumps(matrix(a.test_set or "all", a.only), separators=(",", ":")))
        return 0
    problems = check()
    for p in problems:
        print(f"::error::{p}")
    if not problems:
        print("every UI test runs in exactly one lane")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
