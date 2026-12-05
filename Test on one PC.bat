@echo off
rem One window with Artist + Engineer hubs, then two FL Studio copies with FLLink loaded.
cd /d "%~dp0"
start "" "FLLink Hub.exe" --test
timeout /t 3 /nobreak >nul
start "" "FLLink.exe"
timeout /t 10 /nobreak >nul
start "" "FLLink.exe"
