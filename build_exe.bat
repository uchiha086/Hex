@echo off
chcp 65001 >nul
cd /d "%~dp0"

if exist "E:\Anaconda\python.exe" (
    set "PY=E:\Anaconda\python.exe"
) else (
    set "PY=python"
)

echo [1/4] Checking PyInstaller...
"%PY%" -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo Installing PyInstaller...
    "%PY%" -m pip install pyinstaller
    if errorlevel 1 (
        echo Failed to install PyInstaller.
        pause
        exit /b 1
    )
)

echo [2/4] Preparing bundled_data from %%LOCALAPPDATA%%\HexBox\data...
if exist "bundled_data" rmdir /s /q "bundled_data"
mkdir "bundled_data"
if exist "%LOCALAPPDATA%\HexBox\data\augments.json" (
    xcopy /Y /Q "%LOCALAPPDATA%\HexBox\data\*.json" "bundled_data\" >nul
    echo Bundled JSON datasets copied successfully.
) else (
    echo WARNING: %%LOCALAPPDATA%%\HexBox\data not found; exe will rely on online/local data.
)

echo [3/4] Generating hexbox.ico...
"%PY%" -c "from PIL import Image, ImageDraw; img = Image.new('RGBA', (256, 256), (243, 238, 228, 255)); d = ImageDraw.Draw(img); d.polygon([(128,18),(224,73),(224,183),(128,238),(32,183),(32,73)], outline=(28,25,23,255), fill=(250,247,241,255), width=12); d.polygon([(128,62),(184,94),(184,162),(128,194),(72,162),(72,94)], outline=(15,118,110,255), fill=(15,118,110,40), width=10); img.save('hexbox.ico', sizes=[(256,256),(128,128),(64,64),(48,48),(32,32),(16,16)])"

echo [4/4] Building standalone dist\HexBox.exe...
"%PY%" -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --noconsole ^
    --uac-admin ^
    --name HexBox ^
    --icon hexbox.ico ^
    --add-data "web;web" ^
    --add-data "bundled_data;bundled_data" ^
    --hidden-import uvicorn.logging ^
    --hidden-import uvicorn.loops ^
    --hidden-import uvicorn.loops.auto ^
    --hidden-import uvicorn.protocols ^
    --hidden-import uvicorn.protocols.http ^
    --hidden-import uvicorn.protocols.http.auto ^
    --hidden-import uvicorn.protocols.websockets ^
    --hidden-import uvicorn.protocols.websockets.auto ^
    --hidden-import uvicorn.lifespan ^
    --hidden-import uvicorn.lifespan.on ^
    --hidden-import winrt.windows.media.ocr ^
    --hidden-import winrt.windows.globalization ^
    --hidden-import winrt.windows.graphics.imaging ^
    --hidden-import winrt.windows.storage.streams ^
    --hidden-import webview.platforms.winforms ^
    --hidden-import webview.platforms.edgechromium ^
    --collect-data webview ^
    --exclude-module PyQt5 ^
    --exclude-module PyQt6 ^
    --exclude-module PySide2 ^
    --exclude-module PySide6 ^
    --exclude-module qtpy ^
    --exclude-module matplotlib ^
    --exclude-module scipy ^
    --exclude-module pandas ^
    --exclude-module torch ^
    --exclude-module tensorflow ^
    --exclude-module IPython ^
    --exclude-module notebook ^
    --exclude-module jupyter ^
    --exclude-module lxml ^
    --exclude-module sklearn ^
    --exclude-module cv2 ^
    --exclude-module pytest ^
    --exclude-module _pytest ^
    --exclude-module onnxruntime ^
    --exclude-module rapidocr_onnxruntime ^
    --exclude-module shapely ^
    --exclude-module pyclipper ^
    --exclude-module twisted ^
    --exclude-module tornado ^
    desktop_app.py

if errorlevel 1 (
    echo Build FAILED.
    exit /b 1
)

echo.
echo Build SUCCEEDED: dist\HexBox.exe
exit /b 0
