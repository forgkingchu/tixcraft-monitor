@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 拓元票券監測器

if not exist ".venv\Scripts\python.exe" (
  echo 尚未安裝，請先雙擊 setup.bat。
  pause
  exit /b 1
)

".venv\Scripts\python.exe" monitor.py watch
echo.
echo 監測已結束。
pause