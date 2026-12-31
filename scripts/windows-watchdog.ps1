# SleepController -- always-on WATCHDOG (Windows).
# Starts the API + control daemon + web PWA, then supervises them forever: any process that
# dies is restarted within ~15s. Designed to be launched at boot by a Scheduled Task
# (see windows-always-on.ps1). Survives crashes; the Scheduled Task survives reboots.
#
# Uses the PRODUCTION web server (next start) -- far more stable for 24/7 than `next dev`.
$ErrorActionPreference = "Continue"
$Root = Join-Path $HOME "SleepController"
Set-Location $Root

$run = Join-Path $Root ".run"
New-Item -ItemType Directory -Force -Path $run | Out-Null
function Log($msg) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    $wlog = Join-Path $run "watchdog.log"
    # Roll watchdog.log once it passes ~10MB. It's APPEND-only (Add-Content) and otherwise never
    # truncated, so on an always-on box it would grow unbounded and eventually fill the disk that
    # also holds the SQLite DB. Keep exactly one rolled generation (watchdog.log.1). Guarded so a
    # rotation hiccup can never stop us from logging the line itself.
    try {
        $wi = Get-Item -Path $wlog -ErrorAction SilentlyContinue
        if ($wi -and $wi.Length -gt 10MB) {
            Move-Item -Path $wlog -Destination "$wlog.1" -Force -ErrorAction SilentlyContinue
        }
    } catch {}
    Add-Content -Path $wlog -Value $line
    Write-Host $line
}

Log "watchdog starting (root=$Root)"
# Record WHICH code this process is running so the API can tell a stale watchdog (file updated,
# process not) from a current one and ask it to restart -- see dashboard/api/app/watchdog_code.py.
try {
    $selfHash = (Get-FileHash -Path $PSCommandPath -Algorithm SHA256).Hash
    Set-Content -Path (Join-Path $run "watchdog-code.hash") -Value $selfHash -Encoding ASCII
} catch { Log "WARN: could not record the watchdog code hash: $_" }

# --- restart-storm limiter + shared alert marker ---------------------------------------------
# Any single component that keeps dying and getting restarted is a sign of a real problem
# (bad env, crash loop, port fight) that a restart can't fix -- hammering it forever just burns
# the box and hides the real error. Track restart TIMESTAMPS per component; if a component is
# restarted more than $StormThreshold times within $StormWindowSeconds, STOP restarting it for
# $StormCooldownSeconds ("holding"), log a CRITICAL line, and write .run\watchdog.alert so a
# future remote-action / push-alert layer can surface it. After the cooldown we try once more;
# if it storms again it goes right back on hold. The marker is removed once nothing is holding.
$StormWindowSeconds = 300
$StormThreshold = 5
$StormCooldownSeconds = 300
$script:restartHistory = @{ api = @(); daemon = @(); web = @(); tailscale = @() }
$script:stormHold = @{ api = $null; daemon = $null; web = $null; tailscale = $null }
$script:alertFile = Join-Path $run "watchdog.alert"

function Write-Alert([string]$reason) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $reason
    Set-Content -Path $script:alertFile -Value $line -Encoding ASCII
}
function Clear-AlertIfNoneStorming {
    $now = Get-Date
    $anyHolding = $false
    foreach ($k in @($script:stormHold.Keys)) {
        if ($script:stormHold[$k] -ne $null -and $now -lt $script:stormHold[$k]) { $anyHolding = $true }
    }
    if (-not $anyHolding -and (Test-Path $script:alertFile)) {
        Remove-Item -Path $script:alertFile -Force -ErrorAction SilentlyContinue
        Log "all components healthy; cleared watchdog.alert"
    }
}
# A restart-storm alert describes in-memory state that this restart has just discarded, so at
# startup it is stale by construction: a component that storms again will re-raise it within
# five minutes, and one that does not (tailscale after 2026-09-18, which no longer storms at
# all) would otherwise hold the health report on DEGRADED indefinitely.
try {
    if (Test-Path $script:alertFile) {
        $stale = (Get-Content -Path $script:alertFile -Raw -ErrorAction Stop)
        if ($stale -match 'RESTART STORM') {
            Remove-Item -Path $script:alertFile -Force -ErrorAction SilentlyContinue
            Log "cleared a restart-storm alert left by the previous watchdog run ($($stale.Trim()))"
        }
    }
} catch {}
# Call once per restart DECISION for $component (i.e. right before you would otherwise restart
# it). Returns $true if the restart is allowed to proceed, $false if it's being held due to a
# storm. Handles cooldown expiry (one retry) and recording the attempt into the trailing window.
function Test-CanRestart([string]$component) {
    $now = Get-Date
    if ($script:stormHold[$component] -ne $null) {
        if ($now -lt $script:stormHold[$component]) { return $false }
        Log "$component cooldown elapsed; trying once more"
        $script:stormHold[$component] = $null
        $script:restartHistory[$component] = @()
    }
    $cutoff = $now.AddSeconds(-$StormWindowSeconds)
    $script:restartHistory[$component] = @($script:restartHistory[$component] | Where-Object { $_ -gt $cutoff })
    $script:restartHistory[$component] += $now
    $count = $script:restartHistory[$component].Count
    if ($count -gt $StormThreshold) {
        $winMin = [int]($StormWindowSeconds / 60)
        Log ("CRITICAL: RESTART STORM: {0} restarted {1} times in {2} min -- HOLDING, needs attention" -f $component, $count, $winMin)
        Write-Alert ("RESTART STORM: {0} restarted {1} times in {2} min" -f $component, $count, $winMin)
        $script:stormHold[$component] = $now.AddSeconds($StormCooldownSeconds)
        return $false
    }
    return $true
}
# Call when $component is observed healthy. Resets its storm-tracking state so a later blip
# starts counting fresh, and clears the shared alert file if nothing else is holding.
function Clear-StormState([string]$component) {
    if ($script:stormHold[$component] -ne $null -or $script:restartHistory[$component].Count -gt 0) {
        $script:stormHold[$component] = $null
        $script:restartHistory[$component] = @()
        Clear-AlertIfNoneStorming
    }
}

# --- remote-restart hook -----------------------------------------------------------------------
# A future remote-action endpoint drops a one-line flag file naming what to restart. The watchdog
# side of the protocol: each supervise iteration checks for it FIRST, stops the named component's
# process(es), deletes the flag, then lets the normal loop below notice it's down and restart it.
$script:restartRequestFile = Join-Path $run "restart.request"
function Stop-ComponentProcesses([string]$component) {
    switch ($component) {
        "api" {
            Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue |
                Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object {
                    Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
                }
            # Port-based cleanup above is a no-op for a STALE process that isn't (yet/anymore)
            # actually listening -- e.g. hung mid-startup, or dying just as Port-Alive sampled it
            # as down. That's exactly the case the main loop calls us in (Port-Alive already said
            # "not listening"), so without this a lingering api process can survive alongside a
            # freshly spawned one and both end up racing for port 8000. Match by command line
            # (interpreter-path-agnostic) the same way "daemon" below already does.
            Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
                Where-Object { $_.CommandLine -and $_.CommandLine -match 'uvicorn' -and $_.CommandLine -match 'app\.main:app' } |
                ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        }
        "web" {
            Get-NetTCPConnection -LocalPort 3000 -State Listen -ErrorAction SilentlyContinue |
                Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object {
                    Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
                }
            # Same reasoning as "api" above, for the node-based web process.
            Get-CimInstance Win32_Process -Filter "Name='node.exe'" -ErrorAction SilentlyContinue |
                Where-Object { $_.CommandLine -and $_.CommandLine -match 'next' -and $_.CommandLine -match 'start' } |
                ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        }
        "daemon" {
            Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
                Where-Object { $_.CommandLine -and $_.CommandLine -match 'run_daemon\.py' } |
                ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
            Clear-DaemonHeartbeat
        }
    }
}
# A daemon we just killed leaves a heartbeat a few seconds old, which reads as "alive" for the
# next 90 s: Ensure-Daemon waited that long before starting a replacement, and the smoke test 40 s
# after a restart judged the DEAD process's heartbeat and then saw the replacement start mid-test.
# Removing it lets Ensure-Daemon start the new daemon on the same tick.
function Clear-DaemonHeartbeat {
    Remove-Item -Path (Join-Path $run "daemon.heartbeat") -Force -ErrorAction SilentlyContinue
}
# --- watchdog self-restart --------------------------------------------------------------------
# The per-component restart above can cycle api/web/daemon but NOT the supervisor itself, so a
# change to THIS script (windows-watchdog.ps1) can't take effect remotely without a manual kill.
# Restart-Watchdog closes that gap. MECHANISM CHOSEN: exit non-zero and let the Scheduled Task
# ("SleepController" from windows-always-on.ps1: RestartCount 999 / 1-min RestartInterval,
# -MultipleInstances IgnoreNew) relaunch a fresh watchdog from disk.
#
# We deliberately do NOT Start-Process a replacement watchdog ourselves and exit 0. That would
# work once, but exit 0 reads to the Scheduled Task as "the action succeeded/finished", so the
# task would stop supervising -- silently disabling its RestartCount-999 crash-recovery safety
# net for every FUTURE watchdog crash until the next reboot, AND the self-spawned watchdog would
# no longer be the task-tracked process. Delegating to the task instead keeps that safety net
# fully intact and guarantees a single instance (IgnoreNew drops any overlapping trigger).
# Cost: api/daemon/web run unsupervised for up to ~1 min (the RestartInterval) -- acceptable,
# because they are independent Start-Process children that keep serving during the gap; the
# relaunched watchdog then adopts/cycles them onto the new code via its normal startup sweep.
function Restart-Watchdog {
    # Launch the replacement OURSELVES, then exit. Do NOT rely on the Scheduled Task to do it.
    #
    # The task is registered with -RestartCount 999 -RestartInterval 1m, which looks like it
    # covers this -- it does not. Those settings only apply to a task that FAILS TO RUN. When this
    # script exits non-zero on purpose, Task Scheduler records LastTaskResult=1, considers the
    # task COMPLETED, and never relaunches it. Demonstrated on 2026-08-05: the watchdog exited on
    # a restart.request=watchdog and the entire stack (api, web, and daemon supervision) stayed
    # down until the task was started by hand. That made every caller of this function a
    # permanent-outage button -- including scripts\verity-setup.ps1 and the auto-update rollback
    # path, i.e. exactly the recovery routes you most need to work unattended.
    #
    # Spawning the successor here makes the restart self-contained: it survives regardless of how
    # the task happens to be registered on a given machine. The 5-minute repetition trigger added
    # in windows-always-on.ps1 is the belt-and-braces backstop for the case where THIS fails too.
    $self = $PSCommandPath
    try {
        Start-Process -FilePath "powershell.exe" `
            -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                            "-File", $self) `
            -WindowStyle Hidden | Out-Null
        Log "watchdog self-restart: launched replacement from $self -- exiting (exit 1)"
    } catch {
        Log "watchdog self-restart: FAILED to launch replacement ($($_.Exception.Message)) -- exiting anyway; the Scheduled Task's 5-minute repetition trigger is the fallback"
    }
    exit 1
}
function Handle-RestartRequest {
    if (-not (Test-Path $script:restartRequestFile)) { return }
    $target = $null
    try { $target = (Get-Content -Path $script:restartRequestFile -Raw -ErrorAction Stop).Trim().ToLower() } catch {}
    Remove-Item -Path $script:restartRequestFile -Force -ErrorAction SilentlyContinue
    if (-not $target) { return }
    Log "restart requested: $target"
    switch ($target) {
        "all"    {
            Stop-ComponentProcesses "api"; Stop-ComponentProcesses "web"; Stop-ComponentProcesses "daemon"
            $script:daemonGraceUntil = (Get-Date)   # let Ensure-Daemon re-judge immediately, no grace wait
            # Re-arm the one-shot smoke test for EVERY full restart (not just the very first
            # watchdog-lifetime boot) -- a manual restart=all or a self-update deserves the same
            # end-to-end verification a fresh boot gets. Also what lets a self-update's rollback
            # safety net (Invoke-DeployRollback, via $script:pendingRollback) actually get checked.
            $script:smokeTestAt = (Get-Date).AddSeconds(40)
            $script:smokeTestDone = $false
            $script:smokeProbe = $null
            Log "restart=all: re-arming smoke test (will re-verify ~40s from now)"
        }
        "api"      { Stop-ComponentProcesses "api" }
        "web"      { Stop-ComponentProcesses "web" }
        "daemon"   { Stop-ComponentProcesses "daemon"; $script:daemonGraceUntil = (Get-Date) }
        "watchdog" { Restart-Watchdog }
        "self"     { Restart-Watchdog }
        default    { Log "restart requested: unknown target '$target' -- ignoring" }
    }
}

# --- remote self-update hook (Claude operator console) ----------------------------------------
# A token-gated API endpoint (POST /diag/action/update) writes .run\update.request containing a
# branch name (read server-side from DEPLOY_BRANCH, default "main") -- the API NEVER runs git or
# a shell itself, it only writes this one flag file. This is the watchdog side of that protocol:
# fetch + hard-reset THIS repo's checkout to origin/<branch> (never an arbitrary remote/URL --
# always this same, already-configured "origin"), validate the result, and only THEN trigger a
# normal restart via the EXISTING .run\restart.request mechanism (reused, not reimplemented --
# this function never kills a process itself). Defensive by construction: any failure here is
# logged as CRITICAL + raises .run\watchdog.alert, and the running system is left untouched (no
# restart) rather than risk restarting into a broken deploy. Whatever happens is recorded to
# .run\update.result for GET /diag/update-status to surface. PS 5.1 compatible (no ??, ?., etc).
$script:updateRequestFile = Join-Path $run "update.request"
$script:updateResultFile = Join-Path $run "update.result"
$script:updateBranchAllowlist = '^[A-Za-z0-9._/-]+$'
# Auto-rollback bookkeeping: set (below) after a self-update's git reset + restart-request
# succeed, to @{ priorSha; branch; deployedSha }; cleared as soon as it's acted on (rollback
# attempted) or the post-restart smoke test PASSES. Invoke-SmokeTest checks this on FAILURE and
# rolls back to the last-known-good commit (priorSha when none is recorded) -- see
# Invoke-DeployRollback.
$script:pendingRollback = $null
# PERSISTED because a self-update that changes THIS script now restarts the watchdog, and the
# rollback arming lives in process memory -- a fresh process would come up with no idea a deploy
# was on probation, silently disarming auto-rollback for exactly the updates that change the
# supervisor itself. Written when armed, cleared when the smoke test passes or a rollback runs.
$script:pendingRollbackFile = Join-Path $run "pending-rollback.json"
function Save-PendingRollback($rb) {
    try {
        if ($null -eq $rb) { Remove-Item -Path $script:pendingRollbackFile -Force -ErrorAction SilentlyContinue }
        else { ($rb | ConvertTo-Json -Depth 4) | Set-Content -Path $script:pendingRollbackFile -Encoding UTF8 }
    } catch { Log "WARN: could not persist pending rollback: $_" }
}
try {
    if (Test-Path $script:pendingRollbackFile) {
        $script:pendingRollback = (Get-Content -Path $script:pendingRollbackFile -Raw -Encoding UTF8 | ConvertFrom-Json)
        if ($script:pendingRollback) {
            Log "restored a pending deploy rollback for $($script:pendingRollback.priorSha) (watchdog restarted mid-probation)"
        }
    }
} catch { $script:pendingRollback = $null }

