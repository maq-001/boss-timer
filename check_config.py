"""
Boss Respawn Timer - Configuration Check
Run this to verify everything is set up correctly before using the app
"""

import os
import sys
import json

def check_python():
    """Check Python version"""
    print("=" * 60)
    print("PYTHON CHECK")
    print("=" * 60)
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    print(f"[OK] Python {version}")
    if sys.version_info < (3, 8):
        print("[FAIL] Python 3.8+ required")
        return False
    return True

def check_dependencies():
    """Check required Python packages"""
    print("\n" + "=" * 60)
    print("DEPENDENCIES CHECK")
    print("=" * 60)
    
    required = {
        "PIL": "Pillow (image processing)",
        "cv2": "OpenCV (computer vision)",
        "pytesseract": "Tesseract-OCR wrapper",
        "numpy": "NumPy (array operations)",
        "win32gui": "PyWin32 window API",
        "win32process": "PyWin32 process API"
    }
    
    all_ok = True
    for module, name in required.items():
        try:
            __import__(module)
            print(f"[OK] {name}")
        except ImportError:
            print(f"[FAIL] MISSING: {name}")
            all_ok = False

    try:
        from winrt.windows.graphics.capture import GraphicsCaptureSession

        if GraphicsCaptureSession.is_supported():
            print("[OK] Windows Graphics Capture (selected-window capture)")
        else:
            print("[WARN] Windows Graphics Capture is unsupported; keep the game unobstructed")
    except (ImportError, OSError, RuntimeError) as error:
        print(f"[WARN] Windows Graphics Capture unavailable ({error}); keep the game unobstructed")
    
    return all_ok

def check_tesseract():
    """Check Tesseract installation"""
    print("\n" + "=" * 60)
    print("TESSERACT-OCR CHECK")
    print("=" * 60)
    
    path = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    if os.path.exists(path):
        print(f"[OK] Tesseract found at: {path}")
        return True
    else:
        print(f"[FAIL] Tesseract NOT found at: {path}")
        return False

def check_data_files():
    """Check data files"""
    print("\n" + "=" * 60)
    print("DATA FILES CHECK")
    print("=" * 60)
    
    data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    bosses_file = os.path.join(data_dir, "bosses.json")
    
    if not os.path.exists(data_dir):
        os.makedirs(data_dir)
        print(f"[OK] Created {data_dir} directory")
    
    if os.path.exists(bosses_file):
        with open(bosses_file, 'r') as f:
            bosses = json.load(f)
        print(f"[OK] bosses.json found with {len(bosses)} bosses")
        return True
    else:
        print(f"[FAIL] bosses.json not found")
        return False

def main():
    print("\n")
    print("=" * 60)
    print("Boss Respawn Timer - Configuration Check")
    print("=" * 60)
    
    checks = [
        ("Python Version", check_python),
        ("Dependencies", check_dependencies),
        ("Tesseract-OCR", check_tesseract),
        ("Data Files", check_data_files)
    ]
    
    results = []
    for name, check_func in checks:
        try:
            result = check_func()
            results.append((name, result))
        except Exception as e:
            print(f"✗ Error checking {name}: {e}")
            results.append((name, False))
    
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    
    all_ok = True
    for name, result in results:
        status = "[OK]" if result else "[FAIL]"
        print(f"{status}: {name}")
        if not result:
            all_ok = False
    
    print("\n" + "=" * 60)
    if all_ok:
        print("[OK] ALL CHECKS PASSED - Ready to run boss_timer_final.py")
        print("\nStart the app with:")
        print("  python boss_timer_final.py")
        print("=" * 60)
        return 0
    else:
        print("[FAIL] CONFIGURATION INCOMPLETE")
        print("\nFix issues above and run this check again")
        print("See SETUP.md for detailed instructions")
        print("=" * 60)
        return 1

if __name__ == "__main__":
    sys.exit(main())
