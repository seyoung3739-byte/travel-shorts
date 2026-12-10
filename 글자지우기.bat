@echo off
chcp 65001 >nul
title 글자 지우기
cd /d "%~dp0"
call tools\setup.bat || (pause & exit /b 1)
"%LOCALAPPDATA%\travel-shorts\venv\Scripts\python.exe" tools\remove_text.py %*
echo.
if exist "글자제거결과\비교보기.html" start "" "글자제거결과\비교보기.html"
pause
