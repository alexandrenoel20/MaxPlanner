# Creates (or updates) the Windows scheduled task "MaxPlanner Historique".
# Run it once, from this folder, in a normal (non-admin) PowerShell:
#
#   powershell -ExecutionPolicy Bypass -File .\creer_tache.ps1
#
# The task runs run_historique.cmd every day at 9:00 and 14:00:
# - only while you are logged in (Chrome needs a real window, placed off-screen);
# - as soon as possible after a missed time (PC off or asleep), on battery too;
# - one run at a time; the script itself skips a run if the last successful
#   one is less than an hour old;
# - in a hidden console, so it cannot be closed by accident.

$ErrorActionPreference = "Stop"

$TaskName = "MaxPlanner Historique"
$Script   = Join-Path $PSScriptRoot "run_historique.cmd"
if (-not (Test-Path $Script)) { throw "Introuvable : $Script" }

# conhost --headless runs the console without any window.
$Action = New-ScheduledTaskAction -Execute "conhost.exe" `
    -Argument "--headless cmd.exe /c `"`"$Script`"`"" `
    -WorkingDirectory $PSScriptRoot

$Triggers = @(
    New-ScheduledTaskTrigger -Daily -At "09:00"
    New-ScheduledTaskTrigger -Daily -At "14:00"
)

$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

# Interactive = "run only when the user is logged on".
$Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Triggers `
    -Settings $Settings -Principal $Principal -Force `
    -Description "Relevé des places MAX JEUNE (historique_rules.toml) vers data\historique.xlsx" |
    Out-Null

$Info = Get-ScheduledTaskInfo -TaskName $TaskName
Write-Host "Tâche « $TaskName » créée. Prochain relevé : $($Info.NextRunTime)"
Write-Host "Lancer maintenant : Start-ScheduledTask -TaskName '$TaskName'"
