@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where powershell >nul 2>nul
if errorlevel 1 goto nops

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap.ps1" %*
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%

:nops
echo.
echo Не найден Windows PowerShell, он нужен для подготовки компьютера.
echo Что сделать: установите Python 3.10 или новее вручную (https://www.python.org/downloads/,
echo отметьте галочку "Add python.exe to PATH") и запустите в этой папке:
echo   python -m venv .venv
echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
echo   .venv\Scripts\python.exe wizard.py
echo.
pause
exit /b 1