function Write-UpdateResult($record) {
    try {
        ($record | ConvertTo-Json -Depth 5) | Set-Content -Path $script:updateResultFile -Encoding UTF8
    } catch {
        Log "WARN: could not write update.result: $_"
    }
}

# --- replay gate: the new code against this box's own recorded nights, before it goes live --------
# python -m sleepctl.eval.update_gate runs the NEW daemon on a copy of the database, with a
# simulated clock and bed: no network, nothing sent to the Pod. Only a real verdict of FAIL (exit
# code 2 AND the result file saying so) holds the update back. A gate that is missing, crashes or
# overruns is a WARN and the update goes ahead: a bug in the gate must never stop a fix reaching
# the bed. .run\replay-gate.result holds verdict, counts and rule names only (it is published);
# the detail stays in .run\replay-gate.out. SLEEPCTL_REPLAY_GATE=0 in deploy\.env switches it off.
$script:replayResultFile = Join-Path $run "replay-gate.result"
$script:replayBudgetS = 150         # the gate stops itself here ...
$script:replayTimeoutS = 180        # ... and is killed here
function Get-ReplayCrash {
    # Which error ended the gate: the type name on the traceback's last line, never its message
    # (the result file is published).
    try {
        $last = @(Get-Content -Path (Join-Path $run "replay-gate.err") | Where-Object { $_ -match '^[A-Za-z_][\w.]*(:|$)' })[-1]
        if ($last -match '^(?:\w+\.)*([A-Za-z]{3,40})(:|$)') { return $Matches[1].ToLower() }
    } catch {}
    return "unknown_error"
}
function Write-ReplayWarn([string[]]$rule) {
    try {
        (@{ verdict = "WARN"; rules = @($rule); counts = @{} } | ConvertTo-Json) |
            Set-Content -Path $script:replayResultFile -Encoding ASCII
    } catch {}
    Log "WARN: replay gate: $($rule -join ',') -- the update goes ahead without it"
}
function Invoke-ReplayGate([string]$python) {
    try {
        if ($env:SLEEPCTL_REPLAY_GATE -eq "0") { return "SKIPPED" }
        Remove-Item -Path $script:replayResultFile -Force -ErrorAction SilentlyContinue
        if (-not (Test-Path (Join-Path $Root "sleepctl/eval/update_gate.py"))) {
            Write-ReplayWarn "gate_missing"
            return "WARN"
        }
        $argLine = '-m sleepctl.eval.update_gate --json --budget-s {0} --result "{1}" --baseline "{2}"' -f $script:replayBudgetS, $script:replayResultFile, (Join-Path $run "replay-gate.baseline")
        if ($env:SLEEPCTL_DB) { $argLine += ' --db "{0}"' -f $env:SLEEPCTL_DB }
        $prevPythonPath = $env:PYTHONPATH
        $env:PYTHONPATH = (@($Root, (Join-Path $Root "dashboard/api"), (Join-Path $Root "dashboard/daemon"), (Join-Path $Root "pyEight")) -join [IO.Path]::PathSeparator)
        try {
            $p = Start-Process -FilePath $python -ArgumentList $argLine -WorkingDirectory $Root -NoNewWindow -PassThru `
                -RedirectStandardOutput (Join-Path $run "replay-gate.out") -RedirectStandardError (Join-Path $run "replay-gate.err") -ErrorAction Stop
        } finally { $env:PYTHONPATH = $prevPythonPath }
        $null = $p.Handle       # PowerShell 5.1 loses ExitCode unless the handle is read early
        try { $p.PriorityClass = "BelowNormal" } catch {}      # the running daemon comes first
        if (-not $p.WaitForExit($script:replayTimeoutS * 1000)) {
            # /T: the venv python.exe is a launcher with the real interpreter as its child
            if ($env:OS -eq "Windows_NT") { & taskkill /T /F /PID $p.Id *> $null }
            else { $p.Kill() }
            Write-ReplayWarn "gate_timeout"
            return "WARN"
        }
        $code = $p.ExitCode
        $report = $null
        if (Test-Path $script:replayResultFile) {
            $report = (Get-Content -Path $script:replayResultFile -Raw | ConvertFrom-Json)
        }
        $verdict = $null
        if ($report) { $verdict = [string]$report.verdict }
        $expected = @{ 0 = "PASS"; 1 = "WARN"; 2 = "FAIL" }
        if ($null -eq $code -or -not $expected.ContainsKey([int]$code) -or $verdict -ne $expected[[int]$code]) {
            Write-ReplayWarn @("gate_crash", (Get-ReplayCrash))
            return "WARN"
        }
        Log ("replay gate: {0} {1}" -f $verdict, (@($report.rules) -join ","))
        return $verdict
    } catch {
        Write-ReplayWarn "gate_crash"
        return "WARN"
    }
}

function Handle-UpdateRequest {
    if (-not (Test-Path $script:updateRequestFile)) { return }
    $branch = $null
    try { $branch = (Get-Content -Path $script:updateRequestFile -Raw -ErrorAction Stop).Trim() } catch {}
    # delete the flag immediately -- a stuck/re-created flag can never loop an update forever
    Remove-Item -Path $script:updateRequestFile -Force -ErrorAction SilentlyContinue
    if (-not $branch) { return }

    if ($branch -notmatch $script:updateBranchAllowlist) {
        Log "CRITICAL: self-update requested branch '$branch' fails the allowlist regex -- ignoring"
        Write-Alert "self-update rejected: branch '$branch' fails the allowlist regex"
        Write-UpdateResult @{
            timestamp = (Get-Date -Format o); branch = $branch; git_ok = $false
            git_output = ""; validate_verdict = ""; restarted = $false
            summary = "rejected: branch name '$branch' fails the allowlist regex"
        }
        return
    }

    # Everything past this point is best-effort: a crash here must never take down the
    # supervise loop that keeps api/daemon/web alive.
    try {
        Log "self-update requested: branch=$branch"
        $ts = Get-Date -Format o
        $gitOutput = @()
        $gitOk = $true

        # Capture the CURRENT commit BEFORE any git command below can move the working tree, so a
        # deploy that fails the post-restart smoke test can be rolled back to exactly this commit
        # (see Invoke-DeployRollback). Best-effort: a failure to capture it just means rollback
        # later degrades to "log CRITICAL, can't auto-revert" instead of throwing here.
        $priorSha = $null
        try {
            $priorSha = (& git -C $Root rev-parse HEAD 2>$null | Select-Object -First 1)
            if ($priorSha) { $priorSha = $priorSha.Trim() }
        } catch { $priorSha = $null }

        $fetchOut = & git -C $Root fetch --prune origin $branch 2>&1
        $gitOutput += $fetchOut
        if ($LASTEXITCODE -ne 0) { $gitOk = $false }

        if ($gitOk) {
            $resetOut = & git -C $Root reset --hard "origin/$branch" 2>&1
            $gitOutput += $resetOut
            if ($LASTEXITCODE -ne 0) { $gitOk = $false }
        }

        $gitOutputText = ($gitOutput | Out-String)
        $gitOutputTail = $gitOutputText
        if ($gitOutputTail.Length -gt 4000) {
            $gitOutputTail = $gitOutputTail.Substring($gitOutputTail.Length - 4000)
        }
        $gitOutputTail -split "`n" | Where-Object { $_.Trim() } | ForEach-Object { Log "self-update git: $_" }

        $validateVerdict = "SKIPPED"
        if ($gitOk) {
            $validateScript = Join-Path $Root "scripts\validate_env.ps1"
            if (Test-Path $validateScript) {
                & $validateScript -Root $Root
                $vExit = $LASTEXITCODE
                if ($vExit -ge 2) { $validateVerdict = "FAIL" }
                elseif ($vExit -eq 1) { $validateVerdict = "WARN" }
                else { $validateVerdict = "PASS" }
            } else {
                Log "WARN: scripts\validate_env.ps1 not found after self-update -- treating as WARN"
                $validateVerdict = "WARN"
            }
        }

        # Then the new code against the recorded nights (see Invoke-ReplayGate).
        $replayVerdict = "SKIPPED"
        if ($gitOk -and $validateVerdict -ne "FAIL" -and (Get-HeadSha) -ne $priorSha) {
            $replayVerdict = Invoke-ReplayGate (Join-Path $Root ".venv\Scripts\python.exe")
        }

        $restarted = $false
        if ($replayVerdict -eq "FAIL") {
            # Put the running commit back on disk now: left there, any later crash-restart would
            # load the blocked code. An earlier deploy still on probation stays armed.
            $earlier = $script:pendingRollback
            $script:pendingRollback = @{ priorSha = $priorSha; branch = $branch; deployedSha = (Get-HeadSha) }
            Invoke-DeployRollback "replay gate FAIL -- see .run\replay-gate.result" -BeforeRestart
            $script:pendingRollback = $earlier
            Save-PendingRollback $earlier
            $summary = "update to '$branch' BLOCKED by the replay gate -- the running code is unchanged"
            Log "CRITICAL: self-update: $summary"
            Write-Alert "self-update BLOCKED for branch '$branch' by the replay gate -- see .run\replay-gate.result"
        } elseif ($gitOk -and $validateVerdict -ne "FAIL") {
            # reuse the EXISTING restart.request protocol -- never kill a process directly here
            Set-Content -Path $script:restartRequestFile -Value "all" -Encoding ASCII
            $restarted = $true
            # If the pulled diff changed the web UI SOURCE, also request a production rebuild --
            # otherwise `next start` keeps serving the STALE .next after the deploy (the box only
            # auto-builds when .next is entirely missing). Handle-WebBuildRequest (same tick, below)
            # builds off-line, then swaps web onto the fresh .next only if the build succeeds.
            # Best-effort + guarded; the version diagnostic still warns if a rebuild is ever missed.
            if ($priorSha) {
                try {
                    $webChanged = & git -C $Root diff --name-only $priorSha HEAD -- dashboard/web 2>$null
                    if ($webChanged) {
                        Set-Content -Path $script:webBuildRequestFile -Value "1" -Encoding ASCII
                        Log "self-update: web UI source changed -- requested a production rebuild"
                    }
                } catch { Log "WARN: web-change detection failed: $_" }
                # SAME problem, different file: this watchdog's own settings (publish cadences,
                # Ensure-Verity behaviour, the funnel capture, the BT-reset handler) are read into
                # $script: variables ONCE at startup. A "restart=all" cycles api/daemon/web but
                # NOT the watchdog, so a self-update that changed windows-watchdog.ps1 deploys the
                # FILE while the running process keeps the old behaviour indefinitely -- observed
                # 2026-08-28: the health interval was cut 10 min -> 3 min, the commit deployed, and
                # publishes stayed on the old 10-minute cadence because nothing re-read it.
                # Restart the watchdog itself when its own script changed; Restart-Watchdog spawns
                # its successor before exiting, and that successor restarts the children anyway.
                try {
                    $wdChanged = & git -C $Root diff --name-only $priorSha HEAD -- scripts/windows-watchdog.ps1 2>$null
                    if ($wdChanged) {
                        Log "self-update: the watchdog's own script changed -- requesting a watchdog restart so the new settings take effect"
                        Set-Content -Path $script:restartRequestFile -Value "watchdog" -Encoding ASCII
                    }
                } catch { Log "WARN: watchdog-change detection failed: $_" }
            }
            # Arm the rollback safety net. Handle-RestartRequest's "all" case (below, same tick)
            # re-arms the one-shot smoke test, which will check $script:pendingRollback on FAILURE
            # and revert to the last-known-good commit (else $priorSha) -- see Invoke-DeployRollback.
            $script:pendingRollback = @{ priorSha = $priorSha; branch = $branch; deployedSha = (Get-HeadSha) }
            Save-PendingRollback $script:pendingRollback
            $summary = "update to '$branch' succeeded (validate=$validateVerdict) -- restart requested"
            Log "self-update: $summary"
        } else {
            $reason = if (-not $gitOk) { "git fetch/reset failed" } else { "validate_env reported FAIL" }
            $summary = "update to '$branch' FAILED ($reason) -- leaving the running system as-is"
            Log "CRITICAL: self-update: $summary"
            Write-Alert "self-update FAILED for branch '$branch': $reason -- see .run\update.result"
        }

        Write-UpdateResult @{
            timestamp = $ts; branch = $branch; git_ok = $gitOk; git_output = $gitOutputTail
            validate_verdict = $validateVerdict; replay_verdict = $replayVerdict; restarted = $restarted; summary = $summary
        }
    } catch {
        Log "CRITICAL: self-update handler crashed: $_"
        Write-Alert "self-update handler crashed: $_"
        try {
            Write-UpdateResult @{
                timestamp = (Get-Date -Format o); branch = $branch; git_ok = $false
                git_output = "$_"; validate_verdict = "ERROR"; restarted = $false
                summary = "self-update handler crashed: $_"
            }
        } catch {}
    }
}

# --- remote web-rebuild hook (Claude operator console) ----------------------------------------
# A token-gated API endpoint (POST /diag/action/rebuild-web) writes .run\webbuild.request -- the
# API NEVER runs npm or a shell itself, it only touches this one flag file. This is the watchdog
# side: each supervise tick, if the flag is present, delete it and run the Next.js PRODUCTION
# build (`npm run build`) in dashboard\web. CRUCIAL GUARD: web is NOT touched until the build
# exits 0 -- a FAILED build leaves the currently-serving web process completely untouched (no
# downtime on a bad build). Only on a green build do we Stop-ComponentProcesses "web" so the
# supervise loop relaunches `next start` on the fresh .next. Whatever happens is recorded to
# .run\webbuild.result for GET /diag/webbuild-status, appended to web-build.log, and failures are
# logged CRITICAL + raise .run\watchdog.alert. Best-effort by construction: a crash here must
# never take down the supervise loop that keeps api/daemon/web alive. PS 5.1 compatible.
$script:webBuildRequestFile = Join-Path $run "webbuild.request"
$script:webBuildResultFile = Join-Path $run "webbuild.result"

function Write-WebBuildResult($record) {
    try {
        ($record | ConvertTo-Json -Depth 5) | Set-Content -Path $script:webBuildResultFile -Encoding UTF8
    } catch {
        Log "WARN: could not write webbuild.result: $_"
    }
}

function Handle-WebBuildRequest {
    if (-not (Test-Path $script:webBuildRequestFile)) { return }
    # delete the flag immediately -- a stuck/re-created flag must never loop a build forever
    Remove-Item -Path $script:webBuildRequestFile -Force -ErrorAction SilentlyContinue

    try {
        Log "remote web rebuild requested -- running production 'npm run build' in dashboard\web"
        $ts = Get-Date -Format o
        $webDir = Join-Path $Root "dashboard\web"
        $stdoutFile = Join-Path $run "webbuild.out"
        $stderrFile = Join-Path $run "webbuild.err"

        # Run the build in its own working directory via Start-Process -Wait (do NOT Set-Location
        # here -- the supervise loop launches api/daemon with paths relative to $Root, so mutating
        # this process's cwd would break their relaunch). Blocks for the build's duration.
        $proc = Start-Process -FilePath $npm -ArgumentList @("run", "build") `
            -WorkingDirectory $webDir -WindowStyle Hidden -PassThru -Wait `
            -RedirectStandardOutput $stdoutFile -RedirectStandardError $stderrFile
        $buildExit = $proc.ExitCode
        if ($null -eq $buildExit) { $buildExit = -1 }   # PS 5.1: guard against a null ExitCode

        $outText = ""
        try { $outText = (Get-Content -Path $stdoutFile -Raw -ErrorAction SilentlyContinue) } catch {}
        $errText = ""
        try { $errText = (Get-Content -Path $stderrFile -Raw -ErrorAction SilentlyContinue) } catch {}
        $combined = "$outText`n$errText"
        # keep the running history in web-build.log (what /diag/logs?file=web-build tails)
        Add-Content -Path (Join-Path $run "web-build.log") `
            -Value ("=== remote rebuild {0} (exit={1}) ===`n{2}" -f $ts, $buildExit, $combined)

        $outputTail = $combined
        if ($outputTail.Length -gt 4000) {
            $outputTail = $outputTail.Substring($outputTail.Length - 4000)
        }

        $ok = ($buildExit -eq 0)
        if ($ok) {
            # Build succeeded on the FRESH source -- only NOW cycle web so `next start` picks up
            # the new .next. Reuse the existing restart plumbing: the supervise loop below sees
            # port 3000 quiet and relaunches web via Start-Web. Web was never touched before this
            # point, so a failed build (handled in the else) leaves the current web serving.
            Stop-ComponentProcesses "web"
            $summary = "web rebuild succeeded (exit=0) -- restarting web onto the fresh build"
            Log "web rebuild: $summary"
        } else {
            $summary = "web rebuild FAILED (exit=$buildExit) -- leaving the current web serving untouched"
            Log "CRITICAL: web rebuild: $summary"
            Write-Alert "web rebuild FAILED (exit=$buildExit) -- see .run\webbuild.result / web-build.log"
        }

        Write-WebBuildResult @{
            timestamp = $ts; exit_code = $buildExit; ok = $ok
            output = $outputTail; summary = $summary
        }
    } catch {
        Log "CRITICAL: web rebuild handler crashed: $_"
        Write-Alert "web rebuild handler crashed: $_"
        try {
            Write-WebBuildResult @{
                timestamp = (Get-Date -Format o); exit_code = -1; ok = $false
                output = "$_"; summary = "web rebuild handler crashed: $_"
            }
        } catch {}
    }
}

# --- load deploy\.env into the environment ---
$envPath = Join-Path $Root "deploy\.env"
if (-not (Test-Path $envPath)) { Log "FATAL: deploy\.env missing -- run windows-setup.ps1 first."; exit 1 }
Get-Content $envPath | ForEach-Object {
    if ($_ -match '^\s*([^#=]+)=(.*)$') { Set-Item -Path ("env:" + $matches[1].Trim()) -Value $matches[2].Trim() }
}
$env:PYTHONPATH = "$Root;$Root\dashboard\api;$Root\pyEight"
$py = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { Log "FATAL: venv python missing ($py) -- run windows-setup.ps1."; exit 1 }
$npm = (Get-Command npm.cmd -ErrorAction SilentlyContinue).Source
if (-not $npm) { $npm = "npm.cmd" }  # fall back to PATH

# --- boot-time config validation: fail LOUDLY now, not silently at 3am -------------------------
# Never blocks startup (a broken deploy is easier to fix with the dashboard at least attempting
# to come up) -- but a FATAL result is logged as CRITICAL and raises .run\watchdog.alert so it's
# impossible to miss.
Log "running startup config validation (scripts\validate_env.ps1)"
$validateScript = Join-Path $Root "scripts\validate_env.ps1"
if (Test-Path $validateScript) {
    & $validateScript -Root $Root
    $validateExit = $LASTEXITCODE
    $validateResultPath = Join-Path $run "validate.result"
    if (Test-Path $validateResultPath) {
        Get-Content $validateResultPath | ForEach-Object { Log "validate_env: $_" }
    }
    if ($validateExit -ge 2) {
        Log "CRITICAL: validate_env reported FATAL config problems -- starting anyway, but this needs attention"
        Write-Alert "validate_env FATAL at startup -- see .run\validate.result"
    } elseif ($validateExit -eq 1) {
        Log "validate_env: WARN (non-fatal) -- see .run\validate.result for details"
    } else {
        Log "validate_env: PASS"
    }
} else {
    Log "WARN: scripts\validate_env.ps1 not found -- skipping startup validation"
}

# --- open port 3000 on the Private network (best-effort; needs admin) ---
try {
    if (-not (Get-NetFirewallRule -DisplayName "SleepController 3000" -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName "SleepController 3000" -Direction Inbound `
            -LocalPort 3000 -Protocol TCP -Action Allow -Profile Private,Domain -ErrorAction Stop | Out-Null
        Log "added firewall rule for port 3000"
    }
} catch { Log "firewall rule skipped (run once as admin if the phone can't connect): $_" }
# --- the HDS watch app's default port (3476): Apple Watch heart rate over Wi-Fi (LAN only) ---
try {
    if (-not (Get-NetFirewallRule -DisplayName "SleepController HDS 3476" -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName "SleepController HDS 3476" -Direction Inbound `
            -LocalPort 3476 -Protocol TCP -Action Allow -Profile Private,Domain -ErrorAction Stop | Out-Null
        Log "added firewall rule for port 3476 (HDS, Apple Watch heart rate)"
    }
} catch { Log "HDS firewall rule skipped: $_" }

# --- clean up ORPHANS from a previous run (they'd hold ports 8000/3000 and block the fresh
# start, and would still be serving stale code/env). The watchdog runs elevated via the task,
# so it can kill them even when a normal shell can't. This makes a plain task restart clean --
# no reboot needed to pick up new code or a changed deploy\.env.
foreach ($port in 8000, 3000) {
    try {
        Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object {
                Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
                Log "cleaned up stale process $_ on port $port"
            }
    } catch {}
}
# The control daemon holds NO listening port, so the port sweep above misses it. Kill any stale
# run_daemon.py from a previous run too -- otherwise it survives the restart and the supervise
# loop would see a "live" daemon running old code / a stale deploy\.env.
try {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -match 'run_daemon\.py' } | ForEach-Object {
            Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
            Log "cleaned up stale daemon process $($_.ProcessId)"
        }
} catch {}
Clear-DaemonHeartbeat   # no daemon runs yet; a leftover beat would delay the first start by 90 s

# --- one-time prep: DB + login user, and a PRODUCTION web build if missing ---
Log "preparing database + login user"
& $py -c "from app.db import connect; from app.security import ensure_bootstrap_user; connect(); ensure_bootstrap_user(); print('db ready')" 2>&1 | ForEach-Object { Log "db: $_" }

if (-not (Test-Path (Join-Path $Root "dashboard\web\.next"))) {
    Log "building the web app for production (first run; this takes a few minutes)"
    Push-Location (Join-Path $Root "dashboard\web")
    & $npm run build *>> (Join-Path $run "web-build.log")
    Pop-Location
    Log "web build complete"
}

# --- service starters (each returns a Process via -PassThru) ---
function Start-Api {
    Start-Process -FilePath $py -WindowStyle Hidden -PassThru `
        -ArgumentList @("-m","uvicorn","app.main:app","--host","0.0.0.0","--port","8000","--timeout-keep-alive","75","--app-dir","dashboard\api") `
        -RedirectStandardOutput "$run\api.log" -RedirectStandardError "$run\api.err"
}
function Start-Daemon {
    # live mode + dry-run come from deploy\.env (SLEEPCTL_LIVE / SLEEPCTL_DRY_RUN)
    # Keep the previous run's log: a restart used to overwrite the whole night's record
    # (2026-12-06: the 03:34 cold steps could not be traced after an afternoon deploy).
    try {
        if (Test-Path "$run\daemon.log") { Copy-Item "$run\daemon.log" "$run\daemon.prev.log" -Force }
    } catch { }
    Start-Process -FilePath $py -WindowStyle Hidden -PassThru `
        -ArgumentList @("dashboard\daemon\run_daemon.py") `
        -RedirectStandardOutput "$run\daemon.log" -RedirectStandardError "$run\daemon.err"
}
function Start-Web {
    $env:API_URL = "http://localhost:8000"; $env:PORT = "3000"
    Start-Process -FilePath $npm -WindowStyle Hidden -PassThru `
        -WorkingDirectory (Join-Path $Root "dashboard\web") `
        -ArgumentList @("run","start","--","-H","0.0.0.0","-p","3000") `
        -RedirectStandardOutput "$run\web.log" -RedirectStandardError "$run\web.err"
}

# --- optional dedicated cardiac sensor (Polar Verity Sense) forwarder ---------------------------
# Opt-in via SLEEPCTL_VERITY=1 in deploy\.env. Reads a BLE HR armband and POSTs HR + RR intervals
# to /hr/ingest (see scripts\verity_forwarder.py + deploy\VERITY_SENSOR.md). This is a NON-critical
# supplementary sensor: it is deliberately kept OUT of the api/daemon/web health gate below, so a
# missing sensor / no Bluetooth adapter / a crashed forwarder can never make the box report
# unhealthy or skip the dead-man's-switch ping. Best-effort self-heal: relaunched if it isn't
# running. A clean no-op when SLEEPCTL_VERITY is unset or the script/bleak aren't present yet.
function Verity-Enabled {
    if ($env:SLEEPCTL_VERITY -and $env:SLEEPCTL_VERITY -notin @("0","false","off","no")) { return $true }
    # The armband as an automatic backup (Settings > armband backup = "auto"): the API keeps this
    # file in step with the setting (app/armband_backup.py), like .run\readonly. Read at runtime,
    # so no deploy\.env edit and no restart.
    return [bool](Test-Path (Join-Path $run "verity.auto"))
}
function Verity-Running {
    try {
        $p = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
             Where-Object { $_.CommandLine -and $_.CommandLine -match 'verity_forwarder\.py' }
        return [bool]$p
    } catch { return $true }  # on a CIM hiccup, assume alive (don't spawn duplicates)
}
# --- Bluetooth adapter reset (last rung of the forwarder's recovery ladder) --------------------
# The forwarder escalates through: retry -> alternate transport -> forget the cached address ->
# THIS. It cannot restart a system service itself (no rights), so it drops .run\bt-reset.request
# and this side -- which runs elevated from the Scheduled Task -- performs the privileged action.
# Same flag-file protocol as update.request / restart.request: the unprivileged side asks, the
# privileged side decides and acts.
#
# Rate-limited hard. Restarting bthserv drops EVERY Bluetooth device on the machine, so it is a
# genuine last resort: at most once an hour, and only while the Verity is actually enabled.
$script:btResetRequestFile = Join-Path $run "bt-reset.request"
# The last reset time is kept in a FILE: in memory alone, every watchdog restart (each deploy
# restarts it) allowed an immediate second reset -- 2026-12-01 reset at 20:28 and again at 21:13.
$script:btResetLastFile = Join-Path $run "bt-reset.last"
$script:btResetLastAt = [datetime]::MinValue
try {
    if (Test-Path $script:btResetLastFile) { $script:btResetLastAt = (Get-Item $script:btResetLastFile).LastWriteTime }
} catch {}
function Handle-BluetoothResetRequest {
    if (-not (Test-Path $script:btResetRequestFile)) { return }
    $reason = ""
    try { $reason = (Get-Content -Path $script:btResetRequestFile -Raw -EA Stop).Trim() } catch {}
    # Consume the flag immediately -- a stuck request must never loop the reset forever.
    Remove-Item -Path $script:btResetRequestFile -Force -ErrorAction SilentlyContinue
    if (-not (Verity-Enabled)) { return }
    $sinceMin = ((Get-Date) - $script:btResetLastAt).TotalMinutes
    if ($sinceMin -lt 60) {
        Log "bluetooth reset requested ($reason) but one ran $([int]$sinceMin) min ago -- skipping"
        return
    }
    $script:btResetLastAt = Get-Date
    try { Set-Content -Path $script:btResetLastFile -Value (Get-Date -Format o) -Encoding ASCII } catch {}
    Log "CRITICAL: restarting the Bluetooth stack at the forwarder's request ($reason)"
    try {
        # Bounded: Restart-Service can block indefinitely while bthserv sits in "stopping", and
        # this is the supervisor's own thread -- a hang here stops every publish and every
        # restart on the box with no one able to see it. Run it in a job with a hard timeout.
        $job = Start-Job -ScriptBlock { Restart-Service -Name bthserv -Force -ErrorAction Stop }
        if (-not (Wait-Job -Job $job -Timeout 90)) {
            Stop-Job -Job $job -ErrorAction SilentlyContinue
            Remove-Job -Job $job -Force -ErrorAction SilentlyContinue
            throw "bthserv restart did not complete within 90 s"
        }
        Receive-Job -Job $job -ErrorAction Stop | Out-Null
        Remove-Job -Job $job -Force -ErrorAction SilentlyContinue
        Log "bluetooth: bthserv restarted"
        # The forwarder's live BLE handles are now invalid; kill it so the relaunch below brings
        # up a process that rediscovers against the fresh stack.
        Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -match 'verity_forwarder\.py' } |
            ForEach-Object {
                try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {}
            }
    } catch {
        Log "WARN: could not restart bthserv: $_"
    }
}

function Ensure-WakePlugDeps {
    # The wake light's Wi-Fi plug is switched over the LAN with tinytuya. One-time install, same
    # marker pattern as the Verity's bleak: no manual pip, never on the hot path afterwards. The
    # API and daemon import it lazily, so neither needs a restart once it lands.
    $depMarker = Join-Path $run "wakeplug-deps.ok"
    if (Test-Path $depMarker) { return }
    & $py -c "import tinytuya" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Log "installing 'tinytuya' for the wake-light smart plug (one-time)"
        & $py -m pip install --quiet --disable-pip-version-check tinytuya 2>&1 | Out-Null
        & $py -c "import tinytuya" 2>$null
    }
    if ($LASTEXITCODE -eq 0) { Set-Content -Path $depMarker -Value "ok" -Encoding ASCII }
    else { Log "WARN: 'tinytuya' not importable yet; the wake-light plug will retry next cycle" }
}

function Ensure-Http2 {
    # Apple push (dashboard/api/app/apns.py) needs HTTP/2: httpx + h2. Same marker pattern as
    # onnxruntime (a failed install retries at most every 6 hours). The API imports it lazily at
    # send time, so no restart is needed once it lands.
    $depMarker = Join-Path $run "http2-deps.ok"
    if (Test-Path $depMarker) { return }
    $tried = Join-Path $run "http2-deps.tried"
    if ((Test-Path $tried) -and (((Get-Date) - (Get-Item $tried).LastWriteTime).TotalHours -lt 6)) { return }
    & $py -c "import httpx, h2" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Set-Content -Path $tried -Value "tried" -Encoding ASCII
        Log "installing 'httpx' + 'h2' for Apple push to the iPhone app (one-time)"
        & $py -m pip install --quiet --disable-pip-version-check httpx h2 2>&1 | Out-Null
        & $py -c "import httpx, h2" 2>$null
    }
    if ($LASTEXITCODE -eq 0) { Set-Content -Path $depMarker -Value "ok" -Encoding ASCII }
    else { Log "WARN: 'httpx'/'h2' not importable yet; iPhone push is skipped until they are" }
}

function Ensure-OssSidecar {
    # Open-source models that pin their own numpy/scipy/pandas (SleepECG: HRV staging from the
    # Verity's beats; Arcascope circadian: the body-clock model) live in their OWN venv,
    # .run\venv-oss, so they can never break the daemon's packages. The daemon calls them as a
    # subprocess (sleepctl\ml\oss_sidecar.py) and carries on without them until this lands.
    # ~350 MB once. A failed build is retried at most every 12 hours.
    $venv = Join-Path $run "venv-oss"
    $vpy = Join-Path $venv "Scripts\python.exe"
    $depMarker = Join-Path $run "oss-sidecar2.ok"     # 2: + pythermalcomfort
    if ((Test-Path $depMarker) -and (Test-Path $vpy)) { return }
    $tried = Join-Path $run "oss-sidecar.tried"
    if ((Test-Path $tried) -and (((Get-Date) - (Get-Item $tried).LastWriteTime).TotalHours -lt 12)) { return }
    Set-Content -Path $tried -Value "tried" -Encoding ASCII
    Log "building the open-source model sidecar (.run\venv-oss: sleepecg, circadian, pythermalcomfort; one-time)"
    if (-not (Test-Path $vpy)) { & $py -m venv $venv 2>&1 | Out-Null }
    if (-not (Test-Path $vpy)) { Log "WARN: could not create .run\venv-oss; retry in 12 h"; return }
    & $vpy -m pip install --quiet --disable-pip-version-check sleepecg circadian pythermalcomfort 2>&1 | Out-Null
    & $vpy -c "import sleepecg, circadian, pythermalcomfort" 2>$null
    if ($LASTEXITCODE -eq 0) {
        Set-Content -Path $depMarker -Value "ok" -Encoding ASCII
        Log "open-source model sidecar ready"
    } else { Log "WARN: sidecar packages not importable yet; SleepECG and the body-clock model are skipped until they are" }
}

function Ensure-OnnxRuntime {
    # The morning consensus stages each night a second time with the OpenVitals heart-rate model
    # (sleepctl/ml/openvitals_stager.py), an ONNX file run by onnxruntime. Same one-time marker
    # pattern as tinytuya/bleak, but a failed install is retried at most every 6 hours: the wheel
    # is ~15-50 MB, and the consensus simply leaves that rater out until it lands.
    $depMarker = Join-Path $run "onnxruntime-deps.ok"
    if (Test-Path $depMarker) { return }
    $tried = Join-Path $run "onnxruntime-deps.tried"
    if ((Test-Path $tried) -and (((Get-Date) - (Get-Item $tried).LastWriteTime).TotalHours -lt 6)) { return }
    & $py -c "import onnxruntime" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Set-Content -Path $tried -Value "tried" -Encoding ASCII
        Log "installing 'onnxruntime' for the OpenVitals morning stager (one-time)"
        & $py -m pip install --quiet --disable-pip-version-check onnxruntime 2>&1 | Out-Null
        & $py -c "import onnxruntime" 2>$null
    }
    if ($LASTEXITCODE -eq 0) { Set-Content -Path $depMarker -Value "ok" -Encoding ASCII }
    else { Log "WARN: 'onnxruntime' not importable yet; the OpenVitals rater is skipped until it is" }
}
function Ensure-DreamtModel {
    # Hands-off DREAMT staging model (scripts\dreamt_pipeline.py): check PhysioNet access with the
    # user's own .netrc, stream + reduce + train, install only if it beats the bundled model.
    # Started at most once a day, at ANY hour (the user asked for no time window and stops it by
    # hand if it runs into the night), at below-normal priority so the control loop always wins
    # the CPU, until a model is installed. Never a second copy while one is still running. The
    # pipeline never prints or handles credentials, keeps the data OUTSIDE the repo, and reports
    # progress to .run\dreamt.status.json, which the health snapshot publishes as counts and
    # scores only.
    if (Test-Path (Join-Path $run "staging_weights\stage4_hrv.json")) { return }
    try {
        $running = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction Stop |
            Where-Object { $_.CommandLine -like "*dreamt_pipeline.py*" -or $_.CommandLine -like "*mesa_pipeline.py*" }
        if ($running) { return }
    } catch { }
    $last = Join-Path $run "dreamt.lastrun"
    if ((Test-Path $last) -and (((Get-Date) - (Get-Item $last).LastWriteTime).TotalHours -lt 24)) { return }
    $script = Join-Path $Root "scripts\dreamt_pipeline.py"
    if (-not (Test-Path $script)) { return }
    $depMarker = Join-Path $run "dreamt-deps.ok"
    if (-not (Test-Path $depMarker)) {
        & $py -c "import requests, numpy, sklearn" 2>$null
        if ($LASTEXITCODE -ne 0) {
            Log "installing requests/numpy/scikit-learn for the DREAMT pipeline (one-time)"
            & $py -m pip install --quiet --disable-pip-version-check requests numpy scikit-learn 2>&1 | Out-Null
            & $py -c "import requests, numpy, sklearn" 2>$null
        }
        if ($LASTEXITCODE -eq 0) { Set-Content -Path $depMarker -Value "ok" -Encoding ASCII }
        else { Log "WARN: DREAMT pipeline dependencies not importable yet; will retry"; return }
    }
    # The scheduled task may not run under the user's profile; the repo lives in it, so point
    # the pipeline at that profile's .netrc (it only checks the physionet entry exists).
    if ($Root -match '^([A-Za-z]:\\Users\\[^\\]+)\\') { $env:SLEEPCTL_NETRC_HOME = $Matches[1] }
    Set-Content -Path $last -Value (Get-Date -Format o) -Encoding ASCII
    Log "starting the DREAMT staging pipeline in the background (daily until a model is installed)"
    try {
        $p = Start-Process -FilePath $py -ArgumentList @("`"$script`"") -WorkingDirectory $Root `
            -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput (Join-Path $run "dreamt.log") `
            -RedirectStandardError (Join-Path $run "dreamt.err.log")
        try { $p.PriorityClass = 'BelowNormal' } catch { }
    } catch {
        Log "WARN: could not start the DREAMT pipeline: $_"
    }
}

function Ensure-MesaModel {
    # Hands-off MESA staging model (scripts\mesa_pipeline.py): check NSRR access with the user's
    # own token, stream + reduce + train, install only if it beats every shipped and installed
    # model. Nothing happens until the user has put an NSRR token on the box. Started at most
    # once a day, at below-normal priority, never while it or the DREAMT pipeline is running
    # (both train in memory), and never again once a run has trained (.run\mesa.done). The
    # pipeline never prints or logs the token, keeps the data OUTSIDE the repo, and reports
    # progress to .run\mesa.status.json as counts and scores only.
    if (Test-Path (Join-Path $run "mesa.done")) { return }
    $script = Join-Path $Root "scripts\mesa_pipeline.py"
    if (-not (Test-Path $script)) { return }
    # The scheduled task may not run under the user's profile; the repo lives in it, so look
    # for the token file there too (only its existence is checked here, never its content).
    $prof = $null
    if ($Root -match '^([A-Za-z]:\\Users\\[^\\]+)\\') { $prof = $Matches[1] }
    $hasToken = [bool]($env:SLEEPCTL_NSRR_TOKEN -or $env:NSRR_TOKEN -or $env:SLEEPCTL_NSRR_TOKEN_FILE)
    foreach ($h in @($HOME, $env:USERPROFILE, $prof)) {
        if (-not $h) { continue }
        foreach ($n in @("nsrr_token.txt", ".nsrr_token", ".nsrr-token")) {
            if (Test-Path (Join-Path $h $n)) { $hasToken = $true }
        }
    }
    if (Test-Path "D:\sleepctl-cache\nsrr_token.txt") { $hasToken = $true }
    if (-not $hasToken) { return }
    try {
        $running = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction Stop |
            Where-Object { $_.CommandLine -like "*mesa_pipeline.py*" -or $_.CommandLine -like "*dreamt_pipeline.py*" }
        if ($running) { return }
    } catch { }
    $last = Join-Path $run "mesa.lastrun"
    if ((Test-Path $last) -and (((Get-Date) - (Get-Item $last).LastWriteTime).TotalHours -lt 24)) { return }
    $depMarker = Join-Path $run "mesa-deps.ok"
    if (-not (Test-Path $depMarker)) {
        & $py -c "import requests, numpy, sklearn, truststore" 2>$null
        if ($LASTEXITCODE -ne 0) {
            Log "installing requests/numpy/scikit-learn/truststore for the MESA pipeline (one-time)"
            & $py -m pip install --quiet --disable-pip-version-check requests numpy scikit-learn truststore 2>&1 | Out-Null
            & $py -c "import requests, numpy, sklearn, truststore" 2>$null
        }
        if ($LASTEXITCODE -eq 0) { Set-Content -Path $depMarker -Value "ok" -Encoding ASCII }
        else { Log "WARN: MESA pipeline dependencies not importable yet; will retry"; return }
    }
    if ($prof) { $env:SLEEPCTL_NETRC_HOME = $prof }
    Set-Content -Path $last -Value (Get-Date -Format o) -Encoding ASCII
    Log "starting the MESA staging pipeline in the background (daily until it has trained)"
    try {
        $p = Start-Process -FilePath $py -ArgumentList @("`"$script`"") -WorkingDirectory $Root `
            -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput (Join-Path $run "mesa.log") `
            -RedirectStandardError (Join-Path $run "mesa.err.log")
        try { $p.PriorityClass = 'BelowNormal' } catch { }
    } catch {
        Log "WARN: could not start the MESA pipeline: $_"
    }
}

function Ensure-Verity {
    if (-not (Verity-Enabled)) {
        # The backup was switched OFF at runtime: stop the forwarder this "auto" mode launched
        # (marker written below). One launched under SLEEPCTL_VERITY=1 is never touched here.
        $autoMarker = Join-Path $run "verity.auto.launched"
        if (Test-Path $autoMarker) {
            try {
                Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
                    Where-Object { $_.CommandLine -and $_.CommandLine -match 'verity_forwarder\.py' } |
                    ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {} }
                Remove-Item -Path $autoMarker -Force -ErrorAction SilentlyContinue
                Log "armband backup switched off: stopped the Verity forwarder"
            } catch { Log "WARN: could not stop the backup Verity forwarder: $_" }
        }
        return
    }
    $script = Join-Path $Root "scripts\verity_forwarder.py"
    if (-not (Test-Path $script)) { return }
    # One-time self-provisioning: install the bleak BLE stack the forwarder needs, so enabling the
    # Verity is just SLEEPCTL_VERITY=1 + a restart -- no manual pip. Guarded by a marker file so it
    # runs at most once per successful install (never on the hot supervise path afterwards).
    $depMarker = Join-Path $run "verity-deps.ok"
    if (-not (Test-Path $depMarker)) {
        & $py -c "import bleak" 2>$null
        if ($LASTEXITCODE -ne 0) {
            Log "installing 'bleak' for the Verity forwarder (one-time)"
            & $py -m pip install --quiet --disable-pip-version-check bleak 2>&1 | Out-Null
            & $py -c "import bleak" 2>$null
        }
        if ($LASTEXITCODE -eq 0) { Set-Content -Path $depMarker -Value "ok" -Encoding ASCII }
        else { Log "WARN: 'bleak' not importable yet; Verity forwarder will retry next cycle"; return }
    }
    # Stale-code self-heal, mirroring the "cleaned up stale process on port N" checks for
    # api/web. A running forwarder is normally left alone, but if verity_forwarder.py on disk
    # has CHANGED since the live process was launched, that process is running old bytecode
    # that no git pull or pip install can hot-reload -- so a shipped fix would sit inert until
    # someone noticed. Only this watchdog can close that gap: it runs elevated via the Scheduled
    # Task, and an operator's own shell is denied killing the process even with taskkill /F.
    $hashMarker = Join-Path $run "verity-code.hash"
    $currentHash = (Get-FileHash -Path $script -Algorithm SHA256).Hash
    $running = Verity-Running

    # --- redundancy layer 2: a RUNNING forwarder is not a WORKING forwarder --------------------
    # Verity-Running only proves a process exists, which a wedged one passes. The forwarder now
    # touches .run\verity.heartbeat every loop (the same unambiguous-mtime pattern this watchdog
    # already trusts for the daemon), so a stale heartbeat means it is wedged rather than merely
    # quiet. Kill it and let the normal relaunch below bring up a fresh one.
    #
    # The threshold is comfortably longer than the forwarder's own 15-minute not-worn release
    # backoff: during that window it beats but does not stream, deliberately, so a band on its
    # charger can actually charge. Killing it then would restart a process that rescans at once
    # and reconnects to the charging band -- the backoff lives in process memory and does not
    # survive a restart.
    if ($running) {
        $vhb = Join-Path $run "verity.heartbeat"
        if (Test-Path $vhb) {
            $ageMin = (New-TimeSpan -Start (Get-Item $vhb).LastWriteTime -End (Get-Date)).TotalMinutes
            if ($ageMin -gt 25) {
                Log "verity forwarder heartbeat is $([int]$ageMin) min stale -- process is wedged; killing it"
                try {
                    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
                        Where-Object { $_.CommandLine -and $_.CommandLine -match 'verity_forwarder\.py' } |
                        ForEach-Object {
                            try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop }
                            catch { Log "  WARN: could not kill wedged verity pid $($_.ProcessId): $_" }
                        }
                } catch { Log "WARN: wedged-verity kill sweep failed: $_" }
                Start-Sleep -Milliseconds 300
                Remove-Item -Path $vhb -Force -ErrorAction SilentlyContinue
                $running = Verity-Running
            }
        }
    }
    if ($running) {
        $lastHash = if (Test-Path $hashMarker) {
            (Get-Content -Path $hashMarker -Raw -ErrorAction SilentlyContinue).Trim()
        } else { $null }
        if ($lastHash -and $lastHash -ne $currentHash) {
            # Not while it is streaming the PMD channels: a deploy mid-night cost a reconnect
            # and, on 2026-08-28, the accelerometer for the rest of the night. The forwarder
            # keeps .run\verity.streams current; if it names ACC/PPI and is fresh, the new code
            # waits for the session to end (bounded at 10 h so a change can never be stranded).
            $streamsFile = Join-Path $run "verity.streams"
            $deferring = $false
            if (Test-Path $streamsFile) {
                try {
                    $streamsTxt = (Get-Content -Path $streamsFile -Raw -ErrorAction Stop)
                    $streamsAge = (New-TimeSpan -Start (Get-Item $streamsFile).LastWriteTime -End (Get-Date)).TotalMinutes
                    if ($streamsTxt -match 'ACC|PPI' -and $streamsAge -lt 3) { $deferring = $true }
                } catch {}
            }
            if ($deferring) {
                if ($script:verityDeferSince -eq $null) { $script:verityDeferSince = Get-Date }
                if (((Get-Date) - $script:verityDeferSince).TotalHours -lt 10) {
                    if ($script:verityDeferLogged -eq $null -or ((Get-Date) - $script:verityDeferLogged).TotalMinutes -ge 30) {
                        Log "verity_forwarder.py changed, but the running forwarder is streaming ACC/PPI -- deferring the restart until the session ends"
                        $script:verityDeferLogged = Get-Date
                    }
                    return
                }
            } else {
                $script:verityDeferSince = $null
            }
            Log "verity_forwarder.py changed since the running forwarder was launched -- killing the stale process"
            try {
                Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
                    Where-Object { $_.CommandLine -and $_.CommandLine -match 'verity_forwarder\.py' } |
                    ForEach-Object {
                        try {
                            Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop
                            Log "  killed stale verity_forwarder pid $($_.ProcessId)"
                        } catch {
                            Log "  WARN: could not kill stale verity_forwarder pid $($_.ProcessId): $_"
                        }
                    }
            } catch { Log "WARN: stale-verity kill sweep failed: $_" }
            Start-Sleep -Milliseconds 300
            $running = Verity-Running
        }
    }
    if ($running) { return }
    try {
        Start-Process -FilePath $py -WindowStyle Hidden `
            -ArgumentList @($script) `
            -RedirectStandardOutput "$run\verity.log" -RedirectStandardError "$run\verity.err" | Out-Null
        Set-Content -Path $hashMarker -Value $currentHash -Encoding ASCII
        if (-not ($env:SLEEPCTL_VERITY -and $env:SLEEPCTL_VERITY -notin @("0","false","off","no"))) {
            Set-Content -Path (Join-Path $run "verity.auto.launched") -Value "auto" -Encoding ASCII
        }
        Log "launched Polar Verity forwarder (verity_forwarder.py)"
    } catch {
        Log "WARN: could not launch verity_forwarder: $_"
    }
}

# --- supervise by REALITY -------------------------------------------------------------------
# api/web: their listening port. Daemon: a HEARTBEAT FILE it rewrites every ~2s. The previous
# approaches (a Start-Process handle, then a CIM command-line query) both FLAPPED in the
# scheduled-task context -- the query intermittently returned 0 or 2 for one healthy daemon, so
# the watchdog spuriously started duplicates and then killed a working daemon (and the in-progress
# self-test) every ~20s. A file's mtime is unambiguous: fresh (< 90s) => the daemon is alive.
function Port-Alive([int]$port) {
    return [bool](Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}
$script:daemonHb = Join-Path $run "daemon.heartbeat"
$script:daemonGraceUntil = (Get-Date)   # after a (re)start, wait this long for the first beat
function Daemon-Alive {
    if (-not (Test-Path $script:daemonHb)) { return $false }
    return ((New-TimeSpan -Start (Get-Item $script:daemonHb).LastWriteTime -End (Get-Date)).TotalSeconds -lt 90)
}

# --- wedge detection: tick-progress staleness (beyond the thread heartbeat) ---------------------
# Daemon-Alive above only proves the OS THREAD that touches daemon.heartbeat is still running --
# that thread is deliberately independent of the asyncio event loop (see live_daemon.py's
# _heartbeat_thread) so it keeps beating even if the event loop itself DEADLOCKS. That's correct
# for surviving a long blocking call, but it also means a truly wedged event loop would otherwise
# never be detected. runtime_state.updated (the SQLite row live_daemon.py writes every control/
# command/telemetry tick) only advances when a tick actually completes -- so heartbeat-fresh +
# tick-progress-stale together mean "process alive, event loop stuck." Threshold is deliberately
# generous (5 min): the on-bed self-test can run ~10 min, but it streams progress via on_progress
# callbacks that refresh runtime_state.updated at least every ~60-90s (see sleepctl/loop/
# self_test.py's `_emit()` calls inside its long polling windows), so 5 min of total silence only
# trips on a REAL wedge, never a legitimate self-test. Throttled to avoid spawning python every
# 15s tick forever -- a wedge is a slow-developing condition, a minute of extra detection latency
# doesn't matter.
$script:daemonTickStaleSeconds = 300
$script:daemonTickCheckEveryS = 60
$script:daemonTickCheckAt = (Get-Date)
function Get-DaemonTickStamp {
    # Returns runtime_state.updated as the raw ISO string, or $null if it can't be determined
    # (DB missing/locked, python error, no row yet). The smoke test and the last-known-good
    # tracker compare successive stamps to see ticks ADVANCE, not merely one fresh value.
    try {
        $out = & $py -c "from app.db import connect; from app.bridge import read_runtime_state; rt = read_runtime_state(connect(), 10**9); print(rt.get('updated') or 'NONE')" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        $line = ($out | Select-Object -Last 1).ToString().Trim()
        if (-not $line -or $line -eq "NONE") { return $null }
        return $line
    } catch {
        return $null
    }
}
function Get-TickStampAgeSeconds([string]$stamp) {
    if (-not $stamp) { return $null }
    try {
        $ts = [datetime]::Parse($stamp, [System.Globalization.CultureInfo]::InvariantCulture,
                                 [System.Globalization.DateTimeStyles]::RoundtripKind)
        return [int]((Get-Date).ToUniversalTime() - $ts.ToUniversalTime()).TotalSeconds
    } catch {
        return $null
    }
}
function Get-DaemonTickAgeSeconds {
    # Returns the age (seconds) of runtime_state.updated, or $null if it can't be determined
    # (DB missing/locked, python error, no row yet) -- callers MUST treat $null as "unknown", never
    # as "stale", so a transient read hiccup can never itself trigger a restart.
    return (Get-TickStampAgeSeconds (Get-DaemonTickStamp))
}
# A daemon that has only just started has not completed a tick yet, so runtime_state.updated
# still carries the PREVIOUS process's last tick. Judged on that, every fresh daemon looked
# wedged the moment its grace ended and was killed after 45 s, over and over (2026-09-25: a
# start-up that needed a few minutes never got them and the box stayed down for hours). A
# fresh daemon gets this long to finish starting before tick progress is judged; it proves it
# is alive meanwhile through the heartbeat run_daemon.py starts before anything slow.
$script:daemonStartupAllowanceS = 600
$script:daemonStartedAt = (Get-Date)
function Daemon-Wedged {
    if (((Get-Date) - $script:daemonStartedAt).TotalSeconds -lt $script:daemonStartupAllowanceS) { return $false }
    if ((Get-Date) -lt $script:daemonTickCheckAt) { return $false }   # not due -- default: not wedged
    $script:daemonTickCheckAt = (Get-Date).AddSeconds($script:daemonTickCheckEveryS)
    $age = Get-DaemonTickAgeSeconds
    if ($null -eq $age) { return $false }   # unknown reading -- never restart on it
    return ($age -gt $script:daemonTickStaleSeconds)
}

function Ensure-Daemon {
    if ((Get-Date) -lt $script:daemonGraceUntil) { return }   # let a fresh daemon connect + beat
    $wedged = Daemon-Wedged
    if ((Daemon-Alive) -and -not $wedged) { Clear-StormState "daemon"; return }
    if (-not (Test-CanRestart "daemon")) { return }   # storming -- held; surfaced via CRITICAL log + alert
    $age = -1
    if (Test-Path $script:daemonHb) {
        $age = [int]((New-TimeSpan -Start (Get-Item $script:daemonHb).LastWriteTime -End (Get-Date)).TotalSeconds)
    }
    $ageDesc = if ($wedged) {
        "daemon tick-progress stale beyond ${script:daemonTickStaleSeconds}s (event loop wedged -- heartbeat thread still alive)"
    } elseif ($age -ge 0) { "daemon heartbeat ${age}s stale" } else { "daemon heartbeat missing" }
    Log ("{0}; restarting (restart #{1} in window)" -f $ageDesc, $script:restartHistory["daemon"].Count)
    # best-effort: clear any lingering run_daemon before starting a clean one
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -match 'run_daemon\.py' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 500
    Start-Daemon | Out-Null
    $script:daemonStartedAt = (Get-Date)
    $script:daemonGraceUntil = (Get-Date).AddSeconds(45)  # don't re-judge until it can beat
}

# --- LAN reachability (how the phone actually opens the dashboard) ----------------------------
# The box can be perfectly healthy and still unreachable. The inbound rule for port 3000 was
# created ONCE, at first start, for the PRIVATE profile only -- so when Windows re-categorises
# the network as PUBLIC (a router swap, a DHCP change, an update), the phone is blocked while
# api/web/daemon all stay green and nothing anywhere says why. This re-checks every 5 minutes,
# keeps the rule present and enabled, adds a LOCAL-SUBNET-ONLY rule when the profile is Public,
# and records the URL + state for the health relay (diagnostics lan_access) so the address to
# open is visible from off-box instead of being guessed.
$script:lanNextCheck = Get-Date "2000-01-01"
$script:lanLastDetail = ""
function Ensure-LanAccess {
    if ((Get-Date) -lt $script:lanNextCheck) { return }
    $script:lanNextCheck = (Get-Date).AddMinutes(5)
    $ips = @(); $profiles = @(); $isPublic = $false
    try {
        foreach ($p in @(Get-NetConnectionProfile -ErrorAction SilentlyContinue)) {
            $cat = "$($p.NetworkCategory)"
            $profiles += ("{0}={1}" -f $p.Name, $cat)
            if ($cat -eq "Public") { $isPublic = $true }
            try {
                $ips += @(Get-NetIPAddress -InterfaceIndex $p.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
                          Where-Object { $_.IPAddress -notmatch '^(127\.|169\.254\.)' } |
                          Select-Object -ExpandProperty IPAddress)
            } catch {}
        }
    } catch {}
    $ips = @($ips | Select-Object -Unique)

    $rules = @()
    try {
        $r = Get-NetFirewallRule -DisplayName "SleepController 3000" -ErrorAction SilentlyContinue
        if (-not $r) {
            New-NetFirewallRule -DisplayName "SleepController 3000" -Direction Inbound `
                -LocalPort 3000 -Protocol TCP -Action Allow -Profile Private,Domain -ErrorAction Stop | Out-Null
            Log "lan: added the inbound firewall rule for port 3000 (Private+Domain)"
        } elseif ("$($r.Enabled)" -ne "True") {
            Enable-NetFirewallRule -DisplayName "SleepController 3000" -ErrorAction SilentlyContinue
            Log "lan: the port-3000 firewall rule was DISABLED -- re-enabled it"
        }
    } catch { Log "lan: could not ensure the port-3000 firewall rule: $_" }
    # The HDS watch app's default port (Apple Watch heart rate over Wi-Fi). Ensured here, not only
    # at startup: a self-update restarts the API (which listens on 3476) but not this script.
    try {
        $h = Get-NetFirewallRule -DisplayName "SleepController HDS 3476" -ErrorAction SilentlyContinue
        if (-not $h) {
            New-NetFirewallRule -DisplayName "SleepController HDS 3476" -Direction Inbound `
                -LocalPort 3476 -Protocol TCP -Action Allow -Profile Private,Domain -ErrorAction Stop | Out-Null
            Log "lan: added the inbound firewall rule for port 3476 (HDS, Apple Watch heart rate)"
        } elseif ("$($h.Enabled)" -ne "True") {
            Enable-NetFirewallRule -DisplayName "SleepController HDS 3476" -ErrorAction SilentlyContinue
        }
    } catch { Log "lan: could not ensure the port-3476 firewall rule: $_" }

    if ($isPublic) {
        # Scoped to LocalSubnet: this opens 3000 to devices on the same network only, never to
        # the internet, which is the minimum that lets the phone in while Windows insists the
        # network is Public.
        try {
            if (-not (Get-NetFirewallRule -DisplayName "SleepController 3000 (LocalSubnet)" -ErrorAction SilentlyContinue)) {
                New-NetFirewallRule -DisplayName "SleepController 3000 (LocalSubnet)" -Direction Inbound `
                    -LocalPort 3000 -Protocol TCP -Action Allow -Profile Public `
                    -RemoteAddress LocalSubnet -ErrorAction Stop | Out-Null
                Log "lan: this network is categorised PUBLIC (which blocks the phone) -- added a port-3000 rule limited to the local subnet"
            }
        } catch { Log "lan: could not add the local-subnet rule: $_" }
    }

    # Report what the rules ACTUALLY say, not what we meant to create. A rule that already
    # existed was made once for one profile and never revisited, so its real Profile/Enabled/
    # Action is the only thing worth publishing -- and `covered` answers the question the
    # person is really asking: will the phone get in on the network this box is on now.
    $covered = $false
    try {
        $cats = @(@(Get-NetConnectionProfile -ErrorAction SilentlyContinue) |
                  ForEach-Object { "$($_.NetworkCategory)" } | Select-Object -Unique)
        foreach ($name in @("SleepController 3000", "SleepController 3000 (LocalSubnet)")) {
            $fr = Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue
            if (-not $fr) { continue }
            $prof = "$($fr.Profile)"; $en = "$($fr.Enabled)"; $act = "$($fr.Action)"
            $rules += ("{0}={1}/{2}/{3}" -f $name.Replace("SleepController 3000", "3000"), $prof, $en, $act)
            if ($en -eq "True" -and $act -eq "Allow") {
                foreach ($c in $cats) {
                    # A firewall rule's Profile says "Domain" ("Domain, Private"), while a
                    # connection profile's NetworkCategory says "DomainAuthenticated" -- so
                    # "Domain, Private" -match "DomainAuthenticated" was false and a box on a
                    # domain network always reported covered=false, even with the rule this
                    # function itself creates for Private+Domain (audit 2026-09-25). Match on the
                    # firewall's name for the category.
                    $fwProf = if ($c -eq "DomainAuthenticated") { "Domain" } else { $c }
                    if ($prof -match "Any" -or $prof -match $fwProf) { $covered = $true }
                }
            }
        }
    } catch {}

    $url = $null
    if ($ips.Count -gt 0) { $url = "http://$($ips[0]):3000" }
    $detail = ("{0} | profiles: {1} | rules: {2}" -f $url, ($profiles -join ","), ($rules -join ","))
    if ($detail -ne $script:lanLastDetail) {
        Log "lan: $detail"
        $script:lanLastDetail = $detail
    }
    try {
        $state = @{ url = $url; ips = $ips; profiles = $profiles; rules = $rules
                    public = $isPublic; covered = $covered; ts = (Get-Date -Format o) }
        Set-Content -Path (Join-Path $run "lan.state") -Value ($state | ConvertTo-Json -Compress) -Encoding ASCII
    } catch {}
}

# --- tailscale/funnel self-heal -----------------------------------------------------------------
# Targets the "502 then TLS failure" outage signature: tailscale's backend drops, or the funnel
# (HTTPS ingress that exposes port 3000) goes stale, while api/daemon/web all stay perfectly
# healthy -- silently cutting off remote/phone access with nothing LOCAL to notice. Checked once
# per supervise tick; on a bad reading, try `tailscale up` + `tailscale funnel --bg 3000` once,
# then fold into the SAME storm/backoff bookkeeping as api/daemon/web (Test-CanRestart/
# Clear-StormState, extended above with a "tailscale" key) so a persistently broken tailscale
# can't hot-loop `tailscale up` forever -- it holds + raises CRITICAL exactly like any other
# repeatedly-failing component. No-op (cleanly) if tailscale isn't installed.
$script:tailscaleCmd = (Get-Command tailscale -ErrorAction SilentlyContinue)
$script:tailscaleStateFile = Join-Path $run "tailscale.state"
$script:tailscaleNextAction = Get-Date          # rate limit for `tailscale up` / `funnel`
$script:tailscaleLastLogged = ""                 # last state line logged (log on change only)
$script:tailscaleLoggedAt = Get-Date "2000-01-01"
function Write-TailscaleState([string]$state) {
    # Published through the health relay's remote_access check (diagnostics.py), so an off-box
    # operator sees WHY the remote UI is down instead of a restart-storm alert about it.
    try { Set-Content -Path $script:tailscaleStateFile -Value $state -Encoding ASCII } catch {}
    $now = Get-Date
    if ($state -ne $script:tailscaleLastLogged -or ($now - $script:tailscaleLoggedAt).TotalMinutes -ge 60) {
        Log "tailscale: $state"
        $script:tailscaleLastLogged = $state
        $script:tailscaleLoggedAt = $now
    }
}
function Tailscale-BackendState {
    # "Running" | "NeedsLogin" | "NeedsMachineAuth" | "Stopped" | "NoState" | "Unknown"
    try {
        $statusJson = & tailscale status --json 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $statusJson) { return "Unknown" }
        $status = ($statusJson | Out-String) | ConvertFrom-Json -ErrorAction Stop
        $bs = [string]$status.BackendState
        if (-not $bs) { return "Unknown" }
        return $bs
    } catch { return "Unknown" }
}
function Tailscale-FunnelUp {
    try {
        $funnelOut = (& tailscale funnel status 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0) { return $false }
        if ($funnelOut -notmatch 'https://') { return $false }   # no active https funnel entry
        # Record the funnel URL so the health snapshot can publish it (see health_snapshot.py).
        # This is what lets an off-site operator query /diag LIVE instead of waiting on the
        # 3-minute snapshot cadence -- the difference between polling and actually debugging.
        # Deliberate exposure, approved by the operator: the URL is an attack surface, but the
        # dashboard behind it requires auth and /diag 404s without DIAG_TOKEN.
        try {
            $m = [regex]::Match($funnelOut, 'https://[A-Za-z0-9\.\-]+\.ts\.net')
            if ($m.Success) {
                Set-Content -Path (Join-Path $run "funnel.url") -Value $m.Value -Encoding ASCII
            }
        } catch {}
        return $true
    } catch { return $false }
}
function Tailscale-Healthy {
    if (-not $script:tailscaleCmd) { return $true }   # not installed -- nothing to supervise
    if ((Tailscale-BackendState) -ne "Running") { return $false }
    return (Tailscale-FunnelUp)
}
# Remote access is not sleep control. The daemon steers the bed whether or not the funnel is
# up, so this never storms, never raises watchdog.alert, and never hot-loops `tailscale up`:
# on 2026-09-18 that loop ran every 16 s against a backend that was NOT LOGGED IN (which
# `tailscale up` cannot fix without a browser), tripped the restart-storm hold twice in ten
# minutes and put the whole health report on DEGRADED for an evening's sleep it had no bearing
# on. Now: read the backend's own state, act only where an action can help, at most once per
# 10 minutes, and record the state for the health relay (remote_access check).
function Ensure-Tailscale {
    if (-not $script:tailscaleCmd) { return }
    $bs = Tailscale-BackendState
    if ($bs -eq "Running") {
        if (Tailscale-FunnelUp) {
            Write-TailscaleState "Running (funnel up)"
            Clear-StormState "tailscale"
            return
        }
        Write-TailscaleState "NoFunnel (backend running, no https funnel on 3000)"
        if ((Get-Date) -lt $script:tailscaleNextAction) { return }
        $script:tailscaleNextAction = (Get-Date).AddMinutes(10)
        Log "tailscale: re-enabling the funnel on port 3000"
        try { & tailscale funnel --bg 3000 *> $null } catch { Log "WARN: 'tailscale funnel --bg 3000' failed: $_" }
        return
    }
    if ($bs -eq "NeedsLogin" -or $bs -eq "NeedsMachineAuth") {
        # Only a person can fix this (browser login / admin approval). Say so, do nothing.
        Write-TailscaleState "$bs (remote UI down until someone runs 'tailscale login' on the box; sleep control unaffected)"
        return
    }
    # Stopped / NoState / Unknown: the tailscaled Windows service may simply not be running
    # (NoState is what the CLI reports when it cannot reach a daemon with state). This watchdog
    # runs elevated, so it can start the service; then `tailscale up`, bounded so a backend that
    # wants a browser login cannot block the supervise loop. No more than every 10 min.
    Write-TailscaleState "$bs (backend not running)"
    if ((Get-Date) -lt $script:tailscaleNextAction) { return }
    $script:tailscaleNextAction = (Get-Date).AddMinutes(10)
    try {
        $svc = Get-Service -Name "Tailscale" -ErrorAction SilentlyContinue
        if ($svc -and $svc.Status -ne "Running") {
            Log "tailscale: service '$($svc.Name)' is $($svc.Status); starting it"
            Start-Service -Name $svc.Name -ErrorAction Stop
            Start-Sleep -Seconds 5
        }
    } catch { Log "WARN: could not start the Tailscale service: $_" }
    Log "tailscale: backend state '$bs'; running 'tailscale up' (next attempt in 10 min at the earliest)"
    # With TS_AUTHKEY in deploy\.env this is fully automatic. Without one, a logged-out node
    # can only be re-attached by a human in a browser -- `tailscale up` then prints a login URL
    # and gives up. Capture that URL to .run\tailscale-login.url so the dashboard can offer it
    # as one tap on the LAN. It is a CREDENTIAL (it would let anyone join the tailnet), so it is
    # never logged here and never published: watchdog.log and the health snapshot are public.
    $upOut = ""
    try {
        if ($env:TS_AUTHKEY) {
            $upOut = (& tailscale up --authkey $env:TS_AUTHKEY --timeout 20s 2>&1 | Out-String)
        } else {
            $upOut = (& tailscale up --timeout 20s 2>&1 | Out-String)
        }
    } catch { $upOut = "$_" }
    # NoState with the service running (2026-12-15: all night, every 10 min, `tailscale up`
    # changed nothing): on Windows the backend runs only while the user who connected it is
    # signed in to the tray app, unless the node is in UNATTENDED mode. A reboot or a closed
    # tray app leaves it NoState until someone opens Tailscale. Ask for unattended mode once
    # per attempt (a no-op where it is already on), so the next reboot cannot strand it again.
    if ($bs -eq "NoState") {
        try {
            $ua = (& tailscale up --unattended --timeout 20s 2>&1 | Out-String)
            if ($ua -match 'https://login\.tailscale\.com/\S+') { $upOut = $ua }
        } catch {}
        try {
            $svc2 = Get-Service -Name "Tailscale" -ErrorAction SilentlyContinue
            if ($svc2 -and $svc2.Status -eq "Running") {
                Log "tailscale: the service is running but the backend reports NoState -- the node is not connected for this Windows user (not in unattended mode). On the box: open Tailscale from the Start menu and Connect (once logged in, Preferences > Run unattended keeps it up across reboots)."
            }
        } catch {}
    }
    # What `tailscale up` said, minus anything that could be a credential or an address
    # (watchdog.log is published): the first line, URLs and IPs removed.
    try {
        $said = (($upOut -split "`n") | Where-Object { $_.Trim() } | Select-Object -First 1)
        if ($said) {
            $said = [regex]::Replace($said, 'https?://\S+', '<url>')
            $said = [regex]::Replace($said, '\b\d{1,3}(\.\d{1,3}){3}\b', '<ip>')
            $said = [regex]::Replace($said, '--authkey\s+\S+', '--authkey <hidden>')
            if ($said.Length -gt 160) { $said = $said.Substring(0, 160) }
            Log "tailscale: 'tailscale up' said: $said"
        }
    } catch {}
    try {
        $loginFile = Join-Path $run "tailscale-login.url"
        $m = [regex]::Match($upOut, 'https://login\.tailscale\.com/\S+')
        if ($m.Success) {
            Set-Content -Path $loginFile -Value $m.Value -Encoding ASCII
            Log "tailscale: a BROWSER LOGIN is needed to restore remote access -- open the dashboard on the LAN for the one-tap link, or put TS_AUTHKEY in deploy\.env for an automatic re-attach"
        } else {
            Remove-Item -Path $loginFile -Force -ErrorAction SilentlyContinue
        }
    } catch {}
    try { & tailscale funnel --bg 3000 *> $null } catch { Log "WARN: 'tailscale funnel --bg 3000' failed: $_" }
}

