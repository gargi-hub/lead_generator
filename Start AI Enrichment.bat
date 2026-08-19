@echo off
rem ------------------------------------------------------------------
rem  Double-click this to open the AI Enrichment tool directly
rem  (skips the main menu). CSV or Google Sheet.
rem ------------------------------------------------------------------
cd /d "%~dp0"

if exist "venv\Scripts\pythonw.exe" (
    start "" "venv\Scripts\pythonw.exe" "ai_enrich_gui.py"
) else (
    start "" pythonw "ai_enrich_gui.py"
)
