"""The troubleshooting tools for a new Claude session (scripts/claude). All data is synthetic."""

from __future__ import annotations

import copy
import glob
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, "scripts", "claude")
NOW = datetime(2030, 3, 10, 14, 0, tzinfo=timezone.utc)


def _load(name):
    spec = importlib.util.spec_from_file_location(f"claude_{name}", os.path.join(TOOLS, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


triage = _load("triage")
shards = _load("ui_shards")


def stamp(minutes=0, now=NOW):
    return (now - timedelta(minutes=minutes)).isoformat()


def healthy(now=NOW):
    return {
        "generated_utc": stamp(2, now), "verdict": "HEALTHY",
        "version": {"sha": "abc1234", "branch": triage.DEPLOY_BRANCH},
        "checks": [{"id": "api", "title": "API", "status": "ok", "detail": "up"},
                   {"id": "calendar", "title": "Calendar", "status": "info",
                    "detail": "no calendar configured"}],
        "playbook_matches": [],
        "preflight": {"available": True, "verdict": "GO", "blocking": [], "degraded": []},
        "controller": {"bed_delivery": {"state": "ok"}, "bed_alarm": {"state": "off_tonight"},
                       "pod": {"online": True, "has_water": True, "needs_priming": False,
                               "sensor_connected": True},
                       "bed_report": {"night": "2030-03-09", "asked": 3, "reached": 3, "missed": 0,
                                      "slow": 0},
                       "staging_trust": {"trusted": True}},
        "wearable": {"verdict": "watch_idle", "hr_stage": {"age_s": 3600}, "watch_problem": None},
        "apple_health": {"last_received": stamp(60, now), "recent_uploads": [{"error": None}]},
        "staging_consensus": {"fitted": stamp(300, now)},
        "replay_gate": {"verdict": "PASS"},
        "app_crashes": {"last_7_days": 0, "recent": []},
        "biomarkers": {"coverage": {"days_stored": 3}},
        "data_center": {"eight_backfill": {"errors": 0}},
        "learning_program": {"comfort_correlates": {"comfort_error": {"best": None}}},
    }


def night(hr_share=1.0, ticks=200):
    return {"raw_samples": [{"controller_state": "maintenance",
                             "heart_rate": 60 if i < hr_share * ticks else None}
                            for i in range(ticks)]}


def ci_run(conclusion, branch=None, name="iOS app", rid=1):
    return {"id": rid, "name": name, "head_branch": branch or triage.DEPLOY_BRANCH,
            "head_sha": "abc12345", "conclusion": conclusion, "created_at": stamp(30)}


def ctx(health=None, **kw):
    kw.setdefault("nights", {"2030-03-09": night()})
    kw.setdefault("ci", [ci_run("success")])
    kw.setdefault("deploy", {"sha": "abc1234" + "0" * 33, "committed": NOW - timedelta(hours=5)})
    return triage.Ctx(healthy() if health is None else health, now=NOW, **kw)


def test_healthy_report_has_no_issues():
    result = triage.evaluate(ctx())
    assert result["findings"] == []
    assert "bed delivery" in result["fine"] and "CI" in result["fine"]
    # nothing published for these: said so, not called fine
    assert "weekly scorecard" in result["not_checked"]
    assert "weekly scorecard" not in result["fine"]
    assert "No issues found." in triage.render(result)


def _set(path, value):
    def change(h):
        node = h
        for k in path[:-1]:
            node = node[k]
        node[path[-1]] = value
    return change


HEALTH_BREAKS = [
    ("health report", _set(["generated_utc"], stamp(240)), "stale"),
    ("deployed version", _set(["version", "sha"], "fff0000"), "not running"),
    ("daemon and checks", _set(["checks"], [{"id": "web", "status": "fail", "detail": "down"}]), "web"),
    ("daemon and checks", _set(["verdict"], "DEGRADED"), "DEGRADED"),
    ("known problems", _set(["playbook_matches"], [{"id": "db_locked"}]), "db_locked"),
    ("preflight", _set(["preflight", "verdict"], "NO_GO"), "NO_GO"),
    ("bed delivery", _set(["controller", "bed_delivery"], {"state": "failed"}), "did not take"),
    ("bed delivery", _set(["controller", "bed_report", "missed"], 2), "missed 2"),
    ("bed delivery", _set(["controller", "pod", "has_water"], False), "out of water"),
    ("alarm", _set(["controller", "bed_alarm"], {"state": "still_on"}), "still armed"),
    ("Watch stream", _set(["wearable", "hr_stage"], {"age_s": 8 * 86400}), "No live heart rate"),
    ("Watch stream", _set(["wearable", "watch_problem"], {"note": "no permission"}), "why"),
    ("Apple Health sync", _set(["apple_health", "last_received"], stamp(60 * 50)), "stopped syncing"),
    ("sleep staging", _set(["controller", "staging_trust"], {"trusted": False, "reason": "x"}),
     "not trusted"),
    ("sleep staging", _set(["staging_consensus", "fitted"], stamp(60 * 100)), "refitted"),
    ("replay gate", _set(["replay_gate", "verdict"], "FAIL"), "FAIL"),
    ("errors in the report", _set(["biomarkers", "last_error"], "store: OperationalError"),
     "biomarkers.last_error"),
    ("errors in the report", _set(["apple_health", "recent_uploads"], [{"error": "ValueError"}]),
     "recent_uploads"),
    ("errors in the report", _set(["new_block"], {"fit_error": "KeyError"}), "new_block.fit_error"),
    ("iPhone crashes", _set(["app_crashes"], {"last_7_days": 1, "recent": [{"build": "7"}]}),
     "crashed 1"),
    ("tonight's check", _set(["evening_check"], {"checked_at": stamp(5), "ok": False,
                                                 "states": {"watch": "warn", "bed": "ok"}}), "watch"),
    ("look-ahead steering", _set(["controller", "look_ahead"], {"moves": {
        "protect": {"status": "off", "why": "it woke you"}, "ahead_rem": {"status": "watch"}}}),
     "switched off: 1"),
    ("tonight's check", _set(["evening_check"], {"checked_at": stamp(5), "items": [
        {"key": "bed", "state": "fail", "title": "Bed"}]}), "Tonight's check: Bed"),
    ("weekly scorecard", _set(["scorecard"], {"items": [{"label": "Awakenings", "change": "worse"}]}),
     "Awakenings"),
]


@pytest.mark.parametrize("area,change,words", HEALTH_BREAKS,
                         ids=[f"{a}-{i}" for i, (a, _, _) in enumerate(HEALTH_BREAKS)])
def test_each_rule_fires(area, change, words):
    health = copy.deepcopy(healthy())
    change(health)
    found = [f for f in triage.evaluate(ctx(health))["findings"] if f["area"] == area]
    assert found, area
    assert any(words in f["what"] for f in found), [f["what"] for f in found]
    for f in found:
        assert f["evidence"] and f["cause"] and f["files"] and f["test"] and f["run"]


def test_rules_from_nights_ci_and_events():
    r = triage.evaluate(ctx(nights={"2030-03-09": night(0.05)}))
    assert r["findings"][0]["area"] == "heart-rate coverage"
    assert r["findings"][0]["level"] == "CRITICAL"
    # an old bad night behind a good one is only a notice
    r = triage.evaluate(ctx(nights={"2030-03-09": night(), "2030-03-08": night(0.05)}))
    assert [f["level"] for f in r["findings"]] == ["NOTICE"]
    # --night judges that night only
    two = {"2030-03-09": night(), "2030-03-08": night(0.05)}
    assert triage.evaluate(ctx(nights=two, night="2030-03-09"))["findings"] == []

    r = triage.evaluate(ctx(ci=[ci_run("failure", rid=9)]))
    assert r["findings"][0]["level"] == "CRITICAL" and "runs/9/" in r["findings"][0]["run"]
    # a later success, or a cancelled run, clears or ignores it
    old = dict(ci_run("failure"), created_at=stamp(600))
    assert triage.evaluate(ctx(ci=[old, ci_run("success")]))["findings"] == []
    assert triage.evaluate(ctx(ci=[ci_run("cancelled"), ci_run("success")]))["findings"] == []

    events = [{"level": "error", "code": "bed_write", "ts": stamp(10)}]
    r = triage.evaluate(ctx(extras={"events": events, "usage": {"last_error": "OSError"}}))
    assert {f["area"] for f in r["findings"]} == {"events", "errors in the report"}


def test_worst_first():
    health = healthy()
    health["controller"]["bed_delivery"] = {"state": "failed"}
    health["replay_gate"] = {"verdict": "WARN"}
    health["apple_health"]["last_received"] = stamp(60 * 50)
    levels = [f["severity"] for f in triage.evaluate(ctx(health))["findings"]]
    assert levels == sorted(levels, reverse=True) and levels[0] == 3 and levels[-1] == 1


GARBAGE = [
    None, {}, [], "text", 5,
    {"generated_utc": "yesterday", "checks": "no", "controller": [], "wearable": "x",
     "apple_health": 3, "app_crashes": {"last_7_days": "many"}, "preflight": [1],
     "playbook_matches": {"a": 1}, "version": "v", "staging_consensus": None},
    {"checks": [None, 4, {"status": "fail"}], "controller": {"bed_report": "x", "pod": 1},
     "app_crashes": {"last_7_days": 2, "recent": "x"}},
]


@pytest.mark.parametrize("garbage", GARBAGE, ids=range(len(GARBAGE)))
def test_empty_or_garbage_report_does_not_crash(garbage):
    r = triage.evaluate(triage.Ctx(garbage, nights={"2030-03-09": "junk"}, extras={"events": 7},
                                   ci=[None, {}], now=NOW))
    assert triage.render(r)
    assert not any("rule" in f["what"] and "failed" in f["what"] for f in r["findings"])


def test_offline_file(tmp_path):
    path = tmp_path / "health.json"
    path.write_text("not json {")
    run = [sys.executable, os.path.join(TOOLS, "triage.py"), "--file", str(path), "--json"]
    out = json.loads(subprocess.run(run, capture_output=True, text=True, check=True).stdout)
    assert out["findings"][0]["what"] == "No health report could be read"
    path.write_text(json.dumps(healthy(datetime.now(timezone.utc))))
    out = json.loads(subprocess.run(run, capture_output=True, text=True, check=True).stdout)
    assert out["findings"] == []


def test_every_path_named_by_a_rule_exists():
    named = [p for _, _, play in triage.RULES for p in play["files"]]
    named += [p for files, _ in triage.CHECK_FILES.values() for p in files]
    named += [p for files, _ in triage.ERROR_FILES.values() for p in files]
    tests = [play["test"] for _, _, play in triage.RULES]
    tests += [t for _, t in triage.CHECK_FILES.values()] + [t for _, t in triage.ERROR_FILES.values()]
    named += [w for t in tests if t.startswith("pytest") for w in t.split()[1:]]
    assert [p for p in named if not os.path.exists(os.path.join(ROOT, p))] == []


@pytest.mark.parametrize("doc", [".claude/skills/troubleshoot/SKILL.md", "docs/KNOWN_ISSUES.md"])
def test_every_path_named_by_the_docs_exists(doc):
    import re
    with open(os.path.join(ROOT, doc), encoding="utf-8") as fh:
        text = fh.read()
    paths = re.findall(r"`((?:dashboard|tests|ios|sleepctl|scripts|docs|ops|\.github)/[^` ]*)`", text)
    assert paths and [p for p in paths if not glob.glob(os.path.join(ROOT, p))] == []


# --------------------------------------------------------------------------- UI test lanes
def test_every_ui_test_runs_in_exactly_one_lane():
    assert shards.check() == []


def _fake_ios(tmp_path, extra=""):
    for folder in ("UITests", "WatchUITests"):
        shutil.copytree(os.path.join(ROOT, "ios", folder), tmp_path / "ios" / folder)
    if extra:
        (tmp_path / "ios" / "UITests" / "New.swift").write_text(extra)
    return str(tmp_path)


def test_a_new_ui_test_lands_in_the_catch_all_lane(tmp_path):
    root = _fake_ios(tmp_path, "final class BrandNewTests: CrawlTestCase {\n    func testNew() {}\n}\n"
                               "extension PhoneFlowTests {\n    func testAlsoNew() {}\n}\n")
    tests = shards.swift_tests(os.path.join(root, "ios", "UITests"))
    assert {"BrandNewTests/testNew", "PhoneFlowTests/testAlsoNew"} <= set(tests)
    for name in ("BrandNewTests/testNew", "PhoneFlowTests/testAlsoNew"):
        assert [l["shard"] for l in shards.matrix()
                if l["mode"] == "uitest" and name in shards.selected(l, tests)] == ["iphone-3"]
    assert shards.check(root) == []


def test_a_renamed_ui_test_is_noticed(tmp_path, monkeypatch):
    monkeypatch.setattr(shards, "IPHONE_1", shards.IPHONE_1 + ["PhoneFlowTests/testGone"])
    assert any("does not exist" in p for p in shards.check())


def test_quick_and_only_lanes():
    quick = shards.matrix("quick")
    assert [l["shard"] for l in quick] == ["glitch", "iphone-quick", "watch"]
    asked = shards.matrix("all", " PhoneFlowTests/testDialTaps ,")
    assert [l["shard"] for l in asked] == ["glitch", "iphone", "watch"]
    assert asked[1]["only"] == "PhoneFlowTests/testDialTaps"


def test_workflow_asks_the_script_for_its_lanes():
    yaml = pytest.importorskip("yaml")
    with open(os.path.join(ROOT, ".github", "workflows", "ios.yml"), encoding="utf-8") as fh:
        flow = yaml.safe_load(fh)
    ui = flow["jobs"]["ui"]
    assert ui["name"].startswith("ui (") and ui["strategy"]["max-parallel"] == 2
    assert ui["needs"] == "plan" and "needs.plan.outputs.lanes" in ui["strategy"]["matrix"]["include"]
    inputs = flow[True]["workflow_dispatch"]["inputs"]          # YAML reads "on" as true
    assert set(inputs) == {"only", "set"} and inputs["set"]["options"] == ["all", "quick"]


# --------------------------------------------------------------------------- shell scripts
@pytest.mark.skipif(not shutil.which("bash") or os.name == "nt", reason="needs bash")
@pytest.mark.parametrize("script", sorted(glob.glob(os.path.join(TOOLS, "*.sh"))), ids=os.path.basename)
def test_shell_scripts_parse(script):
    subprocess.run(["bash", "-n", script], check=True)


@pytest.fixture
def box(tmp_path):
    """A throwaway GitHub (bare repo), a clone with the scripts, and a fake ``gh``."""
    if os.name == "nt" or not shutil.which("bash"):
        pytest.skip("needs bash")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@invalid", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@invalid", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env.pop("DRY_RUN", None)
    origin, work = str(tmp_path / "origin.git"), tmp_path / "work"

    def git(*args, cwd=work):
        return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(name, data):
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))

    def commit(message):
        git("add", "-A")
        git("commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q", "--bare", origin, cwd=tmp_path)
    git("init", "-q", str(work), cwd=tmp_path)
    git("remote", "add", "origin", origin)
    shutil.copytree(TOOLS, work / "scripts" / "claude", ignore=shutil.ignore_patterns("__pycache__"))
    write("ops/freeze.json", {"from": "2000-01-01", "to": "2000-01-02"})
    write("ops/changes.json", [])
    base = commit("base")
    git("checkout", "-qb", "claude/glitch-test")
    write("a.txt", "a")
    first = commit("first")
    deployed = git("commit-tree", first + "^{tree}", "-p", base, "-p", first, "-m", "deploy")
    write("a.txt", "b")
    write("ops/changes.json", [{"date": "2030-03-10", "text": "something"}])
    good = commit("second")

    def health(in_session=False, age_min=1):
        keep = git("rev-parse", "--abbrev-ref", "HEAD")
        git("checkout", "-q", "--orphan", "h")
        git("rm", "-qrf", "--cached", ".")
        (work / "latest.json").write_text(json.dumps(
            {"generated_utc": (datetime.now(timezone.utc) - timedelta(minutes=age_min)).isoformat(),
             "wearable": {"used": {"in_session": in_session}}}))
        git("add", "latest.json")
        git("commit", "-qm", "health")
        git("push", "-qf", "origin", "h:health")
        git("checkout", "-qf", keep)
        git("branch", "-qD", "h")

    git("push", "-q", "origin", "claude/glitch-test", f"{deployed}:refs/heads/{triage.DEPLOY_BRANCH}")
    health()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text('#!/bin/sh\necho "${GREEN:-2}"\n')
    (bin_dir / "gh").chmod(0o755)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    (tmp_path / "msg.txt").write_text("Merge: a change\n")

    class Box:
        pass

    b = Box()
    b.git, b.write, b.commit, b.health = git, write, commit, health
    b.base, b.deployed, b.good, b.env = base, deployed, good, env
    b.deployed_head = lambda: git("ls-remote", "origin", f"refs/heads/{triage.DEPLOY_BRANCH}").split()[0]

    def deploy(*args, commit_=None, **more):
        return subprocess.run(
            ["bash", str(work / "scripts" / "claude" / "deploy_box.sh"), "-m", str(tmp_path / "msg.txt"),
             *args, commit_ or good], env=dict(env, **more), capture_output=True, text=True)

    b.deploy = deploy
    return b


