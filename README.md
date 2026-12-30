# MaqTools-RO Beta 1.1

A compact Ragnarok Global Zero assistant that detects boss announcements, tracks respawn timers, and monitors WoE castle-control announcements.

## Quick Start

```bash
cd boss-timer
run.bat
```

That's it. Click buttons and watch bosses.

### Sharing with a friend

This is the public repository. Clone it and start the app:

```bash
git clone https://github.com/maq-001/boss-timer.git
cd boss-timer
run.bat
```

Install Tesseract OCR separately as described in [SETUP.md](SETUP.md). Your local kill log, window preferences, and any Discord webhook URL are not included in the repository.

## What It Does

This utility automatically:

1. **Detects boss kills** - Finds wrapped gold announcements near the top of the selected game window and recognizes both boss name and map type
2. **Logs boss announcements** - Starts a 175-minute Normal or 115-minute PK/PVP countdown
3. **Shows a respawn queue** - Lists each recorded Normal or PK timer separately, with the next respawn first
4. **Monitors WoE castles** - Shows 10 fixed, scrollable castle cards grouped by realm, each with its current guild occupant
5. **Shows character-region OCR** - Displays the text read from the upper-left character area
6. **Tracks all bosses** - 13 Ragnarok bosses with both Normal and PK map types supported
7. **Optional Discord updates** - Posts accepted boss kills and confirmed castle-owner changes to a locally configured webhook
8. **Corrects records manually** - Adjust a boss kill time or castle owner without creating a Discord announcement

## Window capture

The app lists visible `Ragnarok : Zero Global` clients, including smaller sub-clients, and excludes the timer itself. The picker identifies each instance by display, physical size/position, PID, and HWND; select a row to see its full process path, display resolution, and DPI. Physical window capture is recalculated for the selected HWND, so clients can be on monitors with different sizes and scaling.

The timer window opens at a compact size appropriate for the current screen, can be resized, and wraps long status text. The respawn queue separates `READY / ALIVE` entries from `WAITING TO RESPAWN` entries. It is sized to show the current full queue (22 recorded entries at release) and its section headings without an internal scrollbar; on tight displays, row height shrinks to 10 pixels, with outer-page scrolling only when the screen cannot physically fit the content.

Capture first uses Windows Graphics Capture for the exact selected HWND, so an unobstructed game image can be read even when another window covers it. The capture frame pool follows client-size changes, including changes after moving a client between differently scaled displays. Windows may show a yellow capture border. This is a supported Windows API; it does not read game memory, inject code, or take focus.

If Windows Graphics Capture is unavailable or the game does not provide usable frames, the app falls back to DPI-aware screen capture. That fallback only runs while both regions are unobstructed; otherwise monitoring pauses and names the covering window rather than reading unrelated pixels. Minimized or hidden game windows are not captured.

Windows Graphics Capture bindings are installed automatically on Python 3.11+. Python 3.8–3.10 can still run the app with the guarded visible-screen fallback.

## UI Overview

```
1. Select the Ragnarok client to monitor.
2. Start monitoring. Character and boss announcement status appear above the timer table.
3. The queue groups ready bosses under `READY / ALIVE`, followed by upcoming timers under `WAITING TO RESPAWN` in chronological order.
4. Open **WoE Castles** to see all 10 open castles grouped by realm. Each compact card updates with its current guild occupant; scroll the tab on smaller windows. OCR is matched to the known castle names before updating, and unknown text cannot create duplicate cards. Ownership is saved locally.
```

## Usage - 2 Steps

### Step 1: Select Window
- Click **"1. Select Ragnarok Client"**.
- Choose the intended client by checking its process path, PID, HWND, and physical screen position.
- Confirm the selection.

### Step 2: Start Monitoring
- Click **"2. Start Monitoring"**.
- Status shows: `Monitoring: Running` (green)
- Character status shows the OCR text when the selected game region is readable
- Kill any boss in-game
- The detected announcement updates only its matching Normal or PK timer
- The queue groups ready bosses under `READY / ALIVE` and upcoming timers under `WAITING TO RESPAWN`; timers with no recorded kill are hidden
- Respawn time is local `HH:MM`; remaining time uses hours and minutes (for example, `3 hr 7 min`). The queue heading shows the current local UTC offset.

The queue orders respawns by timing priority; it does not provide map navigation. Legacy single-mode kill logs migrate to separate Normal and PK timers using the current durations. Already separated mode records retain their saved kill times and respawn fields on startup, and unrecognized records are preserved. A malformed JSON file triggers an error instead of being replaced.

Monitoring heartbeats and stop times are saved locally. If the app restarts after monitoring was interrupted, it reports the local time span during which announcements may have been missed. OCR diagnostic crops and metadata are also stored locally under the ignored `data/diagnostics/` folder and pruned to the latest 300 captures or seven days.

## Features