# --- post-restart smoke test --------------------------------------------------------------------
# Once things have had ~40s to come up, verify the whole stack actually works end to end -- this
# catches a broken deploy (bad build, import error, wrong port, dead creds) immediately instead of
# discovering it hours later. Runs once per arm (see Handle-RestartRequest's "all" case and
# Handle-UpdateRequest, both of which re-arm $script:smokeTestAt/$script:smokeTestDone), on
# whichever supervise pass first crosses the armed deadline, so it never blocks the loop with an
# up-front sleep.
#
# The daemon is judged on TICKS, not on its heartbeat alone. run_daemon.py beats from process
# start, so a fresh heartbeat proves only that the process is alive, not that its control loop
# ever runs. The test re-checks every $smokeRecheckS until runtime_state.updated has ADVANCED
# twice (the first change can be run_daemon.py's one start-up stamp, which is not a tick) or the
# start-up allowance since the daemon was launched runs out. A slow start-up gets its full
# allowance (2026-09-25: a start-up of several minutes failed a 40 s smoke test and every build,
# the fix included, was rolled back); a daemon that dies (heartbeat stale), is restarted by
# Ensure-Daemon mid-test (it died or wedged) or never ticks still FAILS. api/web failures fail at
# once, since waiting cannot fix them.
$script:smokeProbe = $null
$script:smokeRecheckS = 20
function Test-SmokeDaemonTicks {
    # "" = ticking; "wait" = not yet, still inside the start-up allowance; anything else = failure
    $p = $script:smokeProbe
    if ($null -eq $p) {
        $script:smokeProbe = @{ startedAt = $script:daemonStartedAt; stamp = (Get-DaemonTickStamp); changes = 0; logged = $false }
        return "wait"
    }
    if ($p.startedAt -ne $script:daemonStartedAt) {
        return "daemon was restarted during the smoke test (it died or wedged)"
    }
    $stamp = Get-DaemonTickStamp
    if ($stamp -and $stamp -ne $p.stamp) { $p.changes = $p.changes + 1; $p.stamp = $stamp }
    if ($p.changes -ge 2) { return "" }
    if (((Get-Date) - $script:daemonStartedAt).TotalSeconds -ge $script:daemonStartupAllowanceS) {
        return "daemon made no tick progress within ${script:daemonStartupAllowanceS}s of starting"
    }
    return "wait"
}
function Invoke-SmokeTest {
    $script:smokeTestDone = $true
    $failures = @()
    try {
        $resp = Invoke-RestMethod -Uri "http://localhost:8000/health" -TimeoutSec 5 -ErrorAction Stop
        if (-not $resp.ok) { $failures += "api /health responded but ok!=true" }
    } catch {
        $failures += "api /health unreachable: $($_.Exception.Message)"
    }
    if (-not (Port-Alive 3000)) { $failures += "web not listening on port 3000" }
    $waiting = $false
    if (-not (Daemon-Alive)) {
        $failures += "daemon heartbeat stale/missing"
    } else {
        $tick = Test-SmokeDaemonTicks
        if ($tick -eq "wait") { $waiting = $true }
        elseif ($tick) { $failures += $tick }
    }
    if ($waiting -and $failures.Count -eq 0) {
        $script:smokeTestDone = $false
        $script:smokeTestAt = (Get-Date).AddSeconds($script:smokeRecheckS)
        if (-not $script:smokeProbe.logged) {
            Log "smoke test: api and web up, daemon alive; waiting for its control loop to tick (up to ${script:daemonStartupAllowanceS}s from its start)"
            $script:smokeProbe.logged = $true
        }
        return
    }
    $script:smokeProbe = $null

    $resultPath = Join-Path $run "smoke.result"
    if ($failures.Count -eq 0) {
        Set-Content -Path $resultPath -Value "SMOKE PASS" -Encoding ASCII
        Log "smoke test: SMOKE PASS"
        $script:pendingRollback = $null   # this deploy is verified good -- nothing to roll back
        Save-PendingRollback $null
        # A commit that failed once and now passes (a manual update, or the retry window) may be
        # auto-deployed again.
        $df = Read-DeployFailed
        if ($df -and $df.sha -eq (Get-HeadSha)) {
            Remove-Item -Path $script:deployFailedFile -Force -ErrorAction SilentlyContinue
        }
    } else {
        $msg = "SMOKE FAIL: " + ($failures -join "; ")
        Set-Content -Path $resultPath -Value $msg -Encoding ASCII
        Log "smoke test: $msg"
        Write-Alert $msg
        if ($script:pendingRollback -ne $null) { Invoke-DeployRollback $msg }
    }
}

