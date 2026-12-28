"""Boss Respawn Timer for Ragnarok Global Zero."""

from window_capture import (
    WindowsGraphicsCapture,
    capture_window_region,
    capture_frame_region,
    enable_process_dpi_awareness,
    find_occluding_window,
    format_window_details,
    get_window_geometry,
    get_root_window_handle,
    get_window_work_area,
    is_valid_game_window,
    list_ragnarok_windows,
    position_window,
    region_to_physical_bbox,
)

# Set process awareness before Tk or other windowing libraries initialize.
enable_process_dpi_awareness()

import tkinter as tk
from tkinter import ttk, messagebox
import json
import math
import os
import tempfile
from difflib import SequenceMatcher
from datetime import datetime, timedelta
import re
import threading
import pytesseract
import cv2
import numpy as np
import time
from discord_webhook import (
    DiscordWebhookWorker,
    WebhookError,
    build_boss_payloads,
    build_boss_snapshot_payloads,
    build_castle_change_payloads,
    build_castle_snapshot_payloads,
    build_test_payload,
    validate_webhook_url,
)

# Configuration
APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(APP_DIR, "data")
BOSS_LIST_FILE = os.path.join(DATA_DIR, "bosses.json")
KILL_LOG_FILE = os.path.join(DATA_DIR, "kill_log.json")

SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
DISCORD_CHANNEL_SETTINGS = {
    "boss": (
        "boss_discord_enabled",
        "boss_discord_webhook_url",
        "Boss",
    ),
    "castle": (
        "castle_discord_enabled",
        "castle_discord_webhook_url",
        "Castle",
    ),
}


def migrate_discord_settings(settings):
    migrated = dict(settings)
    if not any(
        key in migrated for key in ("discord_enabled", "discord_webhook_url")
    ):
        return migrated

    legacy_enabled = bool(migrated.get("discord_enabled"))
    legacy_url = migrated.get("discord_webhook_url", "")
    if not isinstance(legacy_url, str):
        legacy_url = ""
    channel_keys = tuple(
        key
        for enabled_key, url_key, _ in DISCORD_CHANNEL_SETTINGS.values()
        for key in (enabled_key, url_key)
    )
    has_channel_keys = any(key in migrated for key in channel_keys)
    has_channel_values = any(
        migrated.get(enabled_key) or migrated.get(url_key)
        for enabled_key, url_key, _ in DISCORD_CHANNEL_SETTINGS.values()
    )
    migrate_defaults = not has_channel_keys or (
        all(key in migrated for key in channel_keys) and not has_channel_values
    )
    for enabled_key, url_key, _ in DISCORD_CHANNEL_SETTINGS.values():
        if migrate_defaults:
            migrated[enabled_key] = legacy_enabled
            migrated[url_key] = legacy_url
        else:
            migrated.setdefault(enabled_key, legacy_enabled)
            migrated.setdefault(url_key, legacy_url)
    return migrated


def load_settings(path=None):
    try:
        with open(path or SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return migrate_discord_settings(data) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(settings, path=None):
    path = path or SETTINGS_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)

# Tesseract path
TESSERACT_PATH = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
if os.path.exists(TESSERACT_PATH):
    pytesseract.pytesseract.tesseract_cmd = TESSERACT_PATH

# Boss respawn times
RESPAWN_TIMES = {
    "normal": 175,
    "pk": 115,
}
MAP_TYPES = tuple(RESPAWN_TIMES)
UNPARSED_LEGACY_RECORD = "_legacy_unparsed"
WOE_CASTLE_GROUPS = (
    (
        "PRONTERA / VALKYRIE",
        ("Kriemhild", "Swanhild", "Fadhgridh", "Skoegul", "Gondul"),
    ),
    (
        "PAYON / GREENWOOD",
        (
            "Bright Arbor",
            "Sacred Palace",
            "Holy Shadow",
            "Scarlet Palace",
            "Bamboo Groove Hill",
        ),
    ),
)
WOE_CASTLE_NAMES = tuple(
    castle
    for _realm, castles in WOE_CASTLE_GROUPS
    for castle in castles
)


def normalize_woe_castle_name(name):
    normalized_name = "".join(
        character.casefold() for character in name if character.isalnum()
    )
    if not normalized_name:
        return None

    scores = []
    for candidate in WOE_CASTLE_NAMES:
        normalized_candidate = "".join(
            character.casefold()
            for character in candidate
            if character.isalnum()
        )
        scores.append(
            (
                SequenceMatcher(None, normalized_name, normalized_candidate).ratio(),
                candidate,
            )
        )
    scores.sort(reverse=True)
    best_score, best_name = scores[0]
    next_score = scores[1][0]
    if best_score >= 0.6 and best_score - next_score >= 0.05:
        return best_name
    return None


def _find_woe_castle_in_announcement(text):
    normalized_text = "".join(
        character.casefold() for character in text if character.isalnum()
    )[:80]
    if not normalized_text:
        return None

    for start in range(min(9, len(normalized_text))):
        matches = []
        for castle in WOE_CASTLE_NAMES:
            normalized_castle = "".join(
                character.casefold()
                for character in castle
                if character.isalnum()
            )
            best_score = 0
            for length in range(
                max(1, len(normalized_castle) - 3),
                len(normalized_castle) + 4,
            ):
                candidate = normalized_text[start:start + length]
                best_score = max(
                    best_score,
                    SequenceMatcher(
                        None,
                        candidate,
                        normalized_castle,
                    ).ratio(),
                )
            matches.append((best_score, castle))

        matches.sort(reverse=True)
        best_score, best_castle = matches[0]
        next_score = matches[1][0]
        if best_score >= 0.6 and best_score - next_score >= 0.05:
            return best_castle
    return None


def make_kill_record(kill_time, map_type):
    if map_type not in RESPAWN_TIMES:
        raise ValueError(f"Unsupported map type: {map_type}")
    respawn_minutes = RESPAWN_TIMES[map_type]
    return {
        "last_kill": kill_time.isoformat(),
        "respawn_time": (kill_time + timedelta(minutes=respawn_minutes)).isoformat(),
        "map_type": map_type,
        "respawn_minutes": respawn_minutes,
    }


def parse_kill_record(kill_data, map_type=None):
    if not isinstance(kill_data, dict):
        return None
    try:
        kill_time = datetime.fromisoformat(kill_data["last_kill"])
        respawn_time = datetime.fromisoformat(kill_data["respawn_time"])
    except (KeyError, TypeError, ValueError):
        return None

    map_type = map_type or kill_data.get("map_type")
    if not isinstance(map_type, str):
        return None
    if map_type not in RESPAWN_TIMES:
        return None
    respawn_minutes = kill_data.get("respawn_minutes")
    if (
        not isinstance(respawn_minutes, int)
        or isinstance(respawn_minutes, bool)
        or respawn_minutes <= 0
    ):
        respawn_minutes = RESPAWN_TIMES[map_type]
    return kill_time, respawn_time, respawn_minutes


def timer_display_values(kill_data, map_type, now=None):
    parsed_record = parse_kill_record(kill_data, map_type)
    if parsed_record is None:
        return "Never", "Never"

    _, respawn_time, _ = parsed_record
    now = _now_for_timestamp(respawn_time, now)
    time_left = respawn_time - now
    remaining_seconds = time_left.total_seconds()
    if remaining_seconds <= 0:
        time_left_text = "0:00"
    else:
        remaining_minutes = math.ceil(remaining_seconds / 60)
        hours, minutes = divmod(remaining_minutes, 60)
        time_left_text = f"{hours}:{minutes:02d}"
    if respawn_time.tzinfo is not None:
        respawn_time = respawn_time.astimezone()
    return respawn_time.strftime("%H:%M"), time_left_text


