@echo off
rem Launched at 9:00 and 14:00 by the Windows scheduled task "MaxPlanner Historique"
rem (created by creer_tache.ps1). Records the windows of historique_rules.toml into
rem data\historique.sqlite and data\historique.xlsx.
rem Output is appended to logs\historique.log.
cd /d "%~dp0"
rem Unbuffered output: if the run is killed, the log still shows how far it got.
set PYTHONUNBUFFERED=1
if not exist logs mkdir logs

rem Find uv: on the PATH first, then in the folders its installers use.
set "UV="
for /f "delims=" %%i in ('where uv.exe 2^>nul') do if not defined UV set "UV=%%i"
for %%p in (
    "%USERPROFILE%\.local\bin\uv.exe"
    "%USERPROFILE%\.cargo\bin\uv.exe"
    "%LOCALAPPDATA%\Microsoft\WinGet\Links\uv.exe"
    "%USERPROFILE%\scoop\shims\uv.exe"
) do if not defined UV if exist %%p set "UV=%%~p"
if not defined UV (
    echo [%date% %time%] uv introuvable : installez-le ou ajoutez-le au PATH. >> logs\historique.log
    exit /b 9009
)

echo. >> logs\historique.log
"%UV%" run max_planner_scraper.py --historique historique_rules.toml --skip-recent >> logs\historique.log 2>&1
exit /b %ERRORLEVEL%