# --- last-known-good commit ---------------------------------------------------------------------
# A rollback to "the previous HEAD" is only as good as that HEAD, and on 2026-09-25 it was not: the
# fix deployed at 14:51 failed its smoke test and was reverted to 81897bd, which had the very
# start-up stall the fix removed, so the box stayed down. A commit is recorded as known-good only
# once it has RUN healthy -- api and web listening, daemon heartbeat fresh AND runtime_state.updated
# advancing between checks -- for $lkgHealthyMinutes without a break, and never while a deploy is
# still on probation. Invoke-DeployRollback reverts to that commit. Persisted in
# .run\last-known-good.json (a commit hash and a time, nothing else) so it survives restarts.
$script:lkgFile = Join-Path $run "last-known-good.json"
$script:lkgHealthyMinutes = 15
$script:lkgCheckEveryS = 60
$script:lkgTickFreshS = 180
$script:lkgCheckAt = (Get-Date).AddSeconds(60)
$script:lkgSha = $null           # the HEAD whose healthy run is being timed
$script:lkgHealthySince = $null
$script:lkgLastStamp = $null
$script:lkgRecordedSha = $null   # HEAD already recorded; the check is free from then on
function Get-HeadSha {
    try {
        $s = (& git -C $Root rev-parse HEAD 2>$null | Select-Object -First 1)
        if ($s -and $s.Trim() -match '^[0-9a-fA-F]{40}$') { return $s.Trim() }
    } catch {}
    return $null
}
function Read-ShaRecord([string]$path) {
    try {
        if (Test-Path $path) {
            $j = (Get-Content -Path $path -Raw -Encoding UTF8 | ConvertFrom-Json)
            if ($j -and $j.sha -and ([string]$j.sha) -match '^[0-9a-fA-F]{7,40}$') { return $j }
        }
    } catch {}
    return $null
}
function Read-LastKnownGood { return (Read-ShaRecord $script:lkgFile) }
function Update-LastKnownGood {
    if ((Get-Date) -lt $script:lkgCheckAt) { return }
    $script:lkgCheckAt = (Get-Date).AddSeconds($script:lkgCheckEveryS)
    try {
        $head = Get-HeadSha
        if (-not $head -or $head -eq $script:lkgRecordedSha) { return }
        if ($head -ne $script:lkgSha) {
            $script:lkgSha = $head; $script:lkgHealthySince = $null; $script:lkgLastStamp = $null
        }
        $healthy = ($null -eq $script:pendingRollback) -and (Port-Alive 8000) -and (Port-Alive 3000) -and (Daemon-Alive)
        $stamp = $null
        if ($healthy) {
            # an unreadable stamp restarts the clock: known-good needs evidence, not its absence
            $stamp = Get-DaemonTickStamp
            $age = Get-TickStampAgeSeconds $stamp
            $healthy = [bool]($stamp -and $stamp -ne $script:lkgLastStamp -and $null -ne $age -and $age -le $script:lkgTickFreshS)
        }
        $script:lkgLastStamp = $stamp
        if (-not $healthy) { $script:lkgHealthySince = $null; return }
        if ($null -eq $script:lkgHealthySince) { $script:lkgHealthySince = Get-Date; return }
        $mins = ((Get-Date) - $script:lkgHealthySince).TotalMinutes
        if ($mins -lt $script:lkgHealthyMinutes) { return }
        $cur = Read-LastKnownGood
        if (-not ($cur -and $cur.sha -eq $head)) {
            (@{ sha = $head; recorded = (Get-Date -Format o) } | ConvertTo-Json) |
                Set-Content -Path $script:lkgFile -Encoding UTF8
            Log ("last-known-good: recorded {0} (api, web and daemon ticks healthy for {1} min)" -f $head, [int]$mins)
        }
        $script:lkgRecordedSha = $head
    } catch { Log "WARN: last-known-good check failed: $_" }
}