def _now_for_timestamp(timestamp, now=None):
    if now is None:
        return datetime.now(timestamp.tzinfo) if timestamp.tzinfo else datetime.now()
    if timestamp.tzinfo is None and now.tzinfo is not None:
        return now.astimezone().replace(tzinfo=None)
    if timestamp.tzinfo is not None and now.tzinfo is None:
        return now.astimezone(timestamp.tzinfo)
    return now


def build_respawn_queue(kill_log, bosses, now=None):
    """Build a stable ready-first queue from recorded boss/mode timers."""
    if now is None:
        now = datetime.now()
    entries = []
    for boss_name in bosses:
        boss_timers = kill_log.get(boss_name, {})
        if not isinstance(boss_timers, dict):
            continue
        for map_type in MAP_TYPES:
            record = boss_timers.get(map_type)
            parsed_record = parse_kill_record(record, map_type)
            if parsed_record is None:
                continue

            _, respawn_time, _ = parsed_record
            remaining_seconds = (
                respawn_time - _now_for_timestamp(respawn_time, now)
            ).total_seconds()
            respawn_text, remaining_text = timer_display_values(
                record,
                map_type,
                now,
            )
            entries.append({
                "boss": boss_name,
                "map_type": map_type,
                "mode": "PK" if map_type == "pk" else "Normal",
                "respawn": respawn_text,
                "respawn_timestamp": int(respawn_time.timestamp()),
                "remaining": remaining_text,
                "ready": remaining_seconds <= 0,
                "remaining_seconds": remaining_seconds,
            })

    entries.sort(
        key=lambda entry: (
            0 if entry["ready"] else 1,
            0 if entry["ready"] else entry["remaining_seconds"],
            entry["boss"].casefold(),
            entry["map_type"],
        )
    )

    upcoming_rank = 0
    for entry in entries:
        if entry["ready"]:
            entry["order"] = "READY"
            continue
        upcoming_rank += 1
        if upcoming_rank == 1:
            entry["order"] = "NEXT"
        elif upcoming_rank == 2:
            entry["order"] = "AFTER"
        else:
            entry["order"] = f"#{upcoming_rank}"
    return entries


def _normalize_timer_record(record, map_type):
    if not isinstance(record, dict):
        return record, False
    try:
        kill_time = datetime.fromisoformat(
            record.get("last_kill", record.get("killed_at"))
        )
    except (KeyError, TypeError, ValueError):
        return record, False

    normalized = dict(record)
    normalized.update(make_kill_record(kill_time, map_type))
    return normalized, normalized != record


def migrate_kill_log(data):
    if not isinstance(data, dict):
        raise ValueError("The kill log must contain a JSON object")

    migrated = {}
    changed = False
    for boss, boss_data in data.items():
        if not isinstance(boss_data, dict):
            migrated[boss] = {UNPARSED_LEGACY_RECORD: boss_data}
            changed = True
            continue

        if any(field in boss_data for field in ("last_kill", "respawn_time", "map_type")):
            map_type = boss_data.get("map_type")
            if not isinstance(map_type, str) or map_type not in RESPAWN_TIMES:
                migrated[boss] = {UNPARSED_LEGACY_RECORD: boss_data}
            else:
                record, _ = _normalize_timer_record(boss_data, map_type)
                migrated[boss] = {map_type: record}
            changed = True
            continue

        boss_timers = {}
        for key, record in boss_data.items():
            if key in RESPAWN_TIMES:
                if not (
                    isinstance(record, dict)
                    and "last_kill" in record
                    and "respawn_time" in record
                ):
                    record, record_changed = _normalize_timer_record(record, key)
                    changed = changed or record_changed
            boss_timers[key] = record
        migrated[boss] = boss_timers

    return migrated, changed or migrated != data


def normalize_character_ocr(text):
    if not text:
        return None

    expected_name = "minimigs"
    normalized = "".join(character for character in text.casefold() if character.isalnum())
    for start in range(len(normalized)):
        for length in range(len(expected_name) - 1, len(expected_name) + 2):
            candidate = normalized[start:start + length]
            if (
                candidate.startswith(expected_name[0])
                and candidate.endswith(expected_name[-1])
                and SequenceMatcher(None, candidate, expected_name).ratio() >= 0.85
            ):
                return expected_name
    return None


def parse_woe_announcement(text):
    if not text:
        return None

    guild_match = re.search(
        r"\bguild\s*[\[(](?P<guild>[^\]\)]+)[\]\)]",
        text,
        re.IGNORECASE,
    )
    if not guild_match:
        return None

    announcement_tail = text[guild_match.end():]
    source_positions = []
    compact_tail = []
    for index, character in enumerate(announcement_tail):
        if character.isalnum():
            compact_tail.append(character.casefold())
            source_positions.append(index)

    compact_tail = "".join(compact_tail)
    phrase_start = compact_tail.find("has")
    expected_phrase = "hastakencontrolof"
    if phrase_start < 0:
        return None

    best_match = None
    for length in range(len(expected_phrase) - 3, len(expected_phrase) + 4):
        candidate = compact_tail[phrase_start:phrase_start + length]
        similarity = SequenceMatcher(None, candidate, expected_phrase).ratio()
        if best_match is None or similarity > best_match[0]:
            best_match = (similarity, length)
    if best_match is None or best_match[0] < 0.8:
        return None

    phrase_end = phrase_start + best_match[1]
    if phrase_end <= phrase_start or phrase_end > len(source_positions):
        return None
    remaining = announcement_tail[source_positions[phrase_end - 1] + 1:]
    castle_text = remaining
    location_start = re.search(r"\s+in\s*[\[(]", remaining, re.IGNORECASE)
    if location_start:
        castle_text = remaining[:location_start.start()]
    castle = _find_woe_castle_in_announcement(castle_text)
    if not castle:
        return None

    location_match = re.search(
        r"in\s*[\[(](?P<location>[^\]\)]+)[\]\)]",
        remaining,
        re.IGNORECASE,
    )

    guild = guild_match.group("guild").strip()
    location = (
        location_match.group("location").strip(" \t\r\n\ufffd")
        if location_match
        else ""
    )
    if not guild:
        return None
    return guild, castle, location


def announcement_region_for_window(geometry):
    logical_width = geometry.logical_bounds[2] - geometry.logical_bounds[0]
    logical_height = geometry.logical_bounds[3] - geometry.logical_bounds[1]
    if logical_width <= 0 or logical_height <= 0:
        raise ValueError("The selected game window has invalid dimensions")
    return (
        round(logical_width * 0.05),
        round(logical_height * 0.025),
        round(logical_width * 0.95),
        round(logical_height * 0.40),
    )


REFERENCE_SCREEN = (1920, 1080)
COMPACT_FACTOR = 0.8
CHARACTER_REGION = (22, 26, 120, 42)
# The game's character-name label is anchored top-left in fixed client pixels
# (it does not scale with window size), so this region must not be proportional.
TARGET_WINDOW_AREA_FRACTION = 0.10
MIN_WINDOW_SIZE = (300, 280)


def ui_scale_for_screen(screen_width, screen_height, dpi_scale=1.0):
    """UI scale relative to a 1920x1080 logical-pixel screen (clamped)."""
    dpi_scale = dpi_scale if dpi_scale and dpi_scale > 0 else 1.0
    logical_w = screen_width / dpi_scale
    logical_h = screen_height / dpi_scale
    ratio = min(logical_w / REFERENCE_SCREEN[0], logical_h / REFERENCE_SCREEN[1])
    return max(0.8, min(1.25, ratio)) * COMPACT_FACTOR


def fit_dialog_to_screen(
    screen_width,
    screen_height,
    preferred=(560, 300),
    minimum=(420, 240),
    margin=48,
    dpi_scale=1.0,
):
    """Dialog size in physical px from logical preferred/minimum sizes."""
    dpi_scale = dpi_scale if dpi_scale and dpi_scale > 0 else 1.0
    available_width = max(1, screen_width - round(margin * dpi_scale))
    available_height = max(1, screen_height - round(margin * dpi_scale))
    return (
        round(min(max(preferred[0], minimum[0]) * dpi_scale, available_width)),
        round(min(max(preferred[1], minimum[1]) * dpi_scale, available_height)),
    )


