"""
Setup script to install dependencies for Boss Respawn Timer
Run this once: python setup.py
"""

import subprocess
import sys
import os

def install_python_packages():
    """Install required Python packages"""
    packages = [
        'pytesseract',
        'pillow',
        'opencv-python',
        'numpy',
        'pywin32',
    ]
    capture_packages = [
        'winrt-Windows.Graphics',
        'winrt-Windows.Graphics.Capture',
        'winrt-Windows.Graphics.Capture.Interop',
        'winrt-Windows.Graphics.DirectX',
        'winrt-Windows.Graphics.DirectX.Direct3D11',
        'winrt-Windows.Graphics.DirectX.Direct3D11.Interop',
        'winrt-Windows.Graphics.Imaging',
    ]
    
    print("Installing Python packages...")
    for package in packages:
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", package])
            print(f"✓ {package} installed")
        except Exception as e:
            print(f"✗ Failed to install {package}: {e}")
            return False

    if sys.version_info < (3, 11):
        print("⚠ Windows Graphics Capture needs Python 3.11+; screen fallback remains available.")
        return True

    print("\nInstalling optional Windows Graphics Capture support...")
    for package in capture_packages:
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", package])
            print(f"✓ {package} installed")
        except Exception as e:
            print(f"⚠ Windows Graphics Capture unavailable ({e}); screen fallback remains available.")
            break
    
    return True

def setup_tesseract():
    """Provide instructions for Tesseract OCR setup"""
    print("\n" + "="*60)
    print("TESSERACT OCR SETUP")
    print("="*60)
    print("""
Tesseract is needed for text recognition from screenshots.

OPTION 1: Automatic Installation (Recommended)
1. Download installer: https://github.com/UB-Mannheim/tesseract/wiki
2. Download: tesseract-ocr-w64-setup-v5.3.0.exe (or latest version)
3. Run the installer with default settings
4. Installation will be at: C:\\Program Files\\Tesseract-OCR

OPTION 2: Manual Setup
1. Install from: https://github.com/UB-Mannheim/tesseract/wiki
2. Update the TESSERACT_PATH in boss_timer_final.py if installed elsewhere

After installation, the tool will automatically detect Tesseract.
""")
    
    # Try to find existing Tesseract installation
    common_paths = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ]
    
    for path in common_paths:
        if os.path.exists(path):
            print(f"✓ Found Tesseract at: {path}")
            return True
    
    print("\n⚠ Tesseract not found. Please install it manually using the link above.")
    return False

if __name__ == "__main__":
    print("\n" + "="*60)
    print("BOSS RESPAWN TIMER - SETUP")
    print("="*60 + "\n")
    
    print("Step 1: Installing Python packages...")
    if not install_python_packages():
        print("\n✗ Setup failed. Please check errors above.")
        sys.exit(1)
    
    print("\nStep 2: Setting up Tesseract OCR...")
    setup_tesseract()
    
    print("\n" + "="*60)
    print("SETUP COMPLETE!")
    print("="*60)
    print("""
Next steps:
1. Install Tesseract OCR from: https://github.com/UB-Mannheim/tesseract/wiki
2. Run run.bat (or python boss_timer_final.py)
3. Select the Ragnarok client using its process path, PID, HWND, and screen position
4. Start monitoring and keep the game visible in the selected regions

Questions? Check the README.md file.
""")