| Feature | Status |
|---------|--------|
| Auto-detect boss kills | ✅ |
| Character-region OCR readout | ✅ |
| Live respawn countdown | ✅ |
| 13 Ragnarok bosses | ✅ |
| Separate Normal and PK queue entries per boss | ✅ |
| WoE castle-control monitor tab | ✅ |
| Manual boss timer and castle owner corrections | ✅ |
| Monitoring-gap recovery notice after restart | ✅ |
| Persistent kill logs | ✅ |
| Normal 175-minute and PK 115-minute durations | ✅ |
| Reads selected-window frames only (no memory access or injection) | ✅ |

### Current RO:ZG WoE castles

The current open-castle list is canonicalized against the [RO:ZG WoE overview](https://roz.prontera.info/woe) and its [latest war report](https://roz.prontera.info/woe/wars/eu-skadi/2026-12-02):

- **Prontera · Valkyrie Realm:** Kriemhild, Swanhild, Fadhgridh, Skoegul, Gondul
- **Payon · Greenwood Lake:** Bright Arbor, Sacred Palace, Holy Shadow, Scarlet Palace, Bamboo Groove Hill

The source lists these 10 as open and 10 others as not yet open. OCR variants of listed names are normalized to the canonical spelling; announcements without a confident match to one of the 10 are ignored.

## System Check

Dependencies are installed by `python setup.py`; Tesseract OCR must also be installed separately (see below).

Run anytime:
```bash
python check_config.py
```

## Configuration

### Discord Updates

Open **Discord settings** and configure separate Boss and Castle webhook URLs. Each URL has its own **Test** button and automatic-post toggle; URLs are masked and saved locally in the git-ignored `data/settings.json`. The test buttons use the current field values, so each endpoint can be tested before saving or enabling automatic posts.

The **Send latest to Discord** button on each tab manually sends the current snapshot to that tab's webhook, even when automatic posting for that type is off. Manual sends require that webhook URL to be configured and valid. Sending a snapshot does not create a kill event, change a respawn timer, or alter the castle-owner baseline.

Automatic boss messages are limited to recognized kills; manual boss snapshots show the current recorded respawn queue. Discord timestamps localize absolute times for each reader; relative labels update as time passes but are not second-by-second countdowns. Automatic castle messages are limited to confirmed ownership changes. Manual castle snapshots show the latest owners observed by this app session; castles not yet observed are marked Unknown. The first owner observed for a castle after starting the app is only a baseline and is not announced; repeated scans of the same owner are ignored. Oversized snapshots are split into ordered messages at entry boundaries; an individual entry that cannot fit is reported as an error rather than truncated. Character-name OCR, screenshots, raw OCR text, castle-location OCR, and other settings are never sent.

Delivery runs in the background so a slow or failed request does not stop monitoring. The app accepts only HTTPS webhook URLs on `discord.com`, refuses redirects, and shows sanitized success/failure status without displaying the URL. HTTP errors may include the server's numeric JSON error code, but never its response message, webhook URL, or token. If the webhook URL is exposed, remove or rotate it through Discord and replace it in the app settings.

### Add Bosses
Edit `data/bosses.json`:
```json
[
  "Amon Ra",
  "Baphomet",
  "Your Boss Here"
]
```

### Respawn Durations
The defaults are defined in `boss_timer_final.py`:
```python
RESPAWN_TIMES = {
    "normal": 175,
    "pk": 115
}
```
Each announcement updates only that boss's matching map-type timer.

## Files

```
boss-timer/
├── boss_timer_final.py     ← MAIN APP (this one)
├── check_config.py         ← Verify setup
├── data/
│   └── bosses.json        ← Boss list (edit to add more)
└── README.md              ← This file
```

## Safety

- ✅ Screen capture only (like a screenshot)
- ✅ WoE monitoring reads the same captured announcement image
- ✅ No game memory access
- ✅ No code injection
- ✅ No debuggers

## Troubleshooting

### "Character not detected"
- Wait 2-3 seconds after starting monitoring
- Ensure character name visible in upper-left

### "Boss kill not detected"
- Ensure "Monitoring" shows "Running" (green)
- Kill another boss to test
- Yellow text must be visible at top

### "Screen fallback" or "Waiting: covered"
- Install the Windows Graphics Capture packages with `python setup.py`
- Keep the selected game window open and not minimized
- If Windows Graphics Capture cannot capture this client, keep both monitored regions unobstructed; the fallback intentionally pauses when another window covers them

### App won't launch
```bash
python check_config.py
```

### Tesseract error
Download from: https://github.com/UB-Mannheim/tesseract/wiki  
Install to: `C:\Program Files\Tesseract-OCR\`

## Respawn Times

Respawn durations:
- **Normal maps**: 175 minutes
- **PK/PVP maps**: 115 minutes

## Launch

```bash
python boss_timer_final.py
```


## Compact UI and resolution scaling

- **Always on top** checkbox pins the window; the choice is saved in `data/settings.json`.
- The UI scales from a 1920x1080 (logical pixels) reference using screen size and DPI; fonts, row height and default window size shrink/grow accordingly.
- The window defaults to about 10% of the screen area. The announcement OCR region is proportional to the game window; the character-name region stays in fixed client pixels (the game label does not scale), and OCR upscaling adapts to the captured crop size.