# A commit that failed its smoke test and was rolled back. Without this Check-AutoUpdate saw
# origin ahead again and redeployed the same commit ten minutes later: a restart into the same
# failure, then another rollback, all night. Retried after $deployFailedRetryHours (a failure can
# be environmental), or at once when origin moves on; a manual update is never blocked.
$script:deployFailedFile = Join-Path $run "deploy-failed.json"
$script:deployFailedRetryHours = 6
function Read-DeployFailed { return (Read-ShaRecord $script:deployFailedFile) }

# --- deploy rollback: undo a self-update that fails its post-restart smoke test -----------------
# Handle-UpdateRequest captured the pre-update commit ($priorSha) and armed $script:pendingRollback
# BEFORE resetting to the new branch; if the smoke test that follows the resulting restart fails,
# revert to the LAST-KNOWN-GOOD commit (see Update-LastKnownGood), or to the pre-update commit
# when none is recorded (or it is gone from the repository), and restart once more. The target is
# never the commit that is failing: if it would be, this alerts and leaves the tree alone rather
# than reset onto itself. Never retries more than once per update (pendingRollback is cleared
# unconditionally below) -- a rollback target that ALSO fails its smoke test just logs CRITICAL
# again on that next pass rather than bouncing forever.
function Invoke-DeployRollback([string]$why, [switch]$BeforeRestart) {
    # -BeforeRestart (replay gate): the new code never ran, so go back to exactly the commit that
    # is still running and restart nothing.
    $rb = $script:pendingRollback
    $script:pendingRollback = $null
    Save-PendingRollback $null
    $failing = Get-HeadSha
    if (-not $failing -and $rb -and $rb.deployedSha) { $failing = [string]$rb.deployedSha }
    $branch = if ($rb) { $rb.branch } else { "" }
    if ($failing) {
        try {
            (@{ sha = $failing; branch = $branch; at = (Get-Date -Format o); reason = $why } | ConvertTo-Json) |
                Set-Content -Path $script:deployFailedFile -Encoding UTF8
        } catch { Log "WARN: could not record the failed deploy: $_" }
    }
    $target = $null; $source = $null
    $lkg = $null
    if (-not $BeforeRestart) { $lkg = Read-LastKnownGood }
    if ($lkg) {
        & git -C $Root cat-file -e "$($lkg.sha)^{commit}" 2>$null
        if ($LASTEXITCODE -eq 0) { $target = [string]$lkg.sha; $source = "last-known-good commit" }
        else { Log "WARN: last-known-good $($lkg.sha) is not in the repository -- falling back to the pre-update commit" }
    }
    if (-not $target -and $rb -and $rb.priorSha) { $target = [string]$rb.priorSha; $source = "pre-update commit" }
    if (-not $target) {
        Log "CRITICAL: smoke test failed after self-update but no prior commit was captured -- cannot auto-rollback; needs manual attention"
        Write-Alert "smoke test FAILED after self-update; no prior SHA captured -- manual rollback needed"
        return
    }
    if ($failing -and $target -eq $failing) {
        Log "CRITICAL: smoke test FAILED on $failing, which is also the rollback target ($source) -- not resetting onto the failing commit; needs manual attention"
        Write-Alert "smoke test FAILED on $failing and the rollback target ($source) is that same commit -- no rollback, needs manual attention"
        return
    }
    $check = "smoke test FAILED after"
    if ($BeforeRestart) { $check = "replay gate FAILED for the" }
    Log "CRITICAL: $check self-update to '$branch' ($failing) -- rolling back to the $source $target"
    try {
        $resetOut = & git -C $Root reset --hard $target 2>&1
        $resetOk = ($LASTEXITCODE -eq 0)
        ($resetOut | Out-String) -split "`n" | Where-Object { $_.Trim() } | ForEach-Object { Log "rollback git: $_" }
        if (-not $resetOk) {
            Log "CRITICAL: rollback 'git reset --hard $target' FAILED -- system is left on the broken deploy"
            Write-Alert "auto-rollback FAILED (git reset to $target failed) -- system is on a broken deploy, needs manual attention"
            return
        }
        if ($BeforeRestart) {
            Log "rollback: $source $target is back on disk (nothing restarted: it is what is running)"
            return
        }
        Write-Alert "auto-rolled-back self-update (branch '$branch') after smoke test failure -- reverted to the $source $target"
        # reuse the EXISTING restart.request protocol -- never kill a process directly here
        Set-Content -Path $script:restartRequestFile -Value "all" -Encoding ASCII
        Log "rollback: restart requested to bring the reverted build up (smoke test re-arms automatically)"
    } catch {
        Log "CRITICAL: rollback handler crashed: $_"
        Write-Alert "auto-rollback handler crashed: $_"
    }
}

