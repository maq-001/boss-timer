@echo off
REM Boss Respawn Timer - Launcher
REM Make sure Python is in PATH and all dependencies are installed
cd /d "%~dp0"

echo Checking Python installation...
python --version >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python not found in PATH
    echo Please install Python from https://www.python.org/
    pause
    exit /b 1
)

echo Checking dependencies...
python -c "import tkinter; import PIL; import cv2; import pytesseract; import numpy; import win32gui; import win32process" >nul 2>&1
if %errorlevel% neq 0 (
    echo Installing missing dependencies...
    python -m pip install Pillow opencv-python pytesseract numpy pywin32
    if errorlevel 1 (
        echo ERROR: Failed to install dependencies
        pause
        exit /b 1
    )
)

python -c "import winrt.windows.graphics; import winrt.windows.graphics.capture; import winrt.windows.graphics.capture.interop; import winrt.windows.graphics.directx; import winrt.windows.graphics.directx.direct3d11.interop; import winrt.windows.graphics.imaging" >nul 2>&1
if errorlevel 1 (
    python -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>&1
    if errorlevel 1 (
        echo WARNING: Windows Graphics Capture needs Python 3.11 or newer. Screen fallback will be used.
    ) else (
        echo Installing optional Windows Graphics Capture support...
        python -m pip install winrt-Windows.Graphics winrt-Windows.Graphics.Capture winrt-Windows.Graphics.Capture.Interop winrt-Windows.Graphics.DirectX winrt-Windows.Graphics.DirectX.Direct3D11 winrt-Windows.Graphics.DirectX.Direct3D11.Interop winrt-Windows.Graphics.Imaging
        if errorlevel 1 echo WARNING: Windows Graphics Capture installation failed. Screen fallback will be used.
    )
)

echo All dependencies OK. Starting app...
python boss_timer_final.py
pause
