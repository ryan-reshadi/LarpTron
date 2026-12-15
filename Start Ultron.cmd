@echo off
rem Starts everything Ultron needs from a cold start: Magnitude with the local
rem model loaded, the OpenCode service (when available), the Ultron API server
rem and the HUD, then opens the HUD.
rem Progress and errors are written to %USERPROFILE%\.openjarvis\start.log.
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" -m ultron.launcher --open
