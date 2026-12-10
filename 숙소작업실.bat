@echo off
chcp 65001 >nul
title 숙소 작업실 (이 창을 닫으면 꺼져요)
cd /d "%~dp0"
call tools\setup.bat || (pause & exit /b 1)
"%LOCALAPPDATA%\travel-shorts\venv\Scripts\python.exe" tools\studio.py
pause
