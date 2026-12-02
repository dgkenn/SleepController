# SleepController -- register the always-on Claude Code Remote Control server (one time).
#
# Run ONCE from an Administrator PowerShell (registering a boot-time task needs admin):
#   powershell -ExecutionPolicy Bypass -File $HOME\SleepController\scripts\register-remote-control.ps1
#
# Before this, run `claude` once in the repo folder and accept the "trust this folder" prompt --
# the server refuses to start in an untrusted workspace.
#
# The task runs scripts\windows-remote-control.ps1 at boot and at logon, whether or not anyone is
# signed in (S4U, no stored password), and NOT elevated: remote sessions get this user's normal
# rights. Anything that needs admin still has to be run by a person.

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$supervisor = Join-Path $Root "scripts\windows-remote-control.ps1"

$action = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $Root `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$supervisor`""
# Same recovery shape as the SleepController task (see windows-always-on.ps1): boot + logon +
# a 5-minute repetition, with IgnoreNew so a tick while it is running is a no-op.
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
$triggers = @( (New-ScheduledTaskTrigger -AtStartup), (New-ScheduledTaskTrigger -AtLogOn), $repeat )
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName "SleepController-RemoteControl" -Action $action -Trigger $triggers `
    -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName "SleepController-RemoteControl"
Write-Host "Registered and started 'SleepController-RemoteControl'." -ForegroundColor Green
Write-Host "  Log:     $Root\.run\remote-control.log"
Write-Host "  Connect: claude.ai/code or the Claude app -> session 'sleepctl-box'"
Write-Host "  Remove:  Unregister-ScheduledTask SleepController-RemoteControl -Confirm:`$false"
