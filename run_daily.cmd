@echo off
rem Launched every morning by the Windows scheduled task "MaxPlanner".
rem Checks every [[routes]] of notify_rules.toml and sends ONE report email.
rem Output is appended to logs\maxplanner.log.
cd /d "%~dp0"
rem Unbuffered output: if the run is killed, the log still shows how far it got.
set PYTHONUNBUFFERED=1
if not exist logs mkdir logs
echo. >> logs\maxplanner.log
"C:\miniconda\Scripts\uv.exe" run max_planner_scraper.py --notify-config notify_rules.toml >> logs\maxplanner.log 2>&1
exit /b %ERRORLEVEL%