def fit_window_to_screen(screen_width, screen_height, dpi_scale=1.0, margin=32):
    """Window size (physical px) covering ~10% of the screen, never below a
    minimum and never larger than the screen."""
    dpi_scale = dpi_scale if dpi_scale and dpi_scale > 0 else 1.0
    logical_w = screen_width / dpi_scale
    logical_h = screen_height / dpi_scale
    area = TARGET_WINDOW_AREA_FRACTION * logical_w * logical_h
    width = (area * 0.9) ** 0.5
    height = area / width
    width = max(MIN_WINDOW_SIZE[0], width)
    height = max(MIN_WINDOW_SIZE[1], height)
    width = min(width, max(MIN_WINDOW_SIZE[0], logical_w - margin))
    height = min(height, max(MIN_WINDOW_SIZE[1], logical_h - margin))
    return round(width * dpi_scale), round(height * dpi_scale)


def ocr_scale_for_height(crop_height, target_height=64, low=2, high=8):
    """Upscale factor so the OCR input is about target_height px tall."""
    if crop_height <= 0:
        return low
    return max(low, min(high, round(target_height / crop_height)))


def min_mask_pixels(image_shape, base=80):
    """Gold-pixel gate: never stricter than base, relaxed for small crops."""
    ref_h = REFERENCE_SCREEN[1] * 0.375
    ref_w = REFERENCE_SCREEN[0] * 0.90
    area = image_shape[0] * image_shape[1]
    return max(8, min(base, round(base * area / (ref_w * ref_h))))


class WindowFinder:
    """Finds visible Ragnarok clients and their physical screen bounds."""

    @staticmethod
    def list_game_windows():
        return list_ragnarok_windows()


