# Stops and removes the Windows scheduled task "MaxPlanner Historique"
# (created by creer_tache.ps1). Run it from this folder, in a normal PowerShell:
#
#   powershell -ExecutionPolicy Bypass -File .\arreter_tache.ps1
#
# The history (data\) and the logs are kept. To start again, run creer_tache.ps1.

$ErrorActionPreference = "Stop"

$TaskName = "MaxPlanner Historique"

$Task = Get-ScheduledTask | Where-Object { $_.TaskName -eq $TaskName }
if (-not $Task) {
    Write-Host "La tâche « $TaskName » n'existe pas : rien à faire."
    exit 0
}

# Removing a task does not end a run in progress, so stop it first.
if ($Task.State -eq "Running") {
    Write-Host "Un relevé est en cours : arrêt."
    Stop-ScheduledTask -TaskName $TaskName
}
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false

Write-Host "Tâche « $TaskName » supprimée. L'historique (data\) est conservé."
Write-Host "Pour la recréer : powershell -ExecutionPolicy Bypass -File .\creer_tache.ps1"
