@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 拓元票券監測器 - 安裝

echo ============================================
echo   拓元票券監測器 - 安裝
echo ============================================
echo.

set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"

"%PYTHON%" --version >nul 2>nul
if errorlevel 1 (
  echo [錯誤] 找不到 Python。
  echo 請先執行以下指令安裝 Python 3.12：
  echo.
  echo   winget install -e --id Python.Python.3.12
  echo.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo [1/3] 建立虛擬環境...
  "%PYTHON%" -m venv .venv
  if errorlevel 1 (
    echo [錯誤] 建立虛擬環境失敗。
    pause
    exit /b 1
  )
) else (
  echo [1/3] 虛擬環境已存在，略過。
)

echo [2/3] 安裝套件（第一次需要幾分鐘）...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [錯誤] 套件安裝失敗，請檢查網路。
  pause
  exit /b 1
)

if not exist ".env" (
  copy /y ".env.example" ".env" >nul
  echo [3/3] 已建立 .env（可選填 CODE / Telegram / Discord）
) else (
  echo [3/3] .env 已存在，略過。
)

echo.
echo 安裝完成！
echo.
echo 接下來請雙擊 run.bat 開始監測。
echo 第一次啟動時，請在開啟的瀏覽器輸入大港人 CODE。
echo.
pause