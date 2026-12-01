@echo off
cd /d "%~dp0"
if exist "E:\Anaconda\python.exe" (
    "E:\Anaconda\python.exe" desktop_app.py
) else (
    python desktop_app.py
)
if errorlevel 1 pause
