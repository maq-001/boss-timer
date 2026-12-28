# MaqTools-RO - Setup Guide

## Prerequisites

1. **Python 3.8+** - Download from https://www.python.org/
   - During installation, check "Add Python to PATH"
   - Windows Graphics Capture bindings require Python 3.11+; Python 3.8–3.10 use the guarded screen-capture fallback

2. **Tesseract-OCR** - Download and install from https://github.com/UB-Mannheim/tesseract/wiki
   - Install to default location: `C:\Program Files\Tesseract-OCR\`

3. **Ragnarok Global Zero** - Windowed mode recommended

## Installation

### Quick Start (Windows)
```bash
cd boss-timer
run.bat
```

The batch file will:
- Check Python installation
- Install missing dependencies automatically
- Launch the app

To test from the private GitHub repository, first clone it after receiving an invitation:
```bash
git clone https://github.com/maq-001/boss-timer.git
cd boss-timer
run.bat
```

### Manual Setup
If `run.bat` doesn't work, install dependencies manually:

```bash
python -m pip install Pillow opencv-python pytesseract numpy pywin32 winrt-Windows.Graphics winrt-Windows.Graphics.Capture winrt-Windows.Graphics.Capture.Interop winrt-Windows.Graphics.DirectX winrt-Windows.Graphics.DirectX.Direct3D11 winrt-Windows.Graphics.DirectX.Direct3D11.Interop winrt-Windows.Graphics.Imaging
```

Then run:
```bash
python boss_timer_final.py
```

## Usage

1. **Start the app**
   - Run `run.bat` (Windows) or `python boss_timer_final.py`

2. **Select Game Window**
   - Click "1. Select Ragnarok Client"
   - Choose by display, physical size/position, PID, and HWND
   - Select a row to see the full process path before confirming
   - Confirm selection

3. **Start Monitoring**
   - Click "2. Start Monitoring"
   - App will now:
     - Scan for character name in upper-left corner
     - Monitor top-middle area for yellow boss announcements
     - Display character name when detected
     - Update only that boss's Normal timer (175 minutes) or PK timer (115 minutes)

The app uses Windows Graphics Capture for the selected game HWND when available, which can read an occluded window without taking focus. Its frame pool resizes when the client size changes, including after moving it between differently scaled displays. Windows may show a yellow capture border. If that API is unavailable or the game does not provide usable frames, the app uses screen capture only while both OCR regions are unobstructed; otherwise it waits and identifies the covering window. Keep the game open and not minimized.

The picker includes smaller client windows and reports their display, physical bounds, display resolution, and DPI when a row is selected. Its client list scrolls independently while the confirmation action stays in a fixed footer, and the dialog is sized and centered within the monitor's usable work area. The timer window adapts to the current screen, wraps long client/status labels, and keeps timer rows readable with scrolling on shorter screens.

4. **View Timers**
   - Each recorded Normal or PK timer appears on its own queue row
   - Normal timers are 175 minutes; PK/PVP timers are 115 minutes
   - Ready timers appear first; upcoming timers are ordered earliest-first and labeled NEXT, AFTER, then by rank
   - Respawn time is shown as local HH:MM and remaining time as H:MM; modes with no recorded kill are hidden

The queue shows timing priority, not map navigation.

Legacy entries in `data/kill_log.json` are migrated on startup using the current durations. Already separated Normal/PK entries retain their saved kill and respawn fields so changing defaults does not rewrite existing timers. If the JSON cannot be read, startup reports the error and leaves the original file untouched.

## Features

✅ **Gold Banner Detection** - Searches a wide upper-window region for wrapped gold announcements and recognizes boss names across line breaks
✅ **Character-region OCR** - Displays the text read from the upper-left character area
✅ **Separate Mode Timers** - Keeps Normal and PK countdowns independently for each boss
✅ **Multiple Boss Types** - Handles Normal and PK map types with different respawn times
✅ **Persistent Logs** - Saves kill times to `data/kill_log.json`
✅ **Live Timer Updates** - Real-time countdown to respawn
✅ **Exact-window capture** - Uses Windows Graphics Capture for the selected HWND; guarded screen-capture fallback never OCRs covered regions
✅ **Clean UI** - Organized tables with status indicators

## Respawn Times

- **Normal Maps**: 175 minutes
- **PK/PVP Maps**: 115 minutes

## Supported Bosses

- Amon Ra
- Baphomet
- Doppelganger
- Dracula
- Golden Thief Bug
- Hatii
- Maya
- Moonlight Flower
- Orc Hero
- Orc Lord
- Osiris
- Phreeoni
- Stormy Knight

(Edit `data/bosses.json` to add more)

## Troubleshooting

### "Character Name: Not detected"
- Ensure window is selected and game is active
- Check that character name is visible in upper-left corner
- May take a few scans to detect

### "No boss detected"
- Ensure "Monitoring" shows "Running" in green
- Kill a boss in-game to trigger detection
- Gold announcement text must appear in the upper part of the selected game window
- PVP announcements use the PK respawn duration
- Check that app window doesn't cover the game

### "Screen fallback" or "Waiting: covered"
- Run `python setup.py` to install the Windows Graphics Capture dependencies
- Keep the selected game window open and not minimized
- If this client cannot be captured through Windows Graphics Capture, keep both monitored regions unobstructed; the fallback intentionally pauses when another window covers them

### "Tesseract not found"
- Verify Tesseract installed at: `C:\Program Files\Tesseract-OCR\`
- Reinstall if needed: https://github.com/UB-Mannheim/tesseract/wiki

### App crashes
- Ensure Python 3.8+ is installed
- Verify all dependencies: `pip list`
- Check that Ragnarok is in windowed mode
- Restart both app and game

## Files

- `boss_timer_final.py` - Main application (production version)
- `data/bosses.json` - Boss name list
- `data/kill_log.json` - Kill history (auto-created)
- `run.bat` - Launcher script (Windows)
- `SETUP.md` - This file

## Support

This app:
- Does NOT modify game files
- Does NOT inject code into game
- Reads on-screen pixels only; it does not read game memory
- Requires Tesseract for character name OCR only
- Monitors game window on-screen (no memory reading)
