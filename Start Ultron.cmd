@echo off
rem Starts everything Ultron needs from a cold start: the OpenCode service
rem (when available), the Ultron API server and the HUD, then opens the HUD.
rem Progress and errors are written to %USERPROFILE%\.openjarvis\start.log.
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" -m ultron.launcher --open