def _refused(box, result, words):
    assert result.returncode == 1 and words in result.stderr, result.stdout + result.stderr
    assert box.deployed_head() == box.deployed


def test_deploy_refuses(box):
    expect = ("--expect", box.deployed)
    _refused(box, box.deploy(), "we left it at")                      # nothing recorded yet
    _refused(box, box.deploy("--expect", box.base), "not --expect")
    _refused(box, box.deploy(*expect, GREEN="1"), "checks not both green")
    _refused(box, box.deploy(*expect, commit_=box.base), "does not contain")
    box.health(in_session=True)
    _refused(box, box.deploy(*expect), "in bed")
    box.health(age_min=30)
    _refused(box, box.deploy(*expect), "stale")
    box.health()
    stray = box.git("commit-tree", box.good + "^{tree}", "-p", box.good, "-m", "not on the branch")
    _refused(box, box.deploy(*expect, commit_=stray), "is not on claude/glitch-test")


def test_deploy_refuses_in_a_freeze_and_without_a_change_entry(box):
    expect = ("--expect", box.deployed)
    box.write("ops/changes.json", [])
    bare = box.commit("no entry")
    box.git("push", "-q", "origin", "HEAD:claude/glitch-test")
    _refused(box, box.deploy(*expect, commit_=bare), "no new entry")
    box.write("ops/freeze.json", {"from": "2000-01-01", "to": "2999-01-01"})
    _refused(box, box.deploy(*expect), "feature freeze")
    _refused(box, box.deploy(*expect, "--fix", ""), "needs a reason")
    # --fix passes the freeze and the entry, nothing else
    box.health(in_session=True)
    _refused(box, box.deploy(*expect, "--fix", "bed stays on"), "in bed")
    box.health()
    assert box.deploy(*expect, "--fix", "bed stays on", commit_=bare).returncode == 0
    assert "Fix: bed stays on" in box.git("log", "-1", "--format=%B", box.deployed_head())