$ip = (Get-NetIPAddress -AddressFamily IPv4 -PrefixOrigin Dhcp -ErrorAction SilentlyContinue |
       Where-Object { $_.IPAddress -like "192.168.*" -or $_.IPAddress -like "10.*" } |
       Select-Object -First 1).IPAddress
Log "supervising; iPhone URL (same WiFi): http://${ip}:3000  login=$($env:DASHBOARD_USER)  live=$($env:SLEEPCTL_LIVE) dry_run=$($env:SLEEPCTL_DRY_RUN)"

$script:smokeTestAt = (Get-Date).AddSeconds(40)
$script:smokeTestDone = $false

# --- remote-visibility: how often to publish the health snapshot to GitHub ---------------------
# The operator's sandbox cannot reach this box's Tailscale funnel (network egress policy), but
# BOTH sides can reach GitHub -- so every $healthPublishEveryMin minutes the watchdog fires the
# publish-health script DETACHED (see the loop below). First push a couple minutes after boot so
# the components have settled.
# 3 min, not 10. The operator has no other way to see this box, so the publish interval IS the
# debugging latency: at 10 min a question like "did the power-cycle reconnect the band?" could
# not be answered for ten minutes, which is useless while someone is trying to get to sleep.
# Each snapshot is ~7KB and the branch is re-rooted to a single commit every push, so the cost of
# a shorter interval is bounded -- it does not accumulate.
$script:healthPublishEveryMin = 3
$script:healthPublishAt = (Get-Date).AddMinutes(2)

