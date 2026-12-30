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
from ocr_diagnostics import OcrDiagnostics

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
CASTLE_OWNERS_FILE = os.path.join(DATA_DIR, "castle_owners.json")
MONITORING_STATE_FILE = os.path.join(DATA_DIR, "monitoring_state.json")
OCR_DIAGNOSTICS_DIR = os.path.join(DATA_DIR, "diagnostics")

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
        time_left_text = "0 hr 0 min"
    else:
        remaining_minutes = math.ceil(remaining_seconds / 60)
        hours, minutes = divmod(remaining_minutes, 60)
        time_left_text = f"{hours} hr {minutes} min"
    if respawn_time.tzinfo is not None:
        respawn_time = respawn_time.astimezone()
    return respawn_time.strftime("%H:%M"), time_left_text


def _as_local_datetime(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("Monitoring timestamps must be ISO-formatted datetimes.")
    return value.astimezone()


def local_utc_offset_label(value=None):
    local_time = (
        datetime.now().astimezone()
        if value is None
        else _as_local_datetime(value)
    )
    offset = local_time.utcoffset() or timedelta(0)
    offset_minutes = int(offset.total_seconds() // 60)
    sign = "+" if offset_minutes >= 0 else "-"
    hours, minutes = divmod(abs(offset_minutes), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def format_monitoring_gap(start, end):
    start_local = _as_local_datetime(start)
    end_local = _as_local_datetime(end)
    elapsed_seconds = end_local.timestamp() - start_local.timestamp()
    if elapsed_seconds <= 0:
        return ""

    elapsed_minutes = math.ceil(elapsed_seconds / 60)
    hours, minutes = divmod(elapsed_minutes, 60)
    start_text = (
        f"{start_local:%Y-%m-%d %H:%M} {local_utc_offset_label(start_local)}"
    )
    end_text = f"{end_local:%Y-%m-%d %H:%M} {local_utc_offset_label(end_local)}"
    return (
        f"Missed announcements while monitoring was stopped: {start_text} "
        f"to {end_text} ({hours} hr {minutes} min)."
    )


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


def announcement_ocr_crop_bounds(width, height):
    """Keep side HUD text out of OCR for wide, full-window announcement crops."""
    if width >= 1200:
        return (round(width * 0.25), 0, round(width * 0.75), height)
    return (0, 0, width, height)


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


def ui_resize_scale(base_width, base_height, width, height):
    """Scale content down with the window while keeping text usable."""
    return max(
        0.7,
        min(
            1.0,
            width / max(1, base_width),
            height / max(1, base_height),
        ),
    )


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


def fit_window_to_screen(
    screen_width,
    screen_height,
    dpi_scale=1.0,
    margin=32,
    minimum_height=360,
):
    """Window size (physical px) covering ~10% of the screen, never below a
    minimum and never larger than the screen."""
    dpi_scale = dpi_scale if dpi_scale and dpi_scale > 0 else 1.0
    logical_w = screen_width / dpi_scale
    logical_h = screen_height / dpi_scale
    area = TARGET_WINDOW_AREA_FRACTION * logical_w * logical_h
    width = (area * 0.9) ** 0.5
    height = area / width
    width = max(MIN_WINDOW_SIZE[0], width)
    height = max(minimum_height, height)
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
        self.root.title("MaqTools-RO Beta 1.1")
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
        self.ocr_status_var = tk.StringVar(
            value="Select a Ragnarok client to begin."
        )
        self._closing = False
        self._boss_fit_pending = False
        dpi_scale = self.root.winfo_fpixels("1i") / 96
        self.dpi_scale = dpi_scale
        base_dpi = self.root.winfo_fpixels("1i")
        self.ui_scale = ui_scale_for_screen(
            self.root.winfo_screenwidth(),
            self.root.winfo_screenheight(),
            dpi_scale,
        )
        # Tk point sizes follow tk scaling, so this scales every font at once.
        self.root.tk.call("tk", "scaling", base_dpi / 72 * self.ui_scale)
        self.base_tk_scaling = base_dpi / 72 * self.ui_scale
        px = dpi_scale * self.ui_scale
        minimum_height = min(
            360,
            max(
                1,
                self.root.winfo_screenheight() / dpi_scale - 48,
            ),
        )
        width, height = fit_window_to_screen(
            self.root.winfo_screenwidth(),
            self.root.winfo_screenheight(),
            dpi_scale,
            minimum_height=minimum_height,
        )
        width = max(
            width,
            min(680, max(320, self.root.winfo_screenwidth() - round(32 * dpi_scale))),
        )
        self.root.geometry(f"{width}x{height}")
        self.base_window_size = (width, height)
        self.resize_scale = 1.0
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        minimum_width = min(
            round(max(MIN_WINDOW_SIZE[0], 320) * dpi_scale),
            max(1, screen_width - round(32 * dpi_scale)),
        )
        minimum_height = min(
            round(minimum_height * dpi_scale),
            max(1, screen_height - round(32 * dpi_scale)),
        )
        self.root.minsize(
            minimum_width,
            minimum_height,
        )
        self.root.resizable(True, True)
        self.root.attributes("-topmost", bool(self.settings.get("always_on_top")))
        self.row_height = max(12, round(20 * px))
        self.base_row_height = self.row_height
        self.queue_fit_row_height = None
        
        self.bosses = []
        self.kill_log = {}
        self.kill_log_lock = threading.Lock()
        self.selected_window = None
        self.window_name = None
        self.monitoring = False
        self.monitor_state_lock = threading.Lock()
        self.last_monitoring_stopped_at = None
        self.monitoring_gap_message = ""
        self.monitor_state_last_saved = 0.0
        self.last_detected_timer = None
        self.last_detection_time = None
        self.woe_castles = {}
        self.woe_owners = {}
        self.detected_character = None
        self.manual_boss_var = None
        self.manual_map_var = None
        self.manual_kill_time_var = None
        self.manual_castle_var = None
        self.manual_guild_var = None
        self.ocr_diagnostics = OcrDiagnostics(
            OCR_DIAGNOSTICS_DIR,
            max_images=300,
            max_age_days=7,
        )
        self._latest_announcement_diagnostic = None
        
        self._load_monitoring_state()
        self.load_data()
        self.create_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.close_application)
        self._schedule_boss_fit()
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
        self.load_castle_owners()
    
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

    def _load_monitoring_state(self):
        try:
            with open(MONITORING_STATE_FILE, "r", encoding="utf-8") as file:
                state = json.load(file)
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError, ValueError) as error:
            raise RuntimeError(
                f"Cannot load monitoring history from {MONITORING_STATE_FILE}: {error}"
            ) from error
        if not isinstance(state, dict) or not isinstance(
            state.get("active", False),
            bool,
        ):
            raise RuntimeError(
                f"Monitoring history in {MONITORING_STATE_FILE} is invalid."
            )

        def parse_timestamp(field):
            value = state.get(field)
            if value is None:
                return None
            try:
                return _as_local_datetime(value)
            except (TypeError, ValueError) as error:
                raise RuntimeError(
                    f"Monitoring history in {MONITORING_STATE_FILE} is invalid."
                ) from error

        last_heartbeat = parse_timestamp("last_heartbeat")
        stopped_at = parse_timestamp("stopped_at")
        if state.get("active"):
            stopped_at = last_heartbeat or stopped_at or datetime.now().astimezone()
            self.last_monitoring_stopped_at = stopped_at
            self._save_monitoring_state(False, stopped_at)
        else:
            self.last_monitoring_stopped_at = stopped_at
        if self.last_monitoring_stopped_at is not None:
            self.monitoring_gap_message = format_monitoring_gap(
                self.last_monitoring_stopped_at,
                datetime.now().astimezone(),
            )

    def _save_monitoring_state(self, active, timestamp, stopped_at=None):
        timestamp = _as_local_datetime(timestamp)
        if active and stopped_at is None:
            stopped_at = self.last_monitoring_stopped_at
        if not active:
            stopped_at = timestamp
        state = {
            "active": bool(active),
            "last_heartbeat": timestamp.isoformat(),
            "stopped_at": (
                _as_local_datetime(stopped_at).isoformat()
                if stopped_at is not None
                else None
            ),
        }
        directory = os.path.dirname(MONITORING_STATE_FILE) or DATA_DIR
        os.makedirs(directory, exist_ok=True)
        temporary_path = None
        with self.monitor_state_lock:
            if active and not self.monitoring:
                return
            try:
                with tempfile.NamedTemporaryFile(
                    "w",
                    encoding="utf-8",
                    dir=directory,
                    prefix=".monitoring_state.",
                    suffix=".tmp",
                    delete=False,
                ) as temporary_file:
                    temporary_path = temporary_file.name
                    json.dump(state, temporary_file, indent=2)
                os.replace(temporary_path, MONITORING_STATE_FILE)
                temporary_path = None
            finally:
                if temporary_path and os.path.exists(temporary_path):
                    os.remove(temporary_path)

    def load_castle_owners(self):
        if not os.path.exists(CASTLE_OWNERS_FILE):
            self.woe_owners = {}
            return
        try:
            with open(CASTLE_OWNERS_FILE, "r", encoding="utf-8") as file:
                data = json.load(file)
        except (OSError, json.JSONDecodeError, ValueError) as error:
            raise RuntimeError(
                f"Cannot load castle ownership from {CASTLE_OWNERS_FILE}: {error}"
            ) from error
        if not isinstance(data, dict):
            raise RuntimeError(
                f"Castle ownership in {CASTLE_OWNERS_FILE} must be a JSON object."
            )

        owners = {}
        for castle_name, guild in data.items():
            castle = normalize_woe_castle_name(castle_name)
            if (
                castle not in WOE_CASTLE_NAMES
                or not isinstance(guild, str)
                or not guild.strip()
            ):
                raise RuntimeError(
                    f"Invalid castle ownership record in {CASTLE_OWNERS_FILE}."
                )
            owners[castle] = guild.strip()
        self.woe_owners = owners

    def save_castle_owners(self, owners):
        normalized = {}
        for castle_name, guild in owners.items():
            castle = normalize_woe_castle_name(castle_name)
            if (
                castle not in WOE_CASTLE_NAMES
                or not isinstance(guild, str)
                or not guild.strip()
            ):
                raise ValueError("Castle owner records must use a known castle and guild.")
            normalized[castle] = guild.strip()

        directory = os.path.dirname(CASTLE_OWNERS_FILE) or DATA_DIR
        os.makedirs(directory, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=directory,
                prefix=".castle_owners.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                temporary_path = temporary_file.name
                json.dump(normalized, temporary_file, indent=2)
            os.replace(temporary_path, CASTLE_OWNERS_FILE)
            temporary_path = None
        finally:
            if temporary_path and os.path.exists(temporary_path):
                os.remove(temporary_path)
    
    def create_ui(self):
        """Create user interface"""
        style = ttk.Style(self.root)
        style.configure("TLabel", font=("Arial", 8))
        style.configure("TLabelframe.Label", font=("Arial", 8, "bold"))
        style.configure("TButton", font=("Arial", 8))
        style.configure("Treeview", font=("Arial", 8), rowheight=self.row_height)
        style.configure("Treeview.Heading", font=("Arial", 8, "bold"), padding=(3, 1))

        toolbar = ttk.Frame(self.root)
        toolbar.pack(side=tk.TOP, fill=tk.X)
        self.pin_var = tk.BooleanVar(value=bool(self.settings.get("always_on_top")))
        ttk.Checkbutton(
            toolbar,
            text="Always on top",
            variable=self.pin_var,
            command=self.toggle_always_on_top,
        ).pack(side=tk.RIGHT, padx=6)
        self.discord_settings_button = ttk.Button(
            toolbar,
            text="Discord settings",
            command=self.open_discord_settings,
        )
        self.discord_settings_button.pack(side=tk.RIGHT, padx=3)
        self.discord_status_label = ttk.Label(
            toolbar,
            textvariable=self.discord_status_var,
            anchor=tk.W,
            font=("Arial", 7),
            foreground=self.discord_status_color,
        )
        self.discord_status_label.pack(
            side=tk.LEFT,
            fill=tk.X,
            expand=True,
            padx=6,
        )

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        self.boss_tab = ttk.Frame(self.notebook)
        self.woe_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.boss_tab, text="Boss Timers")
        self.notebook.add(self.woe_tab, text="WoE Castles")

        boss_scroll_frame = ttk.Frame(self.boss_tab)
        boss_scroll_frame.pack(fill=tk.BOTH, expand=True)
        self.boss_canvas = tk.Canvas(
            boss_scroll_frame,
            highlightthickness=0,
            borderwidth=0,
        )
        self.boss_scrollbar = ttk.Scrollbar(
            boss_scroll_frame,
            orient=tk.VERTICAL,
            command=self.boss_canvas.yview,
        )
        self.boss_canvas.configure(yscrollcommand=self.boss_scrollbar.set)
        self.boss_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.boss_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.boss_content = ttk.Frame(self.boss_canvas)
        self.boss_content_window = self.boss_canvas.create_window(
            (0, 0),
            window=self.boss_content,
            anchor=tk.NW,
        )

        def update_boss_scroll_region(_event):
            self.boss_canvas.configure(
                scrollregion=self.boss_canvas.bbox("all")
            )
            self.root.after_idle(self._update_boss_scrollbar)

        def update_boss_content_width(event):
            self.boss_canvas.itemconfigure(
                self.boss_content_window,
                width=event.width,
            )
            self._schedule_boss_fit()

        self.boss_content.bind("<Configure>", update_boss_scroll_region)
        self.boss_canvas.bind("<Configure>", update_boss_content_width)

        controls_frame = ttk.Frame(self.boss_content, padding=(5, 3))
        controls_frame.pack(side=tk.TOP, fill=tk.X)
        client_row = ttk.Frame(controls_frame)
        client_row.pack(side=tk.TOP, fill=tk.X)
        self.select_button = ttk.Button(
            client_row,
            text="Select Client",
            command=self.select_window,
            width=12,
        )
        self.select_button.pack(side=tk.LEFT, padx=3)
        self.window_label = ttk.Label(
            client_row,
            text="No window selected",
            foreground="red",
            font=("Arial", 8, "bold"),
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

        monitor_row = ttk.Frame(controls_frame)
        monitor_row.pack(side=tk.TOP, fill=tk.X, pady=(2, 0))
        self.monitor_btn = ttk.Button(
            monitor_row,
            text="Start Monitoring",
            command=self.toggle_monitoring,
            width=14,
            state=tk.DISABLED,
        )
        self.monitor_btn.pack(side=tk.LEFT, padx=3)
        self.monitoring_label = ttk.Label(
            monitor_row,
            text="Stopped",
            foreground="red",
            font=("Arial", 8, "bold"),
            justify=tk.LEFT,
            anchor=tk.W,
        )
        self.monitoring_label.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        self.monitor_gap_label = ttk.Label(
            controls_frame,
            text=self.monitoring_gap_message,
            foreground="#8a5a00",
            font=("Arial", 7),
            wraplength=max(120, self.root.winfo_width() - 24),
            justify=tk.LEFT,
        )
        if self.monitoring_gap_message:
            self._set_monitoring_gap_message(self.monitoring_gap_message)

        status_frame = ttk.Frame(self.boss_content, padding=(7, 1))
        status_frame.pack(side=tk.TOP, fill=tk.X)
        self.character_title_label = ttk.Label(
            status_frame,
            text="Character:",
            font=("Arial", 8),
        )
        self.character_title_label.grid(
            row=0,
            column=0,
            sticky=tk.W,
            padx=(0, 3),
        )
        self.char_label = ttk.Label(
            status_frame,
            text="Not detected",
            foreground="orange",
            font=("Arial", 8, "bold"),
        )
        self.char_label.grid(row=0, column=1, sticky=tk.W, padx=(0, 8))
        self.announcement_title_label = ttk.Label(
            status_frame,
            text="Announce:",
            font=("Arial", 8),
        )
        self.announcement_title_label.grid(
            row=0,
            column=2,
            sticky=tk.W,
            padx=(0, 3),
        )
        self.announce_label = ttk.Label(
            status_frame,
            text="Waiting...",
            foreground="orange",
            font=("Arial", 8, "bold"),
        )
        self.announce_label.grid(row=0, column=3, sticky=tk.W)
        status_frame.columnconfigure(1, weight=1)
        status_frame.columnconfigure(3, weight=3)
        self.ocr_status_label = ttk.Label(
            self.boss_content,
            textvariable=self.ocr_status_var,
            font=("Arial", 7),
            wraplength=max(150, self.root.winfo_width() - 24),
            justify=tk.LEFT,
        )
        self.ocr_status_label.pack(
            side=tk.TOP,
            fill=tk.X,
            padx=7,
            pady=(1, 2),
        )

        manual_frame = ttk.LabelFrame(
            self.boss_content,
            text="Record or correct a boss kill (manual only)",
            padding=3,
        )
        manual_frame.pack(side=tk.TOP, fill=tk.X, padx=5, pady=2)
        manual_boss_row = ttk.Frame(manual_frame)
        manual_boss_row.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(manual_boss_row, text="Boss").pack(
            side=tk.LEFT,
            padx=(2, 3),
        )
        self.manual_boss_var = tk.StringVar(
            value=self.bosses[0] if self.bosses else ""
        )
        ttk.Combobox(
            manual_boss_row,
            textvariable=self.manual_boss_var,
            values=self.bosses,
            state="readonly",
            width=16,
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Label(manual_boss_row, text="Map").pack(
            side=tk.LEFT,
            padx=(2, 3),
        )
        self.manual_map_var = tk.StringVar(value="Normal")
        ttk.Combobox(
            manual_boss_row,
            textvariable=self.manual_map_var,
            values=("Normal", "PK"),
            state="readonly",
            width=6,
        ).pack(side=tk.LEFT, padx=(0, 4))
        manual_time_row = ttk.Frame(manual_frame)
        manual_time_row.pack(side=tk.TOP, fill=tk.X, pady=(2, 0))
        ttk.Label(
            manual_time_row,
            text="Local kill time",
        ).pack(side=tk.LEFT, padx=(2, 4))
        self.manual_kill_time_var = tk.StringVar(
            value=datetime.now().strftime("%Y-%m-%d %H:%M")
        )
        ttk.Entry(
            manual_time_row,
            textvariable=self.manual_kill_time_var,
            width=17,
        ).pack(side=tk.LEFT, padx=(0, 6))
        self.manual_boss_save_button = ttk.Button(
            manual_time_row,
            text="Save correction",
            command=self.add_manual_boss_kill,
        )
        self.manual_boss_save_button.pack(side=tk.LEFT, padx=3)

        table_frame = ttk.LabelFrame(
            self.boss_content,
            text="Respawn queue",
            padding=3,
        )
        table_frame.pack(fill=tk.X, padx=5, pady=2)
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
            height=2,
        )
        self.tree.tag_configure(
            "ready_section",
            background="#e8f4e8",
            foreground="#245c2a",
            font=("Arial", 8, "bold"),
        )
        self.tree.tag_configure(
            "waiting_section",
            background="#e8eef5",
            foreground="#354c65",
            font=("Arial", 8, "bold"),
        )
        self.tree.heading("#0", text="")
        self.tree.heading("Order", text="Order")
        self.tree.heading("Boss", text="Boss")
        self.tree.heading("Mode", text="Mode")
        self.tree.heading(
            "Respawn",
            text=f"Respawn local\n{local_utc_offset_label()}",
        )
        self.tree.heading("Remaining", text="Remaining")
        self.tree.column("#0", width=0, stretch=False)
        self.tree.column("Order", width=44, minwidth=28, anchor=tk.CENTER, stretch=False)
        self.tree.column("Boss", width=84, minwidth=46, anchor=tk.W, stretch=True)
        self.tree.column("Mode", width=40, minwidth=30, anchor=tk.CENTER, stretch=False)
        self.tree.column("Respawn", width=82, minwidth=65, anchor=tk.CENTER, stretch=False)
        self.tree.column("Remaining", width=90, minwidth=45, anchor=tk.CENTER, stretch=True)
        self.tree.pack(fill=tk.X)

        self.tree_items = {}
        self.section_item_ids = {}

        woe_frame = ttk.Frame(self.woe_tab, padding=6)
        woe_frame.pack(fill=tk.BOTH, expand=True)
        woe_header = ttk.Frame(woe_frame)
        woe_header.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(
            woe_header,
            text="WOE CASTLES (10 open)",
            font=("Segoe UI", 10, "bold"),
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
        if self.woe_owners:
            self.woe_status.configure(
                text=f"Loaded {len(self.woe_owners)} saved castle owners",
                foreground="#666666",
            )
        castle_manual_frame = ttk.LabelFrame(
            woe_frame,
            text="Correct castle owner (manual only)",
            padding=3,
        )
        castle_manual_frame.pack(fill=tk.X, pady=(0, 4))
        castle_row = ttk.Frame(castle_manual_frame)
        castle_row.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(castle_row, text="Castle").pack(
            side=tk.LEFT,
            padx=(2, 3),
        )
        self.manual_castle_var = tk.StringVar(
            value=WOE_CASTLE_NAMES[0] if WOE_CASTLE_NAMES else ""
        )
        ttk.Combobox(
            castle_row,
            textvariable=self.manual_castle_var,
            values=WOE_CASTLE_NAMES,
            state="readonly",
            width=18,
        ).pack(side=tk.LEFT, padx=(0, 4))
        guild_row = ttk.Frame(castle_manual_frame)
        guild_row.pack(side=tk.TOP, fill=tk.X, pady=(2, 0))
        ttk.Label(guild_row, text="Guild").pack(
            side=tk.LEFT,
            padx=(2, 3),
        )
        self.manual_guild_var = tk.StringVar(value="")
        ttk.Entry(
            guild_row,
            textvariable=self.manual_guild_var,
            width=18,
        ).pack(side=tk.LEFT, padx=(0, 4))
        self.manual_castle_save_button = ttk.Button(
            guild_row,
            text="Save correction",
            command=self.correct_manual_castle_owner,
        )
        self.manual_castle_save_button.pack(side=tk.LEFT, padx=3)
        cards_frame = ttk.Frame(woe_frame)
        cards_frame.pack(fill=tk.BOTH, expand=True)
        woe_canvas = tk.Canvas(cards_frame, highlightthickness=0)
        self.woe_canvas = woe_canvas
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
        self.woe_realm_frames = []
        self.woe_grid_columns = 0

        def update_scroll_region(_event):
            woe_canvas.configure(scrollregion=woe_canvas.bbox("all"))

        def update_grid_width(event):
            woe_canvas.itemconfigure(woe_grid_window, width=event.width)
            columns = max(
                1,
                min(len(self.woe_realm_frames), event.width // 220),
            )
            if columns == self.woe_grid_columns:
                return
            previous_columns = self.woe_grid_columns
            self.woe_grid_columns = columns
            for frame in self.woe_realm_frames:
                frame.grid_forget()
            for column in range(max(previous_columns, columns)):
                woe_grid.columnconfigure(
                    column,
                    weight=1 if column < columns else 0,
                    uniform="realm" if column < columns else "",
                )
            for index, frame in enumerate(self.woe_realm_frames):
                frame.grid(
                    row=index // columns,
                    column=index % columns,
                    sticky=tk.NSEW,
                    padx=4,
                    pady=2,
                )

        woe_grid.bind("<Configure>", update_scroll_region)
        woe_canvas.bind("<Configure>", update_grid_width)
        for realm, castles in WOE_CASTLE_GROUPS:
            realm_frame = ttk.LabelFrame(
                woe_grid,
                text=realm,
                padding=6,
            )
            self.woe_realm_frames.append(realm_frame)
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
                guild = self.woe_owners.get(castle)
                guild_label = tk.Label(
                    card,
                    text=guild or "Awaiting",
                    background="#17212b",
                    foreground="#f2f5f7" if guild else "#b8c2ca",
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
        if self.monitoring:
            stopped_at = datetime.now().astimezone()
            self.monitoring = False
            self.last_monitoring_stopped_at = stopped_at
            try:
                self._save_monitoring_state(False, stopped_at)
            except OSError as error:
                messagebox.showwarning(
                    "Monitoring history not saved",
                    f"The app will close, but the monitoring pause could not be saved: {error}",
                )
        self.monitoring = False
        with self.discord_worker_lock:
            if self.discord_worker is not None:
                self.discord_worker.close()
        self.root.destroy()

    def _resize_ui_to_window(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        self._schedule_boss_fit()
        width = max(1, self.root.winfo_width())
        height = max(1, self.root.winfo_height())
        base_width, base_height = self.base_window_size
        resize_scale = ui_resize_scale(
            base_width,
            base_height,
            width,
            height,
        )
        if abs(resize_scale - self.resize_scale) >= 0.02:
            self.resize_scale = resize_scale
            self.root.tk.call(
                "tk",
                "scaling",
                self.base_tk_scaling * self.resize_scale,
            )
            self.row_height = max(
                10,
                round(self.base_row_height * self.resize_scale),
            )
            if self.queue_fit_row_height is not None:
                self.row_height = min(
                    self.row_height,
                    self.queue_fit_row_height,
                )
            style = ttk.Style(self.root)
            style.configure("Treeview", rowheight=self.row_height)
            self.tree.tag_configure(
                "ready_section",
                font=("Arial", max(7, round(8 * self.resize_scale)), "bold"),
            )
            self.tree.tag_configure(
                "waiting_section",
                font=("Arial", max(7, round(8 * self.resize_scale)), "bold"),
            )
        label_width = max(
            90,
            width - self.select_button.winfo_width() - 48,
        )
        self.window_label.configure(wraplength=label_width)
        self.monitoring_label.configure(
            wraplength=max(100, width - self.monitor_btn.winfo_width() - 40)
        )
        self.monitor_gap_label.configure(
            wraplength=max(120, width - 24)
        )
        self.char_label.configure(
            wraplength=max(60, (width - 150) // 3)
        )
        self.announce_label.configure(
            wraplength=max(90, (width - 150) * 2 // 3)
        )
        self.ocr_status_label.configure(
            wraplength=max(120, width - 24)
        )
        if self.discord_status_label is not None:
            self.discord_status_label.configure(
                wraplength=max(100, width - 150)
            )
        self.woe_status.configure(
            wraplength=max(120, self.woe_tab.winfo_width() - 24)
        )
        realm_width = max(
            180,
            self.woe_canvas.winfo_width() // max(1, self.woe_grid_columns),
        )
        for guild_label in self.woe_castles.values():
            guild_label.configure(
                wraplength=max(70, (realm_width - 36) // 2)
            )

        tree_width = max(200, self.tree.winfo_width() - 2)
        order_width = max(28, int(tree_width * 0.14))
        boss_width = max(46, int(tree_width * 0.27))
        mode_width = max(30, int(tree_width * 0.13))
        respawn_width = max(65, int(tree_width * 0.27))
        remaining_width = max(
            45,
            tree_width - order_width - boss_width - mode_width - respawn_width,
        )
        self.tree.column("Order", width=order_width)
        self.tree.column("Boss", width=boss_width)
        self.tree.column("Mode", width=mode_width)
        self.tree.column("Respawn", width=respawn_width)
        self.tree.column("Remaining", width=remaining_width)

    def _schedule_boss_fit(self, delay=50):
        if self._closing or self._boss_fit_pending:
            return
        self._boss_fit_pending = True
        self.root.after(delay, self._run_boss_fit)

    def _run_boss_fit(self):
        self._boss_fit_pending = False
        self._fit_boss_content()

    def _fit_boss_content(self):
        if not self.root.winfo_exists():
            return
        canvas_height = self.boss_canvas.winfo_height()
        if canvas_height <= 1:
            self._schedule_boss_fit(100)
            return
        content_height = self.boss_content.winfo_reqheight()
        root_height = self.root.winfo_height()
        screen_height = self.root.winfo_screenheight()
        margin = round(48 * self.dpi_scale)
        minimum_height = self.root.minsize()[1]
        top = max(0, self.root.winfo_rooty())
        safe_bottom = screen_height - margin
        if top + root_height > safe_bottom and root_height <= safe_bottom:
            target_top = max(0, safe_bottom - root_height)
            target_y = self.root.winfo_y() + target_top - top
            self.root.geometry(
                f"{self.root.winfo_width()}x{root_height}"
                f"+{self.root.winfo_x()}+{target_y}"
            )
            self._schedule_boss_fit(150)
            return
        maximum_height = max(
            minimum_height,
            safe_bottom - top,
        )
        maximum_canvas_height = canvas_height + max(
            0,
            maximum_height - root_height,
        )
        height_shortfall = content_height - maximum_canvas_height
        if height_shortfall > 0 and self.row_height > 10:
            row_count = max(1, int(self.tree.cget("height")))
            reduction = math.ceil(height_shortfall / row_count)
            self.queue_fit_row_height = max(10, self.row_height - reduction)
            if self.queue_fit_row_height < self.row_height:
                self.row_height = self.queue_fit_row_height
                ttk.Style(self.root).configure(
                    "Treeview",
                    rowheight=self.row_height,
                )
                self._schedule_boss_fit()
                return
        new_height = max(
            minimum_height,
            min(
                maximum_height,
                root_height + content_height - canvas_height,
            ),
        )
        if abs(new_height - root_height) > 2:
            self.root.geometry(
                f"{self.root.winfo_width()}x{new_height}"
            )
            self._schedule_boss_fit(150)
            return

        self.boss_canvas.itemconfigure(
            self.boss_content_window,
            height=content_height,
        )
        self.root.after_idle(self._update_boss_scrollbar)
    
    def _update_boss_scrollbar(self):
        bounds = self.boss_canvas.bbox("all")
        if not bounds:
            return
        content_height = bounds[3] - bounds[1]
        if content_height > self.boss_canvas.winfo_height() + 1:
            if not self.boss_scrollbar.winfo_manager():
                self.boss_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        else:
            self.boss_scrollbar.pack_forget()

    def _set_monitoring_gap_message(self, message):
        self.monitoring_gap_message = message
        if message:
            if not self.monitor_gap_label.winfo_manager():
                self.monitor_gap_label.pack(
                    side=tk.TOP,
                    fill=tk.X,
                    anchor=tk.W,
                    padx=4,
                    pady=(1, 0),
                )
            self.monitor_gap_label.configure(
                text=message,
                foreground="#8a5a00",
            )
        else:
            self.monitor_gap_label.pack_forget()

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

        if not self.monitoring:
            started_at = datetime.now().astimezone()
            gap_message = ""
            if self.last_monitoring_stopped_at is not None:
                gap_message = format_monitoring_gap(
                    self.last_monitoring_stopped_at,
                    started_at,
                )
            self._set_monitoring_gap_message(gap_message)
            self.monitoring = True
            try:
                self._save_monitoring_state(True, started_at)
            except OSError as error:
                self.monitoring = False
                messagebox.showerror(
                    "Monitoring history unavailable",
                    f"Monitoring did not start because its pause history could not be saved: {error}",
                )
                return
            self.monitor_state_last_saved = time.monotonic()
            self.monitoring_label.config(text="Running", foreground="green")
            self.monitor_btn.config(text="Stop Monitoring")
            monitor_thread = threading.Thread(target=self.monitor_screen, daemon=True)
            monitor_thread.start()
        else:
            stopped_at = datetime.now().astimezone()
            self.monitoring = False
            self.last_monitoring_stopped_at = stopped_at
            try:
                self._save_monitoring_state(False, stopped_at)
            except OSError as error:
                messagebox.showwarning(
                    "Monitoring history not saved",
                    f"Monitoring stopped, but its pause time could not be saved: {error}",
                )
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
                if time.monotonic() - self.monitor_state_last_saved >= 30:
                    self._save_monitoring_state(
                        True,
                        datetime.now().astimezone(),
                    )
                    self.monitor_state_last_saved = time.monotonic()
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
                char_diagnostic_context = {
                    "target_pid": window["pid"],
                    "target_hwnd": f"0x{window['hwnd']:X}",
                    "roi_name": "character",
                    "client_relative_bounds": char_region,
                    "coordinate_space": "window-relative logical pixels",
                }
                announce_diagnostic_context = {
                    "target_pid": window["pid"],
                    "target_hwnd": f"0x{window['hwnd']:X}",
                    "roi_name": "announcement",
                    "client_relative_bounds": announce_region,
                    "coordinate_space": "window-relative logical pixels",
                }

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

                char_name = self.extract_text(
                    char_img,
                    diagnostic_context=char_diagnostic_context,
                )
                if char_name and len(char_name) > 1:
                    self.detected_character = char_name
                    self.root.after(
                        0,
                        lambda n=char_name: self.char_label.config(text=n, foreground="green"),
                    )

                announcement_text = self.extract_announcement_text(
                    announce_img,
                    diagnostic_context=announce_diagnostic_context,
                )
                boss_infos = self.parse_announcements(announcement_text or "")
                announcement_diagnostic = self._latest_announcement_diagnostic
                self._latest_announcement_diagnostic = None
                if announcement_diagnostic is not None:
                    self.ocr_diagnostics.set_decision(
                        announcement_diagnostic,
                        accepted=bool(boss_infos),
                        recognized=(
                            [
                                {"boss": boss_name, "map_type": map_type}
                                for boss_name, map_type in boss_infos
                            ]
                            if boss_infos
                            else None
                        ),
                        decision_reason=(
                            "one or more known bosses and explicit map modes matched"
                            if boss_infos
                            else "OCR did not match a known boss and explicit map mode"
                        ),
                    )
                match_summary = ", ".join(
                    f"{boss_name} ({map_type})"
                    for boss_name, map_type in boss_infos
                )
                self.root.after(
                    0,
                    lambda status=(
                        "Target PID {} / HWND 0x{:X}\n"
                        "Frame OCR: name={}; text={}; match={}".format(
                            window["pid"],
                            window["hwnd"],
                            char_name or "not detected",
                            " ".join(
                                (announcement_text or "no gold text").split()
                            )[:48],
                            match_summary or "no boss",
                        )
                    ): self.ocr_status_var.set(status),
                )
                if boss_infos:
                    self.root.after(
                        0,
                        lambda matches=match_summary: self.announce_label.config(
                            text=matches,
                            foreground="green",
                        ),
                    )
                    for boss_name, map_type in boss_infos:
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
        stopped_at = datetime.now().astimezone()
        self.last_monitoring_stopped_at = stopped_at
        try:
            self._save_monitoring_state(False, stopped_at)
        except OSError as save_error:
            error = f"{error} (monitoring pause could not be saved: {save_error})"
        self.monitoring_label.config(text=f"Capture failed: {error}", foreground="red")
        self.monitor_btn.config(text="Start Monitoring")
        self._set_monitoring_gap_message(
            f"Monitoring stopped at {stopped_at:%Y-%m-%d %H:%M} "
            f"{local_utc_offset_label(stopped_at)}."
        )
    
    def extract_text(self, img, diagnostic_context=None):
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
            if diagnostic_context is None:
                text = pytesseract.image_to_string(enlarged, config=config)
                diagnostic_record = None
            else:
                text, diagnostic_record = self.ocr_diagnostics.run(
                    img,
                    enlarged,
                    pytesseract.image_to_string,
                    config=config,
                    scale=scale,
                    metadata=diagnostic_context,
                )
            character_name = normalize_character_ocr(text)
            if diagnostic_record is not None:
                self.ocr_diagnostics.set_decision(
                    diagnostic_record,
                    accepted=bool(character_name),
                    recognized=(
                        {"character": character_name}
                        if character_name
                        else None
                    ),
                    decision_reason=(
                        "character name normalized"
                        if character_name
                        else "OCR text did not normalize to a character name"
                    ),
                )
            if character_name:
                return character_name
        return None
    
    def detect_announcement(self, img):
        """Detect a wrapped gold boss banner and OCR its text."""
        return self.parse_announcement(self.extract_announcement_text(img) or "")

    def extract_announcement_text(self, img, diagnostic_context=None):
        """OCR the gold announcement region once for all announcement types."""
        self._latest_announcement_diagnostic = None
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

        height, width = mask.shape
        crop_left, crop_top, crop_right, crop_bottom = (
            announcement_ocr_crop_bounds(width, height)
        )
        ocr_mask = mask[crop_top:crop_bottom, crop_left:crop_right]
        scale = ocr_scale_for_height(
            ocr_mask.shape[0],
            target_height=1215,
            low=3,
            high=4,
        )
        enlarged = cv2.resize(
            ocr_mask,
            None,
            fx=scale,
            fy=scale,
            interpolation=cv2.INTER_CUBIC,
        )
        config = "--psm 6 --oem 3"
        capture_metadata = diagnostic_context
        if diagnostic_context is not None:
            capture_metadata = dict(diagnostic_context)
            capture_metadata["ocr_subregion_pixels"] = [
                crop_left,
                crop_top,
                crop_right,
                crop_bottom,
            ]
        if diagnostic_context is None:
            text = pytesseract.image_to_string(enlarged, config=config)
        else:
            text, self._latest_announcement_diagnostic = self.ocr_diagnostics.run(
                img,
                enlarged,
                pytesseract.image_to_string,
                config=config,
                scale=scale,
                metadata=capture_metadata,
            )

        if not text.strip():
            if self._latest_announcement_diagnostic is not None:
                self.ocr_diagnostics.set_decision(
                    self._latest_announcement_diagnostic,
                    accepted=False,
                    decision_reason="OCR returned empty text",
                )
            return None

        return text
    
    def parse_announcement(self, text):
        """Match a known boss only in an explicit defeated-boss banner."""
        tokens = re.findall(r"[a-z0-9]+", (text or "").casefold())
        if not tokens:
            return None

        def similarity(left, right):
            return SequenceMatcher(None, left, right).ratio()

        if not any(similarity(token, "breaking") >= 0.72 for token in tokens):
            return None
        if not any(similarity(token, "defeated") >= 0.78 for token in tokens):
            return None
        if not any(token.startswith("adventur") for token in tokens):
            return None

        pvp_seen = any(token in {"pk", "pvp", "pyp"} for token in tokens) or any(
            tokens[index:index + 3] in (["p", "v", "p"], ["p", "y", "p"])
            for index in range(max(0, len(tokens) - 2))
        )
        normal_seen = any(
            token == "normal" or similarity(token, "normal") >= 0.72
            for token in tokens
        )
        if pvp_seen == normal_seen:
            return None
        map_type = "pk" if pvp_seen else "normal"

        signature_seen = any(
            similarity(token, expected) >= threshold
            for token in tokens
            for expected, threshold in (
                ("strongest", 0.75),
                ("powerful", 0.75),
                ("boss", 0.70),
            )
        )
        if not signature_seen:
            return None

        candidates = []
        for boss in self.bosses:
            expected_tokens = re.findall(r"[a-z0-9]+", boss.casefold())
            positions = []
            scores = []
            start = 0
            for expected in expected_tokens:
                threshold = 0.76 if len(expected) <= 4 else 0.66
                matches = [
                    (similarity(token, expected), index)
                    for index, token in enumerate(tokens[start:], start)
                    if similarity(token, expected) >= threshold
                ]
                if not matches:
                    break
                score, index = max(matches)
                positions.append(index)
                scores.append(score)
                start = index + 1
            if len(scores) == len(expected_tokens):
                candidates.append((sum(scores) / len(scores), boss))

        if not candidates:
            return None
        candidates.sort(reverse=True)
        if len(candidates) > 1 and candidates[0][0] - candidates[1][0] < 0.08:
            return None
        return candidates[0][1], map_type

    def parse_announcements(self, text):
        """Parse each independently-modeled defeated banner in one OCR result."""
        tokens = re.findall(r"[a-z0-9]+", (text or "").casefold())
        if not tokens:
            return []

        def similarity(left, right):
            return SequenceMatcher(None, left, right).ratio()

        mode_positions = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in {"pk", "pvp", "pyp"}:
                mode_positions.append((index, "pk"))
            elif tokens[index:index + 3] in (
                ["p", "v", "p"],
                ["p", "y", "p"],
            ):
                mode_positions.append((index, "pk"))
                index += 2
            elif token == "normal" or similarity(token, "normal") >= 0.72:
                mode_positions.append((index, "normal"))
            index += 1

        breaking_positions = [
            index
            for index, token in enumerate(tokens)
            if similarity(token, "breaking") >= 0.72
        ]
        matches = []
        for mode_index, map_type in mode_positions:
            preceding_breaks = [
                index for index in breaking_positions if index <= mode_index
            ]
            if not preceding_breaks:
                continue
            start = preceding_breaks[-1]
            end = next(
                (
                    index
                    for index in range(mode_index, len(tokens))
                    if tokens[index].startswith("adventur")
                ),
                None,
            )
            if end is None or any(
                other_index != mode_index
                and start <= other_index <= end
                for other_index, _other_type in mode_positions
            ):
                continue

            match = self.parse_announcement(" ".join(tokens[start:end + 1]))
            if match and match[1] == map_type and match not in matches:
                matches.append(match)
        return matches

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

        updated_owners = dict(owners)
        updated_owners[castle] = guild
        try:
            self.save_castle_owners(updated_owners)
        except OSError as error:
            self.woe_status.configure(
                text=f"Could not save owner for {castle}: {error}",
                foreground="red",
            )
            return
        self.woe_owners = updated_owners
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
                        (castle_name, updated_owners.get(castle_name))
                        for castle_name in WOE_CASTLE_NAMES
                    ],
                )
            except WebhookError as error:
                self._discord_delivery_result("castle", False, str(error))
            else:
                self._queue_discord_notification(payloads, "castle")

    def add_manual_boss_kill(self):
        boss_name = self.manual_boss_var.get().strip()
        map_type = self.manual_map_var.get().strip().casefold()
        if boss_name not in self.bosses:
            messagebox.showerror("Invalid boss", "Select a boss from the list.")
            return
        if map_type not in RESPAWN_TIMES:
            messagebox.showerror("Invalid map", "Select Normal or PK.")
            return
        try:
            kill_time = datetime.strptime(
                self.manual_kill_time_var.get().strip(),
                "%Y-%m-%d %H:%M",
            )
        except ValueError:
            messagebox.showerror(
                "Invalid kill time",
                "Enter local time as YYYY-MM-DD HH:MM.",
            )
            return
        if kill_time > datetime.now():
            messagebox.showerror(
                "Invalid kill time",
                "The kill time cannot be in the future.",
            )
            return

        record = make_kill_record(kill_time, map_type)
        with self.kill_log_lock:
            previous_boss_timers = self.kill_log.get(boss_name)
            if isinstance(previous_boss_timers, dict):
                updated_boss_timers = dict(previous_boss_timers)
            elif previous_boss_timers is None:
                updated_boss_timers = {}
            else:
                updated_boss_timers = {
                    UNPARSED_LEGACY_RECORD: previous_boss_timers
                }
            updated_boss_timers[map_type] = record
            self.kill_log[boss_name] = updated_boss_timers
            try:
                self.save_kill_log()
            except OSError as error:
                if previous_boss_timers is None:
                    self.kill_log.pop(boss_name, None)
                else:
                    self.kill_log[boss_name] = previous_boss_timers
                messagebox.showerror(
                    "Correction not saved",
                    f"Could not save the manual timer: {error}",
                )
                return

        self.root.after(0, self.refresh_respawn_queue)
        self.root.after(
            0,
            lambda name=boss_name, kind=map_type, when=kill_time: (
                self.announce_label.config(
                    text=f"Manual: {name} ({kind.upper()})",
                    foreground="blue",
                ),
                self.raw_announcement_label.config(
                    text=f"Manually recorded local kill time: {when:%Y-%m-%d %H:%M}"
                ),
            ),
        )

    def correct_manual_castle_owner(self):
        castle = normalize_woe_castle_name(self.manual_castle_var.get().strip())
        guild = self.manual_guild_var.get().strip()
        if castle not in WOE_CASTLE_NAMES:
            messagebox.showerror("Invalid castle", "Select a castle from the list.")
            return
        if not guild:
            messagebox.showerror("Invalid guild", "Enter a guild name.")
            return

        updated_owners = dict(self.woe_owners)
        updated_owners[castle] = guild
        try:
            self.save_castle_owners(updated_owners)
        except OSError as error:
            messagebox.showerror(
                "Correction not saved",
                f"Could not save the castle owner: {error}",
            )
            return

        self.woe_owners = updated_owners
        self.woe_castles[castle].configure(
            text=guild,
            foreground="#f2f5f7",
        )
        now = datetime.now()
        self.woe_status.configure(
            text=f"Manual correction: {castle} held by {guild} · Updated {now:%H:%M:%S}",
            foreground="blue",
        )
    
    def log_boss_kill(self, boss_name, map_type):
        """Log a boss kill unless its respawn window is still active."""
        if map_type not in RESPAWN_TIMES:
            raise ValueError(f"Unsupported map type: {map_type}")
        now = datetime.now()
        detection_key = (boss_name, map_type)
        with self.kill_log_lock:
            boss_timers = self.kill_log.get(boss_name, {})
            existing_record = (
                boss_timers.get(map_type)
                if isinstance(boss_timers, dict)
                else None
            )
            parsed_record = parse_kill_record(existing_record, map_type)
            if parsed_record is not None:
                _, respawn_time, _ = parsed_record
                if _now_for_timestamp(respawn_time, now) < respawn_time:
                    return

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
        """Render ready and waiting timers with every row visible at once."""
        entries = build_respawn_queue(self.kill_log, self.bosses)
        ready_entries = [entry for entry in entries if entry["ready"]]
        waiting_entries = [entry for entry in entries if not entry["ready"]]
        visible_keys = set()
        ordered_item_ids = []
        sections = (
            ("ready", "READY / ALIVE", ready_entries, "ready_section"),
            (
                "waiting",
                "WAITING TO RESPAWN",
                waiting_entries,
                "waiting_section",
            ),
        )
        for section_name, title, section_entries, tag in sections:
            section_iid = f"queue-{section_name}-section"
            self.section_item_ids[section_name] = section_iid
            section_values = ("", f"{title} ({len(section_entries)})", "", "", "")
            if not self.tree.exists(section_iid):
                self.tree.insert(
                    "",
                    "end",
                    iid=section_iid,
                    values=section_values,
                    tags=(tag,),
                )
            else:
                self.tree.item(
                    section_iid,
                    values=section_values,
                    tags=(tag,),
                )
            ordered_item_ids.append(section_iid)

            for entry in section_entries:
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
                    item_id = self.tree.insert("", "end", values=values)
                    self.tree_items[key] = item_id
                else:
                    self.tree.item(item_id, values=values)
                ordered_item_ids.append(item_id)

        for key in list(self.tree_items):
            if key not in visible_keys:
                self.tree.delete(self.tree_items.pop(key))

        for index, item_id in enumerate(ordered_item_ids):
            self.tree.move(item_id, "", index)

        self.tree.configure(height=max(2, len(ordered_item_ids)))
        self._schedule_boss_fit()
        self.tree.heading(
            "Respawn",
            text=f"Respawn local\n{local_utc_offset_label()}",
        )
        ready_count = len(ready_entries)
        if entries:
            self.queue_status.configure(
                text=f"{ready_count} ready | {len(entries) - ready_count} upcoming"
            )
        else:
            self.queue_status.configure(text="No recorded respawns")

    def update_timers(self):
        """Update all timers every second"""
        self.refresh_respawn_queue()
        if not self.monitoring and self.last_monitoring_stopped_at is not None:
            gap_message = format_monitoring_gap(
                self.last_monitoring_stopped_at,
                datetime.now().astimezone(),
            )
            if gap_message != self.monitoring_gap_message:
                self._set_monitoring_gap_message(gap_message)
        
        self.root.after(1000, self.update_timers)


if __name__ == "__main__":
    root = tk.Tk()
    try:
        app = BossRespawnTimer(root)
    except RuntimeError as error:
        messagebox.showerror("Unable to load application data", str(error))
        root.destroy()
    else:
        root.mainloop()
