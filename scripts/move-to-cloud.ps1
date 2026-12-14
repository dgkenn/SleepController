# SleepController -- send this PC's history and settings to the cloud server.
#
#   powershell -ExecutionPolicy Bypass -File $HOME\SleepController\scripts\move-to-cloud.ps1 -Url https://<server> -Token <token>
#
# 'sudo sleepctl import' on the server prints this exact line, with a one-time token.
# What goes: a consistent copy of the database, deploy\.env, the learned model files in .run,
# the raw Eight Sleep archive (pod_live; -SkipPodLive leaves it), and the push key if there is
# one -- packed into one archive and sent straight to the server over HTTPS. Nothing goes
# through GitHub or a chat. The archive is deleted afterwards (it holds your passwords).
#
# -HandOver (the switch, in the daytime): FIRST makes this PC read-only (.run\readonly: its
# daemon stops writing to the bed within seconds), THEN copies the freshest data. On the server
# run 'sudo sleepctl go-live' after it. To give the bed back to this PC: delete .run\readonly.
param(
    [Parameter(Mandatory = $true)][string]$Url,
    [Parameter(Mandatory = $true)][string]$Token,
    [switch]$HandOver,
    [switch]$SkipPodLive
)
$ErrorActionPreference = "Stop"
$Root = Join-Path $HOME "SleepController"
$run = Join-Path $Root ".run"
$envPath = Join-Path $Root "deploy\.env"
$py = Join-Path $Root ".venv\Scripts\python.exe"
$Url = $Url.TrimEnd("/")

function Say([string]$m) { Write-Host ("{0}  {1}" -f (Get-Date -Format "HH:mm:ss"), $m) }

if (-not (Test-Path $envPath)) { throw "deploy\.env not found at $envPath" }
if (-not (Test-Path $py)) { throw "the SleepController Python ($py) is missing" }
if (-not (Get-Command curl.exe -ErrorAction SilentlyContinue)) { throw "curl.exe is missing (Windows 10 1803 or later has it)" }
if (-not (Get-Command tar.exe -ErrorAction SilentlyContinue)) { throw "tar.exe is missing (Windows 10 1803 or later has it)" }

$vars = @{}
Get-Content $envPath | ForEach-Object {
    if ($_ -match '^\s*([^#=]+)=(.*)$') { $vars[$matches[1].Trim()] = $matches[2].Trim() }
}
$db = $vars["SLEEPCTL_DB"]
if (-not $db) { $db = Join-Path $Root "sleepctl.db" }
if (-not (Test-Path $db)) { throw "database not found: $db" }

# Is the server there, and is it listening for this import?
try {
    $probe = & curl.exe -sS --max-time 20 "$Url/import" 2>&1
    if ($LASTEXITCODE -ne 0 -or "$probe" -notmatch '"ready"') { throw "$probe" }
} catch {
    throw "the server is not waiting for an import at $Url/import -- run 'sudo sleepctl import' there first ($_)"
}

if ($HandOver) {
    Set-Content -Path (Join-Path $run "readonly") -Value ("handed to the cloud server {0}" -f (Get-Date -Format s)) -Encoding ASCII
    Say "this PC is now READ-ONLY: its daemon stops writing to the bed within a few seconds"
    Start-Sleep -Seconds 8
}

$stage = Join-Path $env:TEMP ("sleepctl-move-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
$archive = "$stage.tgz"
New-Item -ItemType Directory -Force -Path $stage | Out-Null
try {
    Say "copying the database (a consistent snapshot; the bed keeps running)..."
    & $py -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1], timeout=60); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" $db (Join-Path $stage "sleepctl.db")
    if ($LASTEXITCODE -ne 0) { throw "database copy failed" }
    Copy-Item $envPath (Join-Path $stage "deploy.env")
    foreach ($sub in @("staging_weights", "models")) {
        $src = Join-Path $run $sub
        if (Test-Path $src) {
            New-Item -ItemType Directory -Force -Path (Join-Path $stage "run") | Out-Null
            Copy-Item $src (Join-Path $stage "run\$sub") -Recurse
        }
    }
    $podLive = Join-Path (Split-Path -Parent $db) "pod_live"
    if ((-not $SkipPodLive) -and (Test-Path $podLive)) {
        Copy-Item $podLive (Join-Path $stage "pod_live") -Recurse
    }
    $apns = $vars["APNS_KEY_PATH"]
    if ($apns -and (Test-Path $apns)) {
        New-Item -ItemType Directory -Force -Path (Join-Path $stage "apns") | Out-Null
        Copy-Item $apns (Join-Path $stage "apns\AuthKey.p8")
    }

    Say "packing..."
    & tar.exe -czf $archive -C $stage .
    if ($LASTEXITCODE -ne 0) { throw "packing failed" }
    $mb = [math]::Round((Get-Item $archive).Length / 1MB, 1)
    $sha = (Get-FileHash $archive -Algorithm SHA256).Hash.ToLower()

    Say "sending $mb MB to the server (straight over HTTPS)..."
    $reply = & curl.exe -sS --max-time 7200 -X POST --data-binary "@$archive" `
        -H "Authorization: Bearer $Token" -H "X-Content-SHA256: $sha" -H "Content-Type: application/gzip" `
        "$Url/import"
    if ($LASTEXITCODE -ne 0) { throw "upload failed: $reply" }
    Say "server says: $reply"
    if ("$reply" -notmatch '"ok": ?true') { throw "the server did not accept the import" }

    Write-Host ""
    if ($HandOver) {
        Write-Host "Done. This PC is read-only. Now on the server:  sudo sleepctl go-live"
        Write-Host "(To give the bed back to this PC instead: delete $run\readonly)"
    } else {
        Write-Host "Done. The server has a copy and stays read-only; this PC still drives the bed."
    }
} catch {
    Write-Host ""
    Write-Host "FAILED: $_" -ForegroundColor Red
    if ($HandOver) {
        Write-Host "This PC is still read-only. To let it drive the bed again: Remove-Item $run\readonly"
    }
    exit 1
} finally {
    # the archive holds deploy\.env (passwords): never leave it behind
    Remove-Item -Recurse -Force $stage -ErrorAction SilentlyContinue
    Remove-Item -Force $archive -ErrorAction SilentlyContinue
}