# --- remote-visibility: how often to publish FULL night data (biometrics, unencrypted) ---------
# Same GitHub-relay mechanism as health above, but this one is intentionally NOT scrubbed: the
# user decided their physiology data being public is fine, and that minimizing how often they
# have to touch the laptop matters more than keeping it private. Publishes raw sensor samples +
# reconstructed sleep architecture + onset/staging/steering detail to a public `night-data`
# branch so a Claude session can answer "did X work last night" from a plain `git fetch`, no
# script run by hand. Staggered a minute off the health publish so they don't collide.
$script:nightDataPublishEveryMin = 10
$script:nightDataPublishAt = (Get-Date).AddMinutes(3)

# --- daily maintenance: local + offsite DB backup --------------------------------------------
# Runs once per ~24h from the supervise loop. A consistent LOCAL snapshot (SQLite online-backup
# API, safe under WAL) protects months of physiology against DB corruption; the OFFSITE encrypted
# push (scripts\backup-encrypted.ps1, a clean no-op until BACKUP_AGE_RECIPIENT is set) protects
# against whole-machine loss. First run a few minutes after boot.
$script:dailyMaintEveryMin = 1440
$script:dailyMaintAt = (Get-Date).AddMinutes(5)

# --- auto-deploy: how often to check origin for a newer DEPLOY_BRANCH ---------------------------
# The operator merges fixes to main but (funnel blocked by egress policy) cannot reach this box to
# trigger a deploy. So the watchdog polls origin/<DEPLOY_BRANCH> every $autoUpdateEveryMin minutes
# and, when the box is strictly BEHIND (fast-forwardable -- never a divergent local tree), drops
# the SAME .run\update.request flag the operator-console Update button writes. The existing guarded
# path (Handle-UpdateRequest: fetch/reset/validate/restart/post-restart smoke test/auto-rollback)
# then performs the actual deploy, so a bad commit still rolls itself back. Opt out by setting
# SLEEPCTL_AUTO_UPDATE=0 in deploy\.env. First check a few minutes after boot so a fresh start
# settles before it can trigger a redeploy (staggered from the health-publish tick).
# Default to the branch this checkout is ACTUALLY ON, not a hardcoded "main". The old default
# was the single worst failure mode in this whole mechanism: a box checked out on a feature
# branch with DEPLOY_BRANCH unset polled origin/main forever, so every commit pushed to the
# branch it was really running was invisible to it -- it just sat stale, silently, and the
# divergence guard below then refused to deploy main over it, wedging it permanently. Deploying
# from the branch you're on is both what an unset value obviously MEANS and the only default
# that can't silently ignore the code being shipped to it. An explicit DEPLOY_BRANCH still wins.
$script:deployBranch = $env:DEPLOY_BRANCH
if (-not $script:deployBranch) {
    try {
        $cur = (& git -C $Root rev-parse --abbrev-ref HEAD 2>$null | Select-Object -First 1)
        if ($cur) { $cur = $cur.Trim() }
        if ($cur -and $cur -ne "HEAD") { $script:deployBranch = $cur }
    } catch {}
}
if (-not $script:deployBranch) { $script:deployBranch = "main" }
Log "auto-update: deploy branch = $($script:deployBranch)$(if ($env:DEPLOY_BRANCH) { ' (from DEPLOY_BRANCH)' } else { ' (from current checkout)' })"
$script:autoUpdateEnabled = ($env:SLEEPCTL_AUTO_UPDATE -ne "0")
# 2 min, not 10: a remote/cloud Claude session's only way to act on this box is to push, so this
# interval IS its round-trip latency. The check is one small `git fetch`; the induction guard and
# the failed-deploy hold below still decide whether anything actually restarts.
$script:autoUpdateEveryMin = 2
$script:autoUpdateAt = (Get-Date).AddMinutes(3)

