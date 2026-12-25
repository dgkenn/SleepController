"""The self-updater runs the replay gate before an update goes live (scripts/windows-watchdog.ps1,
sleepctl/eval/update_gate.py): a FAIL puts the running commit back on disk and is not retried at
once; a gate that is missing, crashes or overruns lets the update through.

The script is checked as source everywhere; where PowerShell is installed (``pwsh`` on PATH or
in $PWSH) the real functions are also run against a throwaway git repository."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PS = (ROOT / "scripts" / "windows-watchdog.ps1").read_text(encoding="utf-8").replace("\r\n", "\n")
PWSH = os.environ.get("PWSH") or shutil.which("pwsh")


def _fn(name: str) -> str:
    body = PS[PS.index(f"function {name}"):]
    return body[:body.index("\n}\n") + 3]


def test_the_gate_runs_after_the_new_code_and_before_the_restart_and_is_bounded():
    update = _fn("Handle-UpdateRequest")
    assert update.index("reset --hard") < update.index("Invoke-ReplayGate") \
        < update.index('-Value "all"')
    assert "Invoke-DeployRollback" in update and "-BeforeRestart" in update
    gate = _fn("Invoke-ReplayGate")
    assert "WaitForExit($script:replayTimeoutS * 1000)" in gate and "taskkill /T /F" in gate
    assert "$null = $p.Handle" in gate                 # PowerShell 5.1's ExitCode
    budget = int(re.search(r"\$script:replayBudgetS = (\d+)", PS).group(1))
    assert budget < int(re.search(r"\$script:replayTimeoutS = (\d+)", PS).group(1)) <= 180


STUB = """
import json, os, sys, time
mode = open(os.path.join(os.path.dirname(__file__), "mode.txt")).read().strip()
out = sys.argv[sys.argv.index("--result") + 1]
def say(verdict, rules):
    open(out, "w").write(json.dumps({"verdict": verdict, "rules": rules, "counts": {}}))
if mode == "hang":
    time.sleep(60)
if mode == "crash":
    raise RuntimeError("boom")
if mode == "bad-call":
    sys.exit(2)                      # exit code 2 without a verdict: not a FAIL
say(mode, ["warmer_than_fled"] if mode == "FAIL" else [])
sys.exit({"PASS": 0, "WARN": 1, "FAIL": 2}[mode])
"""


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def _box(tmp_path, mode):
    """A checkout one commit behind its origin; the new commit brings a gate that says ``mode``."""
    origin, box = tmp_path / "origin", tmp_path / "box"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "code.txt").write_text("old")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "old")
    _git(tmp_path, "clone", "-q", str(origin), str(box))
    ev = origin / "sleepctl" / "eval"
    ev.mkdir(parents=True)
    (ev / "update_gate.py").write_text(STUB)
    (ev / "mode.txt").write_text(mode)
    (origin / "code.txt").write_text("new")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "new")
    venv = box / ".venv" / "Scripts"
    venv.mkdir(parents=True)
    if os.name == "nt":              # as on the box: a real venv, whose python.exe is a launcher
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(box / ".venv")],
                       check=True)
    else:
        os.symlink(sys.executable, venv / "python.exe")
    (box / ".run").mkdir()
    (box / ".run" / "update.request").write_text("main")
    return origin, box


def _self_update(box):
    functions = "".join(_fn(n) for n in (
        "Get-HeadSha", "Read-ShaRecord", "Read-LastKnownGood", "Save-PendingRollback",
        "Write-UpdateResult", "Get-ReplayCrash", "Write-ReplayWarn", "Invoke-ReplayGate", "Handle-UpdateRequest",
        "Invoke-DeployRollback"))
    script = box.parent / "run.ps1"
    script.write_text(f"""
$Root = '{box}'
$run = Join-Path $Root '.run'
function Log($m) {{ Add-Content -Path (Join-Path $run 'watchdog.log') -Value $m }}
function Write-Alert($m) {{ Log "ALERT $m" }}
$script:updateRequestFile = Join-Path $run 'update.request'
$script:updateResultFile = Join-Path $run 'update.result'
$script:restartRequestFile = Join-Path $run 'restart.request'
$script:webBuildRequestFile = Join-Path $run 'webbuild.request'
$script:pendingRollbackFile = Join-Path $run 'pending-rollback.json'
$script:deployFailedFile = Join-Path $run 'deploy-failed.json'
$script:lkgFile = Join-Path $run 'last-known-good.json'
$script:replayResultFile = Join-Path $run 'replay-gate.result'
$script:updateBranchAllowlist = '^[A-Za-z0-9._/-]+$'
$script:pendingRollback = $null
$script:replayBudgetS = 3
$script:replayTimeoutS = 5
{functions}
Handle-UpdateRequest
""", encoding="utf-8")
    env = dict(os.environ, DOTNET_SYSTEM_GLOBALIZATION_INVARIANT="1")
    env.pop("SLEEPCTL_DB", None)
    subprocess.run([PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                   env=env, check=True, capture_output=True, timeout=90)
    run = box / ".run"
    result = json.loads((run / "update.result").read_text(encoding="utf-8-sig"))
    return run, result


needs_pwsh = pytest.mark.skipif(not PWSH, reason="needs PowerShell")


@needs_pwsh
def test_a_replay_fail_puts_the_running_commit_back_and_is_not_redeployed(tmp_path):
    origin, box = _box(tmp_path, "FAIL")
    old = _git(box, "rev-parse", "HEAD")
    run, result = _self_update(box)
    assert _git(box, "rev-parse", "HEAD") == old and (box / "code.txt").read_text() == "old"
    assert result["replay_verdict"] == "FAIL" and result["restarted"] is False
    assert not (run / "restart.request").exists()
    assert not (run / "pending-rollback.json").exists()
    failed = json.loads((run / "deploy-failed.json").read_text(encoding="utf-8-sig"))
    assert failed["sha"] == _git(origin, "rev-parse", "HEAD")    # Check-AutoUpdate skips it


@needs_pwsh
@pytest.mark.parametrize("mode,verdict,rule", [
    ("PASS", "PASS", None), ("WARN", "WARN", None), ("crash", "WARN", "gate_crash"),
    ("bad-call", "WARN", "gate_crash"), ("hang", "WARN", "gate_timeout")])
def test_anything_but_a_real_fail_lets_the_update_through(tmp_path, mode, verdict, rule):
    origin, box = _box(tmp_path, mode)
    run, result = _self_update(box)
    assert _git(box, "rev-parse", "HEAD") == _git(origin, "rev-parse", "HEAD")
    assert result["replay_verdict"] == verdict and result["restarted"] is True
    assert (run / "restart.request").read_text().strip() == "all"
    if rule:
        saved = json.loads((run / "replay-gate.result").read_text(encoding="utf-8-sig"))
        assert saved["rules"][0] == rule
        # what ended it, by type name only: the message ("boom") stays on the computer
        assert saved["rules"][1:] == {"crash": ["runtimeerror"],
                                      "bad-call": ["unknown_error"]}.get(mode, [])
