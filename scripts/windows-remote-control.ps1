# SleepController -- keep a Claude Code Remote Control server running on this box.
#
# With it running, claude.ai/code, the Claude mobile app, and claude.ai projects can open a full
# Claude Code session ON THIS MACHINE on demand (account-authenticated; nothing is exposed on the
# public internet, unlike the Tailscale funnel). Each on-demand session gets its own git worktree
# (--spawn worktree) so it can never collide with the live deploy checkout, which the watchdog's
# self-updater hard-resets to origin.
#
# Registered by scripts\register-remote-control.ps1 (boot + logon, NOT elevated). Run by hand:
#   powershell -ExecutionPolicy Bypass -File scripts\windows-remote-control.ps1
#
# Restarts the server whenever it exits; quick failures back off up to 10 min. A workspace that
# has never been trusted fails fast with "Workspace not trusted" -- run `claude` once in the repo
# and accept the trust prompt.

$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot
$run = Join-Path $Root ".run"
New-Item -ItemType Directory -Force -Path $run | Out-Null
$log = Join-Path $run "remote-control.log"
$out = Join-Path $run "remote-control.out"
function Log($m) { Add-Content -Path $log -Value ("{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m) }

function Find-Claude {
    $p = Join-Path $env:USERPROFILE ".local\bin\claude.exe"
    if (Test-Path $p) { return $p }
    $c = Get-Command claude -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    return $null
}

function Server-Running {
    try {
        $p = Get-CimInstance Win32_Process -Filter "Name='claude.exe'" -ErrorAction Stop |
             Where-Object { $_.CommandLine -and $_.CommandLine -match 'remote-control' }
        return [bool]$p
    } catch { return $false }
}

$rcArgs = @('remote-control', '--name', 'sleepctl-box', '--spawn', 'worktree', '--permission-mode', 'auto')
$backoff = 15
Log "supervisor starting (root=$Root)"
while ($true) {
    if (Server-Running) { Start-Sleep -Seconds 60; continue }   # started by hand or another instance
    $claude = Find-Claude
    if (-not $claude) { Log "claude.exe not found; retrying in 5 min"; Start-Sleep -Seconds 300; continue }
    Log "starting: claude $($rcArgs -join ' ')"
    $started = Get-Date
    $p = Start-Process -FilePath $claude -ArgumentList $rcArgs -WorkingDirectory $Root -WindowStyle Hidden `
        -RedirectStandardOutput $out -RedirectStandardError "$out.err" -PassThru -Wait
    $mins = [int]((Get-Date) - $started).TotalMinutes
    $err = (Get-Content "$out.err" -Tail 3 -ErrorAction SilentlyContinue) -join ' | '
    Log "exited (code $($p.ExitCode)) after $mins min. $err"
    if ($mins -ge 10) { $backoff = 15 } else { $backoff = [Math]::Min($backoff * 2, 600) }
    Start-Sleep -Seconds $backoff
}
