@echo off
:: Auto-elevate to Administrator (required on CN WeGame to read elevated LeagueClientUx.exe LCU args)
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
cd /d "%~dp0"
if exist "E:\Anaconda\python.exe" (
    "E:\Anaconda\python.exe" desktop_app.py
) else (
    python desktop_app.py
)
if errorlevel 1 pause