function Check-AutoUpdate {
    if (-not $script:autoUpdateEnabled) { return }
    if ((Get-Date) -lt $script:autoUpdateAt) { return }
    $script:autoUpdateAt = (Get-Date).AddMinutes($script:autoUpdateEveryMin)
    # A manual/console update already pending? Don't stack another -- let it run first.
    if (Test-Path $script:updateRequestFile) { return }
    # NOT WHILE A RESTART WOULD DAMAGE THE SESSION. A redeploy restarts the daemon, and a
    # restart during INDUCTION re-arms the session as a fresh induction -- the onset detector
    # starts from zero and the +2F warm opener runs again on someone in the middle of falling
    # asleep. Session recovery covers every state PAST onset, so induction (and an armed nap,
    # whose deadline is in memory) is the unprotected window.
    #
    # The DAEMON decides that, because it is the side that knows: it appends " protect" to
    # .run\session.state (see _publish_session_state). This used to defer on ANY non-idle
    # state, and on 2026-09-21 a WAKE_RECOVERY that failed to end -- the band had been on its
    # charger since 05:28 -- held the day's deploy for over ten hours, including the
    # accelerometer fix the previous night's data loss had been waiting for.
    # Bounded at 3 h: an induction that long is itself broken, and must not strand an update.
    try {
        $sessFile = Join-Path $run "session.state"
        if (Test-Path $sessFile) {
            $sess = (Get-Content -Path $sessFile -Raw -ErrorAction Stop).Trim()
            $sessAge = (New-TimeSpan -Start (Get-Item $sessFile).LastWriteTime -End (Get-Date)).TotalMinutes
            if ($sessAge -lt 3 -and $sess -and $sess -match 'protect') {
                if ($script:updateDeferSince -eq $null) { $script:updateDeferSince = Get-Date }
                if (((Get-Date) - $script:updateDeferSince).TotalHours -lt 3) {
                    if ($script:updateDeferLogged -eq $null -or ((Get-Date) - $script:updateDeferLogged).TotalMinutes -ge 60) {
                        Log "auto-update: a restart would damage this session (state=$sess) -- deferring the deploy"
                        $script:updateDeferLogged = Get-Date
                    }
                    return
                }
                Log "auto-update: session '$sess' has been running over 3 h -- deploying anyway"
            } else {
                $script:updateDeferSince = $null
            }
        }
    } catch {}
    try {
        & git -C $Root fetch --prune --quiet origin $script:deployBranch 2>$null
        if ($LASTEXITCODE -ne 0) { return }   # transient network/git error -- retry next window
        $head = (& git -C $Root rev-parse HEAD 2>$null | Select-Object -First 1)
        $remote = (& git -C $Root rev-parse "origin/$script:deployBranch" 2>$null | Select-Object -First 1)
        if (-not $head -or -not $remote) { return }
        $head = $head.Trim(); $remote = $remote.Trim()
        if ($head -eq $remote) { return }   # already current
        # Not the commit that just failed its smoke test and was rolled back (see Read-DeployFailed).
        $failed = Read-DeployFailed
        if ($failed -and $failed.sha -eq $remote) {
            $failedAgeH = ((Get-Date) - (Get-Item $script:deployFailedFile).LastWriteTime).TotalHours
            if ($failedAgeH -lt $script:deployFailedRetryHours) {
                if ($script:deployFailedLoggedSha -ne $remote) {
                    Log ("auto-update: origin/{0} ({1}) failed its smoke test or replay gate and was rolled back -- not redeploying it for {2} h unless origin moves on" -f $script:deployBranch, $remote, $script:deployFailedRetryHours)
                    $script:deployFailedLoggedSha = $remote
                }
                return
            }
        }
        # Prefer a clean fast-forward: HEAD must be an ANCESTOR of origin/<branch>. A divergent
        # local tree (someone committed locally) used to just stop here forever, silently, until a
        # human noticed and intervened by hand -- observed in practice: this checkout is a pure
        # deploy target (per the design in docs/CLAUDE_REMOTE_OPS.md and BACKUP_SETUP.md, it's
        # never meant to hold unique unpushed work), so a wedged-forever state here is worse than
        # the tiny risk of discarding something that shouldn't have been there in the first place.
        # So: still refuse to blindly discard anything -- but PRESERVE the diverged commits under a
        # local-only rescue tag (never pushed, so it can't leak anything) before proceeding, and
        # deploy anyway. That turns "stuck forever, needs a human to notice and fix it" into
        # "self-heals automatically, with a recovery point left behind just in case."
        & git -C $Root merge-base --is-ancestor HEAD "origin/$script:deployBranch" 2>$null
        if ($LASTEXITCODE -ne 0) {
            $rescueTag = "rescue/{0}-{1}" -f $script:deployBranch, (Get-Date -Format "yyyyMMdd-HHmmss")
            & git -C $Root tag $rescueTag HEAD 2>$null
            $msg = "auto-update: local HEAD ($head) diverged from origin/$($script:deployBranch) ($remote) -- " +
                   "tagged the diverged commit(s) as '$rescueTag' (local only, never pushed) and deploying anyway"
            Log "CRITICAL: $msg"
            Write-Alert $msg
        }
        Log "auto-update: origin/$($script:deployBranch) is ahead ($head -> $remote); requesting guarded self-update"
        Set-Content -Path $script:updateRequestFile -Value $script:deployBranch -Encoding ASCII
    } catch {
        Log "WARN: auto-update check failed: $_"
    }
}

while ($true) {
    # Auto-deploy check FIRST: if origin/<DEPLOY_BRANCH> is ahead, this drops .run\update.request,
    # which Handle-UpdateRequest (next line, same tick) then executes through the guarded path.
    Check-AutoUpdate
    # Update BEFORE restart so a same-tick "all" restart request written by Handle-UpdateRequest
    # (on a successful update) is picked up immediately by Handle-RestartRequest below, instead
    # of waiting for the next ~15s tick.
    Handle-UpdateRequest
    Handle-RestartRequest
    # Web rebuild AFTER restart handling: on a green build it stops web here, and the web check
    # below (same tick) relaunches it on the fresh .next. A failed build never touches web.
    Handle-WebBuildRequest

    # Optional Verity cardiac forwarder (opt-in; non-critical). Launched/relaunched here so it
    # self-heals, but deliberately NOT part of the api/daemon/web health gate below.
    # The reset request is handled FIRST: it may kill a wedged forwarder, and Ensure-Verity on the
    # same tick then relaunches it against the freshly-restarted Bluetooth stack.
    Handle-BluetoothResetRequest
    Ensure-Verity
    Ensure-WakePlugDeps
    Ensure-Http2
    Ensure-OnnxRuntime
    Ensure-OssSidecar
    Ensure-DreamtModel
    Ensure-MesaModel

    if (-not (Port-Alive 8000)) {
        if (Test-CanRestart "api") {
            Log ("api not listening; starting (restart #{0} in window)" -f $script:restartHistory["api"].Count)
            Stop-ComponentProcesses "api"   # best-effort: clear any lingering api before starting a clean one
            Start-Api | Out-Null; Start-Sleep -Seconds 3
        }
    } else {
        Clear-StormState "api"
    }

    Ensure-Daemon

    if (-not (Port-Alive 3000)) {
        if (Test-CanRestart "web") {
            Log ("web not listening; starting (restart #{0} in window)" -f $script:restartHistory["web"].Count)
            Stop-ComponentProcesses "web"   # best-effort: clear any lingering web before starting a clean one
            Start-Web | Out-Null; Start-Sleep -Seconds 3
        }
    } else {
        Clear-StormState "web"
    }

    Ensure-LanAccess
    Ensure-Tailscale

    # Invoke-SmokeTest marks itself done, or re-arms a short re-check while the daemon starts.
    if (-not $script:smokeTestDone -and (Get-Date) -ge $script:smokeTestAt) {
        Invoke-SmokeTest
    }
    Update-LastKnownGood

    # --- off-box dead-man's-switch (e.g. healthchecks.io) ---------------------------------------
    # If ALL supervised components (api, daemon, web) are healthy THIS cycle, ping HEALTHCHECKS_URL
    # (read from deploy\.env, loaded into $env: at startup above). If ANY of them is down/unhealthy,
    # SKIP the ping on purpose -- a MISSED ping is what triggers the external alert, so this single
    # mechanism reports BOTH "the box is completely dark" (no pings at all -- power/network/OS
    # failure) and "the box is up but broken" (a component down, so pings stop even though the
    # laptop itself is fine). Cleanly a no-op if HEALTHCHECKS_URL is unset/blank. Best-effort: a
    # network hiccup reaching the external service must never affect the supervise loop.
    if ($env:HEALTHCHECKS_URL) {
        $allHealthy = (Port-Alive 8000) -and (Daemon-Alive) -and (Port-Alive 3000)
        if ($allHealthy) {
            try {
                Invoke-RestMethod -Uri $env:HEALTHCHECKS_URL -Method Post -TimeoutSec 10 -ErrorAction Stop | Out-Null
            } catch {
                Log "WARN: healthcheck ping failed: $_"
            }
        }
    }

    # --- remote-visibility: publish scrubbed operational-health snapshot to GitHub --------------
    # An off-site Claude cannot reach this box's funnel (egress policy) but CAN read GitHub, and
    # this box can push to GitHub -- so every ~10 min push a secrets-free / biometrics-free health
    # snapshot (the /diag diagnosis) to the orphan `health` branch. That gives the operator remote
    # VISIBILITY; ACTION still flows back through the existing self-update path (a merged fix on
    # main is pulled by Handle-UpdateRequest). Launched DETACHED via Start-Process so a slow or
    # hung git push can NEVER stall this supervise loop -- publish-health.ps1 records its own
    # verdict in .run\health-publish.result. Cleanly a no-op if the script isn't present yet
    # (e.g. an older checkout that hasn't self-updated to this version).
    if ((Get-Date) -ge $script:healthPublishAt) {
        $script:healthPublishAt = (Get-Date).AddMinutes($script:healthPublishEveryMin)
        try {
            $hp = Join-Path $Root "scripts\publish-health.ps1"
            if (Test-Path $hp) {
                Start-Process -FilePath "powershell" -WindowStyle Hidden `
                    -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $hp) | Out-Null
            }
        } catch {
            Log "WARN: could not launch publish-health: $_"
        }
    }

    # --- remote-visibility: publish FULL night data (biometrics, unencrypted, by request) -------
    if ((Get-Date) -ge $script:nightDataPublishAt) {
        $script:nightDataPublishAt = (Get-Date).AddMinutes($script:nightDataPublishEveryMin)
        try {
            $ndp = Join-Path $Root "scripts\publish-night-data.ps1"
            if (Test-Path $ndp) {
                Start-Process -FilePath "powershell" -WindowStyle Hidden `
                    -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $ndp) | Out-Null
            }
        } catch {
            Log "WARN: could not launch publish-night-data: $_"
        }
    }

    # --- daily maintenance: local + offsite DB backup ------------------------------------------
    if ((Get-Date) -ge $script:dailyMaintAt) {
        $script:dailyMaintAt = (Get-Date).AddMinutes($script:dailyMaintEveryMin)
        # 1. consistent LOCAL DB snapshot (keep 7), independent of the offsite leg. maybe_run_backup
        #    is idempotent-per-day (gated on the newest snapshot's age) and safe under WAL via the
        #    SQLite online-backup API. Best-effort: a failure just logs and we try again tomorrow.
        if ($env:SLEEPCTL_DB) {
            try {
                & $py -c "from sleepctl.storage.backup import maybe_run_backup; import sys; r=maybe_run_backup(sys.argv[1], keep=7, interval_hours=24); print(r or 'recent-backup-exists')" $env:SLEEPCTL_DB 2>&1 |
                    ForEach-Object { Log "daily-backup: $_" }
            } catch { Log "WARN: daily local DB backup failed: $_" }
        }
        # 2. OFFSITE encrypted backup, launched DETACHED so a slow git push can't stall the loop.
        #    Cleanly exits 0 as "not configured" until BACKUP_AGE_RECIPIENT is set in deploy\.env.
        try {
            $bk = Join-Path $Root "scripts\backup-encrypted.ps1"
            if (Test-Path $bk) {
                Start-Process -FilePath "powershell" -WindowStyle Hidden `
                    -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $bk) | Out-Null
            }
        } catch { Log "WARN: could not launch offsite backup: $_" }
    }

    Set-Content -Path (Join-Path $run "watchdog.heartbeat") -Value (Get-Date -Format o)
    Start-Sleep -Seconds 15
}