def test_deploy_dry_run_then_real(box):
    dry = box.deploy("--dry-run", "--expect", box.deployed)
    assert dry.returncode == 0 and "DRY RUN" in dry.stdout and box.deployed_head() == box.deployed
    real = box.deploy("--expect", box.deployed)
    assert real.returncode == 0 and "SENT" in real.stdout, real.stdout + real.stderr
    head = box.deployed_head()
    assert box.git("rev-parse", head + "^1", head + "^2").split() == [box.deployed, box.good]
    # it remembers where it left the branch
    again = box.deploy("--dry-run", "--fix", "again")
    assert "we left it at" not in again.stderr


def test_the_box_keeps_connections_open_longer_than_the_app_polls():
    """uvicorn closes an idle connection after 5 s, the app's own poll interval: a press sent at
    that moment was lost (snooze, iPhone lane, 2026-12-31)."""
    import pathlib
    import re
    scripts = pathlib.Path(__file__).resolve().parent.parent / "scripts"
    for name in ("windows-dashboard.ps1", "windows-watchdog.ps1"):
        text = (scripts / name).read_text(encoding="utf-8-sig")
        starts = re.findall(r'"uvicorn","app\.main:app"[^)]*', text)
        assert starts, name
        for line in starts:
            m = re.search(r'"--timeout-keep-alive","(\d+)"', line)
            assert m and int(m.group(1)) >= 60, name