class BossRespawnTimer:
    def __init__(self, root):
        self.root = root
        self.root.title("MaqTools-RO - Ragnarok Boss Timer")
        self.settings = load_settings()
        self.discord_worker = None
        self.discord_worker_lock = threading.Lock()
        self.discord_dialog = None
        self.discord_dialog_status = None
        enabled_channels = []
        misconfigured_channels = []
        for channel, (enabled_key, url_key, label) in (
            DISCORD_CHANNEL_SETTINGS.items()
        ):
            if not self.settings.get(enabled_key):
                continue
            url = self.settings.get(url_key, "")
            if not url:
                misconfigured_channels.append(label)
                continue
            try:
                validate_webhook_url(url)
            except WebhookError:
                misconfigured_channels.append(label)
            else:
                enabled_channels.append(label)
        if misconfigured_channels:
            labels = ", ".join(misconfigured_channels)
            self.discord_status = (
                f"Automatic Discord setup needs attention: {labels} webhook."
            )
            self.discord_status_color = "red"
        elif enabled_channels:
            self.discord_status = (
                f"Automatic Discord posts enabled: {', '.join(enabled_channels)}."
            )
            self.discord_status_color = "green"
        else:
            self.discord_status = "Automatic posts off."
            self.discord_status_color = "#666666"
        self.discord_status_var = tk.StringVar(value=self.discord_status)
        self.discord_status_label = None
        self._closing = False
        dpi_scale = self.root.winfo_fpixels("1i") / 96
        base_dpi = self.root.winfo_fpixels("1i")
        self.ui_scale = ui_scale_for_screen(
            self.root.winfo_screenwidth(),
            self.root.winfo_screenheight(),
            dpi_scale,
        )
        # Tk point sizes follow tk scaling, so this scales every font at once.
        self.root.tk.call("tk", "scaling", base_dpi / 72 * self.ui_scale)
        px = dpi_scale * self.ui_scale
        width, height = fit_window_to_screen(
            self.root.winfo_screenwidth(),
            self.root.winfo_screenheight(),
            dpi_scale,
        )
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(
            round(MIN_WINDOW_SIZE[0] * dpi_scale),
            round(MIN_WINDOW_SIZE[1] * dpi_scale),
        )
        self.root.resizable(True, True)
        self.root.attributes("-topmost", bool(self.settings.get("always_on_top")))
        self.row_height = max(14, round(24 * px))
        self.tree_min_width = round(240 * px)
        
        self.bosses = []
        self.kill_log = {}
        self.selected_window = None
        self.window_name = None
        self.monitoring = False
        self.last_detected_timer = None
        self.last_detection_time = None
        self.woe_castles = {}
        self.woe_owners = {}
        self.detected_character = None
        
        self.load_data()
        self.create_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.close_application)
        self.update_timers()
        
    def load_data(self):
        """Load boss list and kill log"""
        if os.path.exists(BOSS_LIST_FILE):
            with open(BOSS_LIST_FILE, 'r') as f:
                self.bosses = json.load(f)
        else:
            self.bosses = ["Phreeoni", "Mistress", "Doppelganger", "Osiris", "Drake", "Eddga", "Garm"]
        
        if os.path.exists(KILL_LOG_FILE):
            try:
                with open(KILL_LOG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.kill_log, migrated = migrate_kill_log(data)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                raise RuntimeError(
                    f"Cannot load kill history from {KILL_LOG_FILE}: {exc}"
                ) from exc
            if migrated:
                self.save_kill_log()
    
    def save_kill_log(self):
        """Atomically save the kill log."""
        directory = os.path.dirname(KILL_LOG_FILE) or DATA_DIR
        os.makedirs(directory, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=directory,
                prefix=".kill_log.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                temporary_path = temporary_file.name
                json.dump(self.kill_log, temporary_file, indent=2)
            os.replace(temporary_path, KILL_LOG_FILE)
            temporary_path = None
        finally:
            if temporary_path and os.path.exists(temporary_path):
                os.remove(temporary_path)
    
    def create_ui(self):
        """Create user interface"""
        style = ttk.Style(self.root)
        style.configure("TLabel", font=("Arial", 9))
        style.configure("TLabelframe.Label", font=("Arial", 9, "bold"))
        style.configure("TButton", font=("Arial", 9))
        style.configure("Treeview", font=("Arial", 9), rowheight=self.row_height)
        style.configure("Treeview.Heading", font=("Arial", 9, "bold"), padding=(4, 2))

        toolbar = ttk.Frame(self.root)
        toolbar.pack(side=tk.TOP, fill=tk.X)
        self.pin_var = tk.BooleanVar(value=bool(self.settings.get("always_on_top")))
        ttk.Checkbutton(
            toolbar,
            text="Always on top",
            variable=self.pin_var,
            command=self.toggle_always_on_top,
        ).pack(side=tk.RIGHT, padx=6)
        ttk.Button(
            toolbar,
            text="Discord settings",
            command=self.open_discord_settings,
        ).pack(side=tk.RIGHT, padx=3)
        self.discord_status_label = ttk.Label(
            toolbar,
            textvariable=self.discord_status_var,
            anchor=tk.W,
            font=("Arial", 7),
            foreground=self.discord_status_color,
        )
        self.discord_status_label.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self.boss_tab = ttk.Frame(self.notebook)
        self.woe_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.boss_tab, text="Boss Timers")
        self.notebook.add(self.woe_tab, text="WoE Castles")

        step1_frame = ttk.LabelFrame(self.boss_tab, text="Window", padding=4)
        step1_frame.pack(side=tk.TOP, fill=tk.X, padx=8, pady=3)
        self.select_button = ttk.Button(
            step1_frame,
            text="Select Client",
            command=self.select_window,
            width=13,
        )
        self.select_button.pack(side=tk.LEFT, padx=3)
        self.window_label = ttk.Label(
            step1_frame,
            text="No window selected",
            foreground="red",
            font=("Arial", 9, "bold"),
            justify=tk.LEFT,
            anchor=tk.W,
        )
        self.window_label.pack(
            side=tk.LEFT,
            fill=tk.X,
            expand=True,
            padx=4,
            pady=(3, 0),
        )

        step2_frame = ttk.LabelFrame(self.boss_tab, text="Monitoring", padding=4)
        step2_frame.pack(side=tk.TOP, fill=tk.X, padx=8, pady=3)
        btn2_frame = ttk.Frame(step2_frame)
        btn2_frame.pack(fill=tk.X)
        self.monitor_btn = ttk.Button(
            btn2_frame,
            text="Start Monitoring",
            command=self.toggle_monitoring,
            width=15,
            state=tk.DISABLED,
        )
        self.monitor_btn.pack(side=tk.LEFT, padx=3)
        self.monitoring_label = ttk.Label(
            btn2_frame,
            text="Stopped",
            foreground="red",
            font=("Arial", 9, "bold"),
            justify=tk.LEFT,
            anchor=tk.W,
        )
        self.monitoring_label.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=7)

        info_frame = ttk.LabelFrame(self.boss_tab, text="Detection Status", padding=4)
        info_frame.pack(side=tk.TOP, fill=tk.X, padx=8, pady=3)
        grid_frame = ttk.Frame(info_frame)
        grid_frame.pack(fill=tk.X)
        ttk.Label(grid_frame, text="Character:", font=("Arial", 8)).grid(
            row=0, column=0, sticky=tk.W, padx=4
        )
        self.char_label = ttk.Label(
            grid_frame,
            text="Not detected",
            foreground="orange",
            font=("Arial", 8, "bold"),
        )
        self.char_label.grid(row=0, column=1, sticky=tk.W, padx=5)
        ttk.Label(grid_frame, text="Announcement:", font=("Arial", 8)).grid(
            row=0, column=2, sticky=tk.W, padx=4
        )
        self.announce_label = ttk.Label(
            grid_frame,
            text="Waiting...",
            foreground="orange",
            font=("Arial", 8, "bold"),
        )
        self.announce_label.grid(row=0, column=3, sticky=tk.W, padx=5)
        grid_frame.columnconfigure(1, weight=1)
        grid_frame.columnconfigure(3, weight=1)

        table_frame = ttk.LabelFrame(
            self.boss_tab,
            text="Respawn Queue (ready first, earliest next)",
            padding=4,
        )
        table_frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=3)
        scroll = ttk.Scrollbar(table_frame)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        queue_header = ttk.Frame(table_frame)
        queue_header.pack(side=tk.TOP, fill=tk.X, pady=(0, 2))
        self.queue_status = ttk.Label(
            queue_header,
            text="No recorded respawns",
            font=("Arial", 8),
        )
        self.queue_status.pack(side=tk.LEFT, anchor=tk.W, padx=4)
        self.send_boss_info_button = ttk.Button(
            queue_header,
            text="Send latest to Discord",
            command=self.send_latest_boss_info,
        )
        self.send_boss_info_button.pack(side=tk.RIGHT, padx=3)
        self.tree = ttk.Treeview(
            table_frame,
            columns=("Order", "Boss", "Mode", "Respawn", "Remaining"),
            height=5,
            yscrollcommand=scroll.set,
        )
        scroll.config(command=self.tree.yview)
        self.tree.heading("#0", text="")
        self.tree.heading("Order", text="Order")
        self.tree.heading("Boss", text="Boss")
        self.tree.heading("Mode", text="Mode")
        self.tree.heading("Respawn", text="Respawn")
        self.tree.heading("Remaining", text="In")
        self.tree.column("#0", width=0, stretch=False)
        self.tree.column("Order", width=60, minwidth=36, anchor=tk.CENTER, stretch=False)
        self.tree.column("Boss", width=90, minwidth=60, anchor=tk.W, stretch=True)
        self.tree.column("Mode", width=50, minwidth=34, anchor=tk.CENTER, stretch=False)
        self.tree.column("Respawn", width=55, minwidth=40, anchor=tk.CENTER, stretch=False)
        self.tree.column("Remaining", width=50, minwidth=36, anchor=tk.CENTER, stretch=False)
        self.tree.pack(fill=tk.BOTH, expand=True)

        self.tree_items = {}

        woe_frame = ttk.Frame(self.woe_tab, padding=6)
        woe_frame.pack(fill=tk.BOTH, expand=True)
        woe_header = ttk.Frame(woe_frame)
        woe_header.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(
            woe_header,
            text="WOE CASTLES - 10 OPEN",
            font=("Segoe UI", 12, "bold"),
            foreground="#b28a37",
        ).pack(side=tk.LEFT, anchor=tk.W)
        self.send_castle_info_button = ttk.Button(
            woe_header,
            text="Send latest to Discord",
            command=self.send_latest_castle_info,
        )
        self.send_castle_info_button.pack(side=tk.RIGHT, padx=3)
        self.woe_status = ttk.Label(
            woe_frame,
            text="Waiting for a WoE capture announcement",
            foreground="#777777",
            font=("Arial", 8),
            wraplength=440,
            justify=tk.LEFT,
        )
        self.woe_status.pack(fill=tk.X, anchor=tk.W, pady=(0, 4))
        cards_frame = ttk.Frame(woe_frame)
        cards_frame.pack(fill=tk.BOTH, expand=True)
        woe_canvas = tk.Canvas(cards_frame, highlightthickness=0)
        woe_scroll = ttk.Scrollbar(
            cards_frame,
            orient=tk.VERTICAL,
            command=woe_canvas.yview,
        )
        woe_canvas.configure(yscrollcommand=woe_scroll.set)
        woe_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        woe_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        woe_grid = ttk.Frame(woe_canvas)
        woe_grid_window = woe_canvas.create_window(
            (0, 0),
            window=woe_grid,
            anchor=tk.NW,
        )

        def update_scroll_region(_event):
            woe_canvas.configure(scrollregion=woe_canvas.bbox("all"))

        def update_grid_width(event):
            woe_canvas.itemconfigure(woe_grid_window, width=event.width)

        woe_grid.bind("<Configure>", update_scroll_region)
        woe_canvas.bind("<Configure>", update_grid_width)
        for column, (realm, castles) in enumerate(WOE_CASTLE_GROUPS):
            woe_grid.columnconfigure(column, weight=1, uniform="realm")
            realm_frame = ttk.LabelFrame(
                woe_grid,
                text=realm,
                padding=6,
                width=220,
            )
            realm_frame.grid_propagate(False)
            realm_frame.grid(
                row=0,
                column=column,
                sticky=tk.NSEW,
                padx=4,
                pady=2,
            )
            for castle in castles:
                card = tk.Frame(
                    realm_frame,
                    background="#17212b",
                    padx=6,
                    pady=3,
                    highlightbackground="#394956",
                    highlightthickness=1,
                )
                card.pack(fill=tk.X, padx=2, pady=3)
                tk.Label(
                    card,
                    text=castle,
                    background="#17212b",
                    foreground="#efc968",
                    font=("Segoe UI", 8, "bold"),
                    anchor=tk.W,
                    wraplength=100,
                    justify=tk.LEFT,
                ).grid(row=0, column=0, sticky=tk.NSEW, padx=(0, 4))
                guild_label = tk.Label(
                    card,
                    text="Awaiting",
                    background="#17212b",
                    foreground="#b8c2ca",
                    font=("Segoe UI", 8),
                    anchor=tk.W,
                    wraplength=100,
                    justify=tk.LEFT,
                )
                guild_label.grid(row=0, column=1, sticky=tk.NSEW)
                card.grid_columnconfigure(0, weight=1, uniform="card")
                card.grid_columnconfigure(1, weight=1, uniform="card")
                self.woe_castles[castle] = guild_label

        ttk.Label(
            woe_frame,
            text="Selected-window capture only; no game memory access.",
            font=("Arial", 7),
            wraplength=440,
            justify=tk.LEFT,
        ).pack(fill=tk.X, anchor=tk.W, pady=(3, 0))

        self.root.bind("<Configure>", self._resize_ui_to_window)
        self.root.after_idle(self._resize_ui_to_window)

    def toggle_always_on_top(self):
        enabled = bool(self.pin_var.get())
        self.root.attributes("-topmost", enabled)
        self.settings["always_on_top"] = enabled
        try:
            save_settings(self.settings)
        except OSError as exc:
            messagebox.showwarning(
                "Settings not saved",
                f"Always on top applies now but could not be saved: {exc}",
            )

    def open_discord_settings(self):
        if self.discord_dialog is not None and self.discord_dialog.winfo_exists():
            self.discord_dialog.deiconify()
            self.discord_dialog.lift()
            return

        dialog = tk.Toplevel(self.root)
        self.discord_dialog = dialog
        dialog.title("Discord webhook")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.protocol("WM_DELETE_WINDOW", self.close_discord_settings)

        work_left, work_top, work_right, work_bottom = get_window_work_area(
            self.root.winfo_id()
        )
        work_width = work_right - work_left
        work_height = work_bottom - work_top
        dpi_scale = dialog.winfo_fpixels("1i") / 96
        width, height = fit_dialog_to_screen(
            work_width,
            work_height,
            preferred=(440, 245),
            minimum=(300, 184),
            margin=40,
            dpi_scale=dpi_scale,
        )
        x = work_left + (work_width - width) // 2
        y = work_top + (work_height - height) // 2

        import tkinter.font as tkfont

        font_family = tkfont.nametofont("TkDefaultFont").actual("family")
        font_size = 7 if width < 360 or height < 220 else 9
        dialog_font = tkfont.Font(
            root=dialog,
            family=font_family,
            size=font_size,
        )
        style = ttk.Style(dialog)
        style.configure("DiscordSettings.TCheckbutton", font=dialog_font)
        style.configure("DiscordSettings.TLabel", font=dialog_font)
        style.configure("DiscordSettings.TEntry", font=dialog_font)
        style.configure("DiscordSettings.TButton", font=dialog_font)
        dialog._discord_settings_font = dialog_font
        dialog._discord_settings_style = style

        body = ttk.Frame(dialog, padding=(8, 4, 8, 0))
        body.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        footer = ttk.Frame(dialog, padding=(8, 0, 8, 2))
        footer.pack(side=tk.BOTTOM, fill=tk.X)
        endpoint_vars = {}
        for channel, (enabled_key, url_key, label) in (
            DISCORD_CHANNEL_SETTINGS.items()
        ):
            controls = ttk.Frame(body)
            controls.pack(fill=tk.X, pady=(0, 2))

            enabled_var = tk.BooleanVar(
                value=bool(self.settings.get(enabled_key))
            )
            url_var = tk.StringVar(value=self.settings.get(url_key, ""))
            ttk.Checkbutton(
                controls,
                text=f"{label} auto",
                variable=enabled_var,
                style="DiscordSettings.TCheckbutton",
            ).pack(side=tk.LEFT, padx=(0, 3))
            ttk.Button(
                controls,
                text="Test",
                command=lambda name=channel, value=url_var: (
                    self.test_discord_webhook(name, value.get())
                ),
                style="DiscordSettings.TButton",
                width=5,
            ).pack(side=tk.RIGHT)
            ttk.Entry(
                controls,
                textvariable=url_var,
                show="*",
                width=20,
                style="DiscordSettings.TEntry",
            ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3))
            endpoint_vars[channel] = (enabled_var, url_var)

        self.discord_dialog_status = tk.StringVar(value=self.discord_status)
        ttk.Label(
            footer,
            textvariable=self.discord_dialog_status,
            wraplength=max(110, width - 100),
            justify=tk.LEFT,
            style="DiscordSettings.TLabel",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))

        ttk.Button(
            footer,
            text="Save",
            command=lambda: self.save_discord_settings(
                endpoint_vars["boss"][0].get(),
                endpoint_vars["boss"][1].get(),
                endpoint_vars["castle"][0].get(),
                endpoint_vars["castle"][1].get(),
                dialog,
            ),
            style="DiscordSettings.TButton",
            width=6,
        ).pack(side=tk.LEFT)
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.update_idletasks()
        bounds = get_window_geometry(
            get_root_window_handle(dialog.winfo_id())
        ).physical_bounds
        window_width = bounds[2] - bounds[0]
        window_height = bounds[3] - bounds[1]
        target_x = work_left + max(0, (work_width - window_width) // 2)
        target_y = work_top + max(0, (work_height - window_height) // 2)
        dialog.geometry(
            f"{width}x{height}+{x + target_x - bounds[0]}+"
            f"{y + target_y - bounds[1]}"
        )

    def close_discord_settings(self):
        dialog = self.discord_dialog
        self.discord_dialog = None
        self.discord_dialog_status = None
        if dialog is not None and dialog.winfo_exists():
            dialog.destroy()

    def save_discord_settings(
        self,
        boss_enabled,
        boss_url,
        castle_enabled,
        castle_url,
        dialog=None,
    ):
        channel_values = {
            "boss": (boss_enabled, boss_url),
            "castle": (castle_enabled, castle_url),
        }
        validated_values = {}
        for channel, (enabled, url) in channel_values.items():
            _enabled_key, _url_key, label = DISCORD_CHANNEL_SETTINGS[channel]
            url = url.strip()
            if enabled and not url:
                messagebox.showerror(
                    "Discord settings not saved",
                    f"Enter the {label.lower()} webhook URL before enabling "
                    "automatic posts.",
                    parent=dialog,
                )
                return
            if url:
                try:
                    validate_webhook_url(url)
                except WebhookError as error:
                    messagebox.showerror(
                        "Discord settings not saved",
                        str(error),
                        parent=dialog,
                    )
                    return
            validated_values[channel] = (bool(enabled), url)

        updated_settings = dict(self.settings)
        updated_settings.pop("discord_enabled", None)
        updated_settings.pop("discord_webhook_url", None)
        enabled_labels = []
        for channel, (enabled_key, url_key, label) in (
            DISCORD_CHANNEL_SETTINGS.items()
        ):
            enabled, url = validated_values[channel]
            updated_settings[enabled_key] = enabled
            updated_settings[url_key] = url
            if enabled:
                enabled_labels.append(label)
        try:
            save_settings(updated_settings)
        except OSError as error:
            messagebox.showerror(
                "Discord settings not saved",
                f"Local settings could not be saved: {error}",
                parent=dialog,
            )
            return

        self.settings = updated_settings
        if enabled_labels:
            self._set_discord_status(
                f"Auto posts on: {', '.join(enabled_labels)}."
            )
        else:
            self._set_discord_status("Automatic posts off.")

    def test_discord_webhook(self, channel, url):
        _enabled_key, _url_key, label = DISCORD_CHANNEL_SETTINGS[channel]
        kind = f"{channel}_test"
        try:
            self._submit_discord(url.strip(), build_test_payload(), kind)
        except WebhookError as error:
            self._set_discord_status(f"{label} webhook test failed: {error}")
            messagebox.showerror(
                f"{label} webhook test failed",
                str(error),
                parent=self.discord_dialog,
            )
            return
        self._set_discord_status(f"{label} webhook test is being sent.")

    def send_latest_boss_info(self):
        try:
            payloads = build_boss_snapshot_payloads(
                build_respawn_queue(self.kill_log, self.bosses)
            )
        except WebhookError as error:
            self._discord_delivery_result("boss_manual", False, str(error))
            return
        self._send_manual_discord_snapshot("boss", payloads)

    def send_latest_castle_info(self):
        owners = [
            (castle_name, self.woe_owners.get(castle_name))
            for castle_name in WOE_CASTLE_NAMES
        ]
        try:
            payloads = build_castle_snapshot_payloads(owners)
        except WebhookError as error:
            self._discord_delivery_result("castle_manual", False, str(error))
            return
        self._send_manual_discord_snapshot("castle", payloads)

    def _send_manual_discord_snapshot(self, channel, payloads):
        _enabled_key, url_key, label = DISCORD_CHANNEL_SETTINGS[channel]
        kind = f"{channel}_manual"
        url = getattr(self, "settings", {}).get(url_key, "")
        try:
            self._submit_discord(url, payloads, kind)
        except WebhookError as error:
            self._discord_delivery_result(kind, False, str(error))
            return
        self._set_discord_status(
            f"Latest {label.lower()} snapshot is being sent."
        )

    def _submit_discord(self, url, payload, kind):
        worker = self._get_discord_worker()
        worker.submit(url, payload, kind)

    def _queue_discord_notification(self, payload, kind="event"):
        settings = getattr(self, "settings", {})
        if kind not in DISCORD_CHANNEL_SETTINGS:
            raise ValueError(f"Unsupported Discord notification type: {kind}")
        enabled_key, url_key, label = DISCORD_CHANNEL_SETTINGS[kind]
        if not settings.get(enabled_key):
            return
        url = settings.get(url_key, "")
        if not url:
            self._discord_delivery_result(
                kind,
                False,
                f"Automatic {label.lower()} posts are enabled, but no "
                "webhook URL is configured.",
            )
            return
        try:
            self._submit_discord(url, payload, kind)
        except WebhookError as error:
            self._discord_delivery_result(kind, False, str(error))

    def _get_discord_worker(self):
        with self.discord_worker_lock:
            if self.discord_worker is None:
                self.discord_worker = DiscordWebhookWorker(
                    self._discord_delivery_result
                )
            return self.discord_worker

    def _discord_delivery_result(self, kind, succeeded, message):
        if self._closing:
            return
        if kind in ("boss_test", "castle_test"):
            label = DISCORD_CHANNEL_SETTINGS[kind.split("_", 1)[0]][2]
            prefix = (
                f"{label} webhook test succeeded: "
                if succeeded
                else f"{label} webhook test failed: "
            )
        elif kind in ("boss_manual", "castle_manual"):
            label = DISCORD_CHANNEL_SETTINGS[kind.split("_", 1)[0]][2]
            prefix = (
                f"Latest {label.lower()} snapshot sent: "
                if succeeded
                else f"Latest {label.lower()} snapshot failed: "
            )
        elif kind == "castle":
            prefix = "Castle update sent: " if succeeded else "Castle update failed: "
        elif kind == "boss":
            prefix = "Boss summary sent: " if succeeded else "Boss summary failed: "
        else:
            prefix = "Discord update sent: " if succeeded else "Discord update failed: "
        status = prefix + message
        try:
            self.root.after(
                0,
                lambda: self._set_discord_status(status)
                if not self._closing
                else None,
            )
        except tk.TclError:
            return

    def _set_discord_status(self, status):
        self.discord_status = status
        self.discord_status_var.set(status)
        if self.discord_status_label is not None:
            lowered_status = status.casefold()
            if "failed" in lowered_status or "no webhook url" in lowered_status:
                foreground = "red"
            elif "being sent" in lowered_status:
                foreground = "#9a6700"
            elif (
                "sent" in lowered_status
                or "succeeded" in lowered_status
                or "enabled" in lowered_status
            ):
                foreground = "green"
            else:
                foreground = "#666666"
            self.discord_status_color = foreground
            self.discord_status_label.configure(foreground=foreground)
        if (
            self.discord_dialog_status is not None
            and self.discord_dialog is not None
            and self.discord_dialog.winfo_exists()
        ):
            self.discord_dialog_status.set(status)

    def close_application(self):
        self._closing = True
        self.monitoring = False
        with self.discord_worker_lock:
            if self.discord_worker is not None:
                self.discord_worker.close()
        self.root.destroy()

    def _resize_ui_to_window(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        label_width = max(
            120,
            self.root.winfo_width() - self.select_button.winfo_width() - 56,
        )
        self.window_label.configure(wraplength=label_width)
        self.monitoring_label.configure(
            wraplength=max(160, self.root.winfo_width() - self.monitor_btn.winfo_width() - 48)
        )
        if self.discord_status_label is not None:
            self.discord_status_label.configure(
                wraplength=max(140, self.root.winfo_width() - 170)
            )
        self.woe_status.configure(
            wraplength=max(240, self.woe_tab.winfo_width() - 32)
        )
        for guild_label in self.woe_castles.values():
            guild_label.configure(
                wraplength=max(80, (self.woe_tab.winfo_width() - 100) // 4)
            )

        tree_width = max(self.tree_min_width, self.tree.winfo_width() - 2)
        order_width = max(34, int(tree_width * 0.16))
        boss_width = max(56, int(tree_width * 0.31))
        mode_width = max(32, int(tree_width * 0.14))
        respawn_width = max(38, int(tree_width * 0.17))
        remaining_width = max(
            34,
            tree_width - order_width - boss_width - mode_width - respawn_width,
        )
        self.tree.column("Order", width=order_width)
        self.tree.column("Boss", width=boss_width)
        self.tree.column("Mode", width=mode_width)
        self.tree.column("Respawn", width=respawn_width)
        self.tree.column("Remaining", width=remaining_width)
    
    def select_window(self):
        """Select one of the visible Ragnarok clients by its process identity."""
        try:
            named_windows = WindowFinder.list_game_windows()
        except Exception as exc:
            messagebox.showerror("Window detection failed", str(exc))
            return

        if not named_windows:
            messagebox.showerror(
                "No Ragnarok clients found",
                "Open a visible Ragnarok : Zero Global client, then select it here.",
            )
            return
        
        select_win = tk.Toplevel(self.root)
        select_win.title("Select Ragnarok Client")
        select_win.transient(self.root)
        select_win.update_idletasks()
        work_left, work_top, work_right, work_bottom = get_window_work_area(
            self.root.winfo_id()
        )
        work_width = work_right - work_left
        work_height = work_bottom - work_top
        dpi_scale = select_win.winfo_fpixels("1i") / 96
        width, height = fit_dialog_to_screen(
            work_width,
            work_height,
            preferred=(640, 320),
            minimum=(420, 240),
            margin=48,
            dpi_scale=dpi_scale,
        )
        x = work_left + (work_width - width) // 2
        y = work_top + (work_height - height) // 2
        select_win.geometry(f"{width}x{height}+{x}+{y}")

        header = ttk.Label(
            select_win,
            text="Select a client to inspect its full path, then choose it to monitor.",
            font=("Arial", 9, "bold"),
            wraplength=width - 28,
            justify=tk.LEFT,
        )
        header.grid(row=0, column=0, sticky="ew", padx=12, pady=8)
        
        frame = ttk.Frame(select_win)
        frame.grid(row=1, column=0, sticky="nsew", padx=10, pady=4)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL)
        scroll.grid(row=0, column=1, sticky="ns")
        column_space = max(1, width - 56)
        display_width = round(column_space * 0.18)
        position_width = round(column_space * 0.42)
        pid_width = round(column_space * 0.15)
        hwnd_width = column_space - display_width - position_width - pid_width
        client_tree = ttk.Treeview(
            frame,
            columns=("Display", "Size / Position", "PID", "HWND"),
            show="headings",
            selectmode="browse",
            yscrollcommand=scroll.set,
            height=1,
        )
        scroll.config(command=client_tree.yview)
        client_tree.heading("Display", text="Display")
        client_tree.heading("Size / Position", text="Physical size / position")
        client_tree.heading("PID", text="PID")
        client_tree.heading("HWND", text="HWND")
        client_tree.column("Display", width=display_width, minwidth=max(1, round(display_width * 0.6)), stretch=False)
        client_tree.column("Size / Position", width=position_width, minwidth=max(1, round(position_width * 0.6)))
        client_tree.column("PID", width=pid_width, minwidth=max(1, round(pid_width * 0.6)), stretch=False)
        client_tree.column("HWND", width=hwnd_width, minwidth=max(1, round(hwnd_width * 0.6)), stretch=False)
        client_tree.grid(row=0, column=0, sticky="nsew")
        
        for i, w in enumerate(named_windows):
            left, top, right, bottom = w["geometry"].physical_bounds
            display = w.get("monitor_device", "Unknown display").split("\\")[-1]
            client_tree.insert(
                "",
                tk.END,
                iid=str(i),
                values=(
                    display,
                    f"{right - left}x{bottom - top} at ({left}, {top})",
                    w["pid"],
                    f'0x{w["hwnd"]:X}',
                ),
            )

        footer = ttk.Frame(select_win)
        footer.grid(row=2, column=0, sticky="ew", padx=10, pady=(4, 8))
        footer.columnconfigure(0, weight=1)
        details_frame = ttk.Frame(footer)
        details_frame.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        details_frame.columnconfigure(0, weight=1)
        details = tk.Text(
            details_frame,
            height=1,
            wrap=tk.WORD,
            font=("Arial", 8),
            relief=tk.FLAT,
            borderwidth=0,
            state=tk.DISABLED,
        )
        details.grid(row=0, column=0, sticky="ew")
        details_scroll = ttk.Scrollbar(details_frame, orient=tk.VERTICAL, command=details.yview)
        details_scroll.grid(row=0, column=1, sticky="ns")
        details.configure(yscrollcommand=details_scroll.set)
        details.configure(state=tk.NORMAL)
        details.insert("1.0", "Select a client to view its process path and physical bounds.")
        details.configure(state=tk.DISABLED)

        actions = ttk.Frame(footer)
        actions.grid(row=1, column=0, sticky="ew")
        actions.columnconfigure(0, weight=1)

        def update_details(_event=None):
            selection = client_tree.selection()
            if selection:
                details.configure(state=tk.NORMAL)
                details.delete("1.0", tk.END)
                details.insert("1.0", format_window_details(named_windows[int(selection[0])]))
                details.configure(state=tk.DISABLED)

        client_tree.bind("<<TreeviewSelect>>", update_details)
        select_win.columnconfigure(0, weight=1)
        select_win.rowconfigure(1, weight=1)
        
        def confirm():
            selection = client_tree.selection()
            if not selection:
                messagebox.showwarning("No selection", "Select the Ragnarok client to monitor.")
                return
            
            idx = int(selection[0])
            window = named_windows[idx]
            if not is_valid_game_window(window["hwnd"], window["pid"]):
                messagebox.showerror(
                    "Client changed",
                    "That Ragnarok client closed or changed while the list was open. Reopen the list and choose a current client.",
                )
                select_win.destroy()
                return

            try:
                window["geometry"] = get_window_geometry(window["hwnd"])
            except Exception as exc:
                messagebox.showerror("Cannot read client bounds", str(exc))
                return

            self.selected_window = window
            self.window_name = window["title"]
            left, top, right, bottom = window["geometry"].physical_bounds
            display = window.get("monitor_device", "Unknown display").split("\\")[-1]
            identity = (
                f'{display} | {right - left}x{bottom - top} at ({left}, {top}) | '
                f'PID {window["pid"]} | HWND 0x{window["hwnd"]:X}'
            )
            self.window_label.config(text=identity, foreground="green")
            self.monitor_btn.config(state=tk.NORMAL)
            select_win.destroy()
        
        ttk.Button(
            actions,
            text="Use Selected Client",
            command=confirm,
            width=26,
        ).grid(row=0, column=1, sticky="e")
        select_win.update_idletasks()
        select_win.update()
        select_win.geometry(f"{width}x{height}")
        select_win.update_idletasks()
        dialog_hwnd = get_root_window_handle(select_win.winfo_id())
        bounds = get_window_geometry(dialog_hwnd).physical_bounds
        dialog_width = bounds[2] - bounds[0]
        dialog_height = bounds[3] - bounds[1]
        x = work_left + max(0, (work_width - dialog_width) // 2)
        y = work_top + max(0, (work_height - dialog_height) // 2)
        x = min(x, max(work_left, work_right - dialog_width))
        y = min(y, max(work_top, work_bottom - dialog_height))
        position_window(select_win.winfo_id(), x, y)
    
    def toggle_monitoring(self):
        """Start/stop monitoring"""
        if not self.selected_window:
            messagebox.showerror("No client selected", "Select a Ragnarok client first.")
            return
        
        self.monitoring = not self.monitoring
        
        if self.monitoring:
            self.monitoring_label.config(text="Running", foreground="green")
            self.monitor_btn.config(text="Stop Monitoring")
            monitor_thread = threading.Thread(target=self.monitor_screen, daemon=True)
            monitor_thread.start()
        else:
            self.monitoring = False
            self.monitoring_label.config(text="Stopped", foreground="red")
            self.monitor_btn.config(text="Start Monitoring")
    
    def monitor_screen(self):
        """Main monitoring loop"""
        covered_by = None
        window_capture = None
        attempted_hwnd = None
        capture_error = None
        last_status = None

        def set_status(text, color):
            nonlocal last_status
            if text != last_status:
                self.root.after(
                    0,
                    lambda value=text, foreground=color: self.monitoring_label.config(
                        text=value,
                        foreground=foreground,
                    ),
                )
                last_status = text

        try:
            while self.monitoring:
                window = self.selected_window
                if not is_valid_game_window(window["hwnd"], window["pid"]):
                    raise RuntimeError(
                        "The selected Ragnarok client closed, was hidden, or was minimized."
                    )

                if attempted_hwnd != window["hwnd"]:
                    if window_capture is not None:
                        window_capture.close()
                    window_capture = None
                    attempted_hwnd = window["hwnd"]
                    capture_error = None
                    try:
                        window_capture = WindowsGraphicsCapture(window["hwnd"])
                    except Exception as error:
                        capture_error = str(error)

                geometry = get_window_geometry(window["hwnd"])
                char_region = CHARACTER_REGION
                announce_region = announcement_region_for_window(geometry)

                frame_image = None
                if window_capture is not None:
                    try:
                        frame_image = window_capture.capture()
                    except Exception as error:
                        capture_error = str(error)
                        window_capture.close()
                        window_capture = None

                if frame_image is not None:
                    if covered_by:
                        covered_by = None
                    set_status("Running (Windows window capture)", "green")
                    char_img = capture_frame_region(
                        frame_image, geometry, char_region
                    )
                    announce_img = capture_frame_region(
                        frame_image, geometry, announce_region
                    )
                else:
                    occluder = find_occluding_window(
                        window["hwnd"],
                        (
                            region_to_physical_bbox(geometry, char_region),
                            region_to_physical_bbox(geometry, announce_region),
                        ),
                    )
                    if occluder:
                        covered_by = occluder
                        set_status(
                            f"Waiting: covered by {occluder} (screen fallback)",
                            "orange",
                        )
                        time.sleep(0.5)
                        continue

                    covered_by = None
                    if capture_error:
                        set_status(
                            f"Screen fallback; keep game visible ({capture_error})",
                            "orange",
                        )
                    else:
                        set_status(
                            "Running (screen capture; keep game visible)",
                            "green",
                        )
                    char_img = capture_window_region(geometry, char_region)
                    announce_img = capture_window_region(geometry, announce_region)

                char_name = self.extract_text(char_img)
                if char_name and len(char_name) > 1:
                    self.detected_character = char_name
                    self.root.after(
                        0,
                        lambda n=char_name: self.char_label.config(text=n, foreground="green"),
                    )

                announcement_text = self.extract_announcement_text(announce_img)
                boss_info = self.parse_announcement(announcement_text or "")
                if boss_info:
                    boss_name, map_type = boss_info
                    self.root.after(
                        0,
                        lambda name=boss_name, kind=map_type: self.announce_label.config(
                            text=f"{name} ({kind})",
                            foreground="green",
                        ),
                    )
                    self.log_boss_kill(boss_name, map_type)

                woe_info = parse_woe_announcement(announcement_text)
                if woe_info:
                    self.root.after(
                        0,
                        lambda event=woe_info: self.log_woe_event(*event),
                    )

                time.sleep(0.5)
        except Exception as e:
            self.monitoring = False
            self.root.after(0, lambda error=str(e): self.monitoring_failed(error))
        finally:
            if window_capture is not None:
                window_capture.close()

    def monitoring_failed(self, error):
        self.monitoring_label.config(text=f"Capture failed: {error}", foreground="red")
        self.monitor_btn.config(text="Start Monitoring")
    
    def extract_text(self, img):
        """Recognize the configured character name without accepting overlay text."""
        img_np = np.array(img)
        gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)

        config = (
            "--psm 7 --oem 3 "
            "-c tessedit_char_whitelist="
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
        )
        scales = [4, 8]
        adaptive = ocr_scale_for_height(gray.shape[0])
        if adaptive not in scales:
            scales.append(adaptive)
        for scale in scales:
            enlarged = cv2.resize(
                gray,
                None,
                fx=scale,
                fy=scale,
                interpolation=cv2.INTER_CUBIC,
            )
            text = pytesseract.image_to_string(enlarged, config=config)
            character_name = normalize_character_ocr(text)
            if character_name:
                return character_name
        return None
    
    def detect_announcement(self, img):
        """Detect a wrapped gold boss banner and OCR its text."""
        return self.parse_announcement(self.extract_announcement_text(img) or "")

    def extract_announcement_text(self, img):
        """OCR the gold announcement region once for all announcement types."""
        img_np = np.array(img)
        img_hsv = cv2.cvtColor(img_np, cv2.COLOR_RGB2HSV)

        lower_gold = np.array([8, 45, 75])
        upper_gold = np.array([40, 255, 255])
        mask = cv2.inRange(img_hsv, lower_gold, upper_gold)
        min_pixels = min_mask_pixels(mask.shape)
        if cv2.countNonZero(mask) < min_pixels:
            return None

        text_mask = cv2.inRange(
            img_hsv,
            np.array([18, 180, 150]),
            np.array([36, 255, 255]),
        )
        if cv2.countNonZero(text_mask) >= min_pixels:
            mask = text_mask

        scale = ocr_scale_for_height(mask.shape[0], target_height=1215, low=3, high=4)
        enlarged = cv2.resize(
            mask,
            None,
            fx=scale,
            fy=scale,
            interpolation=cv2.INTER_CUBIC,
        )
        text = pytesseract.image_to_string(enlarged, config="--psm 6 --oem 3")

        if not text.strip():
            return None

        return text
    
    def parse_announcement(self, text):
        """Identify a boss and map mode from wrapped announcement text."""
        text_clean = re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
        compact_text = text_clean.replace(" ", "")

        for boss in self.bosses:
            compact_boss = re.sub(r"[^a-z0-9]+", "", boss.casefold())
            if compact_boss in compact_text:
                map_type = (
                    "pk"
                    if re.search(r"\bpk\b|\bp[\s-]*v[\s-]*p\b", text_clean)
                    else "normal"
                )
                return (boss, map_type)

        return None

    def log_woe_event(self, guild, castle, _location):
        castle = normalize_woe_castle_name(castle)
        if not castle or not isinstance(guild, str) or not guild.strip():
            return

        guild = guild.strip()
        guild_label = self.woe_castles.get(castle)
        if guild_label is None:
            return

        owners = getattr(self, "woe_owners", None)
        if owners is None:
            owners = self.woe_owners = {}
        previous_owner = owners.get(castle)
        if previous_owner is not None and (
            re.sub(r"\s+", " ", previous_owner).casefold()
            == re.sub(r"\s+", " ", guild).casefold()
        ):
            return

        owners[castle] = guild
        now = datetime.now()
        guild_label.configure(text=guild, foreground="#f2f5f7")
        self.woe_status.configure(
            text=f"{castle} held by {guild} · Updated {now:%H:%M:%S}",
            foreground="green",
        )
        if (
            previous_owner is not None
            and getattr(self, "settings", {}).get("castle_discord_enabled")
        ):
            try:
                payloads = build_castle_change_payloads(
                    castle,
                    guild,
                    previous_owner,
                    [
                        (castle_name, owners.get(castle_name))
                        for castle_name in WOE_CASTLE_NAMES
                    ],
                )
            except WebhookError as error:
                self._discord_delivery_result("castle", False, str(error))
            else:
                self._queue_discord_notification(payloads, "castle")
    
    def log_boss_kill(self, boss_name, map_type):
        """Log a boss kill"""
        if map_type not in RESPAWN_TIMES:
            raise ValueError(f"Unsupported map type: {map_type}")
        now = datetime.now()
        detection_key = (boss_name, map_type)
        if (
            self.last_detected_timer == detection_key
            and self.last_detection_time
            and (now - self.last_detection_time).total_seconds() < 10
        ):
            self.last_detection_time = now
            return

        self.last_detected_timer = detection_key
        self.last_detection_time = now

        record = make_kill_record(now, map_type)
        self.kill_log.setdefault(boss_name, {})[map_type] = record
        self.save_kill_log()
        if not getattr(self, "_closing", False):
            self.root.after(0, self.refresh_respawn_queue)
            if getattr(self, "settings", {}).get("boss_discord_enabled"):
                detected_at, respawn_at, respawn_minutes = parse_kill_record(
                    record,
                    map_type,
                )
                try:
                    payloads = build_boss_payloads(
                        boss_name,
                        map_type,
                        detected_at,
                        respawn_minutes,
                        respawn_at,
                        build_respawn_queue(self.kill_log, self.bosses),
                    )
                except WebhookError as error:
                    self._discord_delivery_result("boss", False, str(error))
                else:
                    self._queue_discord_notification(payloads, "boss")

    def refresh_respawn_queue(self):
        """Render recorded timers in ready-first, earliest-respawn order."""
        entries = build_respawn_queue(self.kill_log, self.bosses)
        visible_keys = set()
        for index, entry in enumerate(entries):
            key = (entry["boss"], entry["map_type"])
            visible_keys.add(key)
            values = (
                entry["order"],
                entry["boss"],
                entry["mode"],
                entry["respawn"],
                entry["remaining"],
            )
            item_id = self.tree_items.get(key)
            if item_id is None:
                item_id = self.tree.insert("", index, values=values)
                self.tree_items[key] = item_id
            else:
                self.tree.item(item_id, values=values)
            self.tree.move(item_id, "", index)

        for key in list(self.tree_items):
            if key not in visible_keys:
                self.tree.delete(self.tree_items.pop(key))

        ready_count = sum(entry["ready"] for entry in entries)
        if entries:
            self.queue_status.configure(
                text=f"{ready_count} ready | {len(entries) - ready_count} upcoming"
            )
        else:
            self.queue_status.configure(text="No recorded respawns")

    def update_timers(self):
        """Update all timers every second"""
        self.refresh_respawn_queue()
        
        self.root.after(1000, self.update_timers)


if __name__ == "__main__":
    root = tk.Tk()
    try:
        app = BossRespawnTimer(root)
    except RuntimeError as error:
        messagebox.showerror("Unable to load kill history", str(error))
        root.destroy()
    else:
        root.mainloop()
