@echo off
cd /d "%~dp0"
start "travel-shorts-server" /min python -m http.server 8765
timeout /t 2 /nobreak >nul
start "" http://localhost:8765/
