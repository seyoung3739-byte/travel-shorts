@echo off
chcp 65001 >nul
title 캡처 자동 보정 (이 창을 닫으면 꺼져요)
cd /d "%~dp0"
call tools\setup.bat || (pause & exit /b 1)
"%LOCALAPPDATA%\travel-shorts\venv\Scripts\python.exe" tools\capture_fix.py
pause
