@echo off
rem ------------------------------------------------------------------
rem  Double-click this to open the Lead Pipeline launcher (main menu).
rem ------------------------------------------------------------------
cd /d "%~dp0"

if exist "venv\Scripts\pythonw.exe" (
    start "" "venv\Scripts\pythonw.exe" "launcher.py"
) else (
    start "" pythonw "launcher.py"
)
