from datetime import datetime, timedelta
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest.mock import ANY, Mock, call, patch

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import pytesseract

from discord_webhook import WebhookError
from boss_timer_final import (
    BossRespawnTimer,
    RESPAWN_TIMES,
    announcement_region_for_window,
    build_respawn_queue,
    CHARACTER_REGION,
    fit_dialog_to_screen,
    fit_window_to_screen,
    load_settings,
    make_kill_record,
    migrate_kill_log,
    min_mask_pixels,
    normalize_character_ocr,
    normalize_woe_castle_name,
    ocr_scale_for_height,
    parse_kill_record,
    parse_woe_announcement,
    save_settings,
    timer_display_values,
    ui_scale_for_screen,
    WOE_CASTLE_NAMES,
)
from window_capture import (
    WindowGeometry,
    capture_frame_region,
    get_window_geometry,
    get_root_window_handle,
    region_to_frame_bbox,
)


WRAPPED_PVP_ANNOUNCEMENT = (
    "Scouting Team Report!\n"
    "Breaking news! Orc Hero, the strongest boss in PVP,\n"
    "has been defeated by adventurers. The area has\n"
    "regained stability for now."
)
WOE_ANNOUNCEMENT = (
    "Guild [Monk] has taken control of 'Holy Shadow' in [Greenwood Lake]."
)


class FakeTree:
    def __init__(self):
        self.updates = []
        self.moves = []
        self.rows = {}
        self.tags = {}
        self.order = []
        self.next_id = 1
        self.options = {}
        self.headings = {}

    def exists(self, item_id):
        return item_id in self.rows

    def insert(self, _parent, _index, iid=None, values=(), tags=()):
        item_id = iid or f"row-{self.next_id}"
        self.next_id += 1
        self.rows[item_id] = values
        self.tags[item_id] = tags
        index = _index if isinstance(_index, int) else len(self.order)
        self.order.insert(index, item_id)
        self.updates.append((item_id, values))
        return item_id

    def item(self, item_id, option=None, values=None, tags=None):
        if values is not None:
            self.rows[item_id] = values
            self.updates.append((item_id, values))
        if tags is not None:
            self.tags[item_id] = tags
        if option == "values":
            return self.rows[item_id]
        return {"values": self.rows[item_id], "tags": self.tags[item_id]}

    def move(self, item_id, parent, index):
        self.order.remove(item_id)
        self.order.insert(index, item_id)
        self.moves.append((item_id, parent, index))

    def delete(self, item_id):
        del self.rows[item_id]
        self.tags.pop(item_id, None)
        self.order.remove(item_id)

    def get_children(self):
        return list(self.order)

    def heading(self, column, **options):
        self.headings[column] = options

    def configure(self, **options):
        self.options.update(options)

    def tag_configure(self, _tag, **_options):
        pass

    def cget(self, option):
        return self.options[option]


class KillLogTests(unittest.TestCase):
    def make_app(self, timers, bosses=None):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.kill_log = {"Amon Ra": timers}
        app.bosses = bosses or ["Amon Ra"]
        app.tree_items = {}
        app.section_item_ids = {}
        app.tree = FakeTree()
        app.queue_status = Mock()
        app.root = Mock()
        app._closing = False
        app._boss_fit_pending = False
        return app

    def test_incomplete_persisted_record_is_hidden_and_preserved(self):
        record = {"respawn_time": "2999-01-01T00:00:00"}
        app = self.make_app({"normal": record})

        app.refresh_respawn_queue()

        self.assertEqual(app.kill_log["Amon Ra"]["normal"], record)
        self.assertEqual(
            set(app.tree.rows),
            {"queue-ready-section", "queue-waiting-section"},
        )
        app.queue_status.configure.assert_called_once_with(text="No recorded respawns")

    def test_refresh_renders_one_row_per_recorded_mode(self):
        now = datetime.now()
        normal_record = make_kill_record(now, "normal")
        pk_record = make_kill_record(now, "pk")
        app = self.make_app({"normal": normal_record, "pk": pk_record})

        app.refresh_respawn_queue()

        self.assertEqual(
            set(app.tree_items),
            {("Amon Ra", "normal"), ("Amon Ra", "pk")},
        )
        values = list(app.tree.rows.values())
        self.assertIn(
            (
                "AFTER",
                "Amon Ra",
                "Normal",
                normal_record["respawn_time"][11:16],
                "2 hr 55 min",
            ),
            values,
        )
        self.assertIn(
            (
                "NEXT",
                "Amon Ra",
                "PK",
                pk_record["respawn_time"][11:16],
                "1 hr 55 min",
            ),
            values,
        )
        app.refresh_respawn_queue()
        self.assertEqual(len(app.tree.rows), 4)
        self.assertEqual(
            app.queue_status.configure.call_args.kwargs["text"],
            "0 ready | 2 upcoming",
        )

    def test_normal_and_pk_kills_use_separate_exact_duration_records(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.bosses = ["Amon Ra", "Orc Hero", "Unrecorded"]
        app.kill_log = {
            "Orc Hero": {
                "normal": make_kill_record(
                    datetime.now() - timedelta(days=1),
                    "normal",
                )
            }
        }
        app.kill_log_lock = threading.Lock()
        app.tree_items = {"Amon Ra": "row-1"}
        app.tree = FakeTree()
        app.save_kill_log = Mock()
        app.root = Mock()
        app.last_detected_timer = None
        app.last_detection_time = None
        app.settings = {
            "boss_discord_enabled": True,
            "boss_discord_webhook_url": "local",
        }
        app._closing = False
        app._queue_discord_notification = Mock()

        app.log_boss_kill("Amon Ra", "normal")
        normal_record = dict(app.kill_log["Amon Ra"]["normal"])
        app.log_boss_kill("Amon Ra", "pk")

        normal = app.kill_log["Amon Ra"]["normal"]
        pk = app.kill_log["Amon Ra"]["pk"]
        self.assertEqual(RESPAWN_TIMES, {"normal": 175, "pk": 115})
        self.assertEqual(normal, normal_record)
        self.assertEqual(parse_kill_record(normal)[2], 175)
        self.assertEqual(parse_kill_record(pk)[2], 115)
        self.assertEqual(
            datetime.fromisoformat(normal["respawn_time"])
            - datetime.fromisoformat(normal["last_kill"]),
            timedelta(minutes=175),
        )
        self.assertEqual(
            datetime.fromisoformat(pk["respawn_time"])
            - datetime.fromisoformat(pk["last_kill"]),
            timedelta(minutes=115),
        )
        self.assertEqual(app.save_kill_log.call_count, 2)

        app.log_boss_kill("Amon Ra", "pk")
        self.assertEqual(app.save_kill_log.call_count, 2)
        self.assertEqual(app._queue_discord_notification.call_count, 2)
        first_snapshot = "\n".join(
            payload["content"]
            for payload in app._queue_discord_notification.call_args_list[0].args[0]
        )
        self.assertIn("READY | Orc Hero (Normal)", first_snapshot)
        self.assertIn("NEXT | Amon Ra (Normal)", first_snapshot)
        second_snapshot = "\n".join(
            payload["content"]
            for payload in app._queue_discord_notification.call_args_list[1].args[0]
        )
        ordered_rows = (
            "READY | Orc Hero (Normal)",
            "NEXT | Amon Ra (PK)",
            "AFTER | Amon Ra (Normal)",
        )
        self.assertTrue(all(row in second_snapshot for row in ordered_rows))
        self.assertEqual(
            [second_snapshot.index(row) for row in ordered_rows],
            sorted(second_snapshot.index(row) for row in ordered_rows),
        )
        self.assertNotIn("Unrecorded", second_snapshot)
        self.assertIn("Boss kill: Amon Ra (PK)", second_snapshot)

    def test_oversized_boss_snapshot_reports_error_without_stopping_kill_logging(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.bosses = ["Amon Ra"]
        app.kill_log = {}
        app.kill_log_lock = threading.Lock()
        app.tree_items = {}
        app.save_kill_log = Mock()
        app.root = Mock()
        app.last_detected_timer = None
        app.last_detection_time = None
        app.settings = {
            "boss_discord_enabled": True,
            "boss_discord_webhook_url": "local",
        }
        app._closing = False
        app._queue_discord_notification = Mock()
        app._discord_delivery_result = Mock()

        with patch(
            "boss_timer_final.build_boss_payloads",
            side_effect=WebhookError("A Discord update row exceeds the message limit."),
        ):
            app.log_boss_kill("Amon Ra", "normal")

        app.save_kill_log.assert_called_once()
        app._queue_discord_notification.assert_not_called()
        app._discord_delivery_result.assert_called_once_with(
            "boss",
            False,
            "A Discord update row exceeds the message limit.",
        )

    def test_legacy_records_migrate_to_their_mode_and_new_durations(self):
        normal_kill = datetime(2026, 1, 2, 12, 30)
        pk_kill = datetime(2026, 1, 3, 8, 15)
        original = {
            "Maya": {
                "last_kill": normal_kill.isoformat(),
                "respawn_time": (normal_kill + timedelta(minutes=170)).isoformat(),
                "map_type": "normal",
                "respawn_minutes": 170,
                "note": "keep this field",
            },
            "Orc Lord": {
                "last_kill": pk_kill.isoformat(),
                "respawn_time": (pk_kill + timedelta(minutes=110)).isoformat(),
                "map_type": "pk",
                "respawn_minutes": 110,
            },
            "Drake": {
                "normal": {
                    "killed_at": normal_kill.isoformat(),
                    "respawn_at": (
                        normal_kill + timedelta(minutes=170)
                    ).isoformat(),
                }
            },
        }

        migrated, changed = migrate_kill_log(original)

        self.assertTrue(changed)
        self.assertEqual(migrated["Maya"]["normal"]["last_kill"], normal_kill.isoformat())
        self.assertEqual(migrated["Maya"]["normal"]["note"], "keep this field")
        self.assertEqual(
            migrated["Maya"]["normal"]["respawn_time"],
            (normal_kill + timedelta(minutes=175)).isoformat(),
        )
        self.assertEqual(migrated["Maya"]["normal"]["respawn_minutes"], 175)
        self.assertEqual(
            migrated["Orc Lord"]["pk"]["respawn_time"],
            (pk_kill + timedelta(minutes=115)).isoformat(),
        )
        self.assertEqual(migrated["Orc Lord"]["pk"]["respawn_minutes"], 115)
        self.assertEqual(migrated["Drake"]["normal"]["killed_at"], normal_kill.isoformat())
        self.assertEqual(
            migrated["Drake"]["normal"]["respawn_time"],
            (normal_kill + timedelta(minutes=175)).isoformat(),
        )

    def test_migration_preserves_existing_mode_timer_records_and_durations(self):
        normal_kill = datetime(2026, 1, 2, 12, 30)
        pk_kill = datetime(2026, 1, 3, 8, 15)
        original = {
            "Maya": {
                "normal": {
                    "last_kill": normal_kill.isoformat(),
                    "respawn_time": (
                        normal_kill + timedelta(minutes=115)
                    ).isoformat(),
                    "map_type": "normal",
                    "respawn_minutes": 115,
                    "note": "preserve",
                },
                "pk": {
                    "last_kill": pk_kill.isoformat(),
                    "respawn_time": (
                        pk_kill + timedelta(minutes=175)
                    ).isoformat(),
                    "map_type": "pk",
                    "respawn_minutes": 175,
                },
            }
        }

        migrated, changed = migrate_kill_log(original)

        self.assertFalse(changed)
        self.assertEqual(migrated, original)
        self.assertEqual(parse_kill_record(migrated["Maya"]["normal"])[2], 115)
        self.assertEqual(parse_kill_record(migrated["Maya"]["pk"])[2], 175)

    def test_migration_keeps_unrecognized_legacy_records(self):
        record = {"last_kill": "not-a-date", "custom": "preserve"}
        invalid_mode = {"last_kill": "not-a-date", "map_type": []}

        migrated, changed = migrate_kill_log(
            {"Amon Ra": record, "Baphomet": invalid_mode}
        )

        self.assertTrue(changed)
        self.assertEqual(migrated["Amon Ra"]["_legacy_unparsed"], record)
        self.assertEqual(
            migrated["Baphomet"]["_legacy_unparsed"],
            invalid_mode,
        )

    def test_load_migrates_existing_file_without_losing_records(self):
        kill_time = datetime(2026, 1, 2, 12, 30)
        legacy = {
            "Maya": {
                "last_kill": kill_time.isoformat(),
                "respawn_time": (kill_time + timedelta(minutes=170)).isoformat(),
                "map_type": "normal",
                "respawn_minutes": 170,
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            log_path = os.path.join(directory, "kill_log.json")
            with open(log_path, "w", encoding="utf-8") as log_file:
                json.dump(legacy, log_file)
            app = BossRespawnTimer.__new__(BossRespawnTimer)
            app.bosses = []

            with (
                patch("boss_timer_final.KILL_LOG_FILE", log_path),
                patch("boss_timer_final.BOSS_LIST_FILE", os.path.join(directory, "missing.json")),
                patch("boss_timer_final.DATA_DIR", directory),
            ):
                app.load_data()
                with open(log_path, "r", encoding="utf-8") as log_file:
                    saved = json.load(log_file)

            self.assertEqual(saved["Maya"]["normal"]["last_kill"], kill_time.isoformat())
            self.assertEqual(saved["Maya"]["normal"]["respawn_minutes"], 175)
            self.assertEqual(os.listdir(directory), ["kill_log.json"])

    def test_load_does_not_rewrite_existing_mode_timers(self):
        kill_time = datetime(2026, 1, 2, 12, 30)
        existing = {
            "Maya": {
                "normal": {
                    "last_kill": kill_time.isoformat(),
                    "respawn_time": (
                        kill_time + timedelta(minutes=115)
                    ).isoformat(),
                    "map_type": "normal",
                    "respawn_minutes": 115,
                },
                "pk": {
                    "last_kill": kill_time.isoformat(),
                    "respawn_time": (
                        kill_time + timedelta(minutes=175)
                    ).isoformat(),
                    "map_type": "pk",
                    "respawn_minutes": 175,
                },
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            log_path = os.path.join(directory, "kill_log.json")
            with open(log_path, "w", encoding="utf-8") as log_file:
                json.dump(existing, log_file)
            app = BossRespawnTimer.__new__(BossRespawnTimer)
            app.bosses = []
            app.save_kill_log = Mock()

            with (
                patch("boss_timer_final.KILL_LOG_FILE", log_path),
                patch("boss_timer_final.BOSS_LIST_FILE", os.path.join(directory, "missing.json")),
                patch("boss_timer_final.DATA_DIR", directory),
            ):
                app.load_data()
                with open(log_path, "r", encoding="utf-8") as log_file:
                    saved = json.load(log_file)

            self.assertEqual(saved, existing)
            app.save_kill_log.assert_not_called()

    def test_invalid_json_is_reported_without_overwriting_existing_data(self):
        original = "{not valid json"
        with tempfile.TemporaryDirectory() as directory:
            log_path = os.path.join(directory, "kill_log.json")
            with open(log_path, "w", encoding="utf-8") as log_file:
                log_file.write(original)
            app = BossRespawnTimer.__new__(BossRespawnTimer)
            app.bosses = []

            with (
                patch("boss_timer_final.KILL_LOG_FILE", log_path),
                patch("boss_timer_final.BOSS_LIST_FILE", os.path.join(directory, "missing.json")),
            ):
                with self.assertRaisesRegex(RuntimeError, "Cannot load kill history"):
                    app.load_data()

            with open(log_path, "r", encoding="utf-8") as log_file:
                self.assertEqual(log_file.read(), original)

    def test_independent_countdowns_and_ready_state_are_formatted(self):
        now = datetime(2026, 1, 1, 12, 0)
        normal_record = make_kill_record(
            now - timedelta(minutes=176),
            "normal",
        )
        pk_record = make_kill_record(now, "pk")

        self.assertEqual(
            timer_display_values(normal_record, "normal", now),
            ("11:59", "0 hr 0 min"),
        )
        self.assertEqual(
            timer_display_values(pk_record, "pk", now),
            ("13:55", "1 hr 55 min"),
        )

    def test_positive_countdown_rounds_up_and_expired_countdown_is_zero(self):
        now = datetime(2026, 1, 1, 12, 0)
        timer = {
            "last_kill": now.isoformat(),
            "respawn_time": (now + timedelta(seconds=1)).isoformat(),
            "map_type": "pk",
        }

        self.assertEqual(
            timer_display_values(timer, "pk", now),
            ("12:00", "0 hr 1 min"),
        )
        self.assertEqual(
            timer_display_values(timer, "pk", now + timedelta(seconds=2)),
            ("12:00", "0 hr 0 min"),
        )

    def test_queue_splits_modes_and_orders_ready_then_next_respawns(self):
        now = datetime(2026, 1, 1, 12, 0)
        kill_log = {
            "Baphomet": {
                "normal": make_kill_record(now - timedelta(minutes=176), "normal"),
            },
            "Amon Ra": {
                "normal": make_kill_record(now - timedelta(minutes=170), "normal"),
                "pk": make_kill_record(now - timedelta(minutes=100), "pk"),
            },
            "Orc Lord": {
                "pk": make_kill_record(now - timedelta(minutes=100), "pk"),
            },
            "Maya": {
                "normal": make_kill_record(now - timedelta(minutes=155), "normal"),
            },
            "Drake": {},
        }

        queue = build_respawn_queue(
            kill_log,
            ["Maya", "Amon Ra", "Orc Lord", "Baphomet", "Drake"],
            now,
        )

        self.assertEqual(
            [
                (entry["order"], entry["boss"], entry["mode"], entry["remaining"])
                for entry in queue
            ],
            [
                ("READY", "Baphomet", "Normal", "0 hr 0 min"),
                ("NEXT", "Amon Ra", "Normal", "0 hr 5 min"),
                ("AFTER", "Amon Ra", "PK", "0 hr 15 min"),
                ("#3", "Orc Lord", "PK", "0 hr 15 min"),
                ("#4", "Maya", "Normal", "0 hr 20 min"),
            ],
        )

    def test_active_respawn_window_ignores_duplicate_banner(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.kill_log_lock = threading.Lock()
        app.last_detected_timer = ("Orc Hero", "pk")
        app.last_detection_time = datetime.now() - timedelta(seconds=9)
        app.save_kill_log = Mock()
        app.root = Mock()
        app.kill_log = {"Orc Hero": {"pk": make_kill_record(datetime.now(), "pk")}}

        previous_detection = app.last_detection_time
        app.log_boss_kill("Orc Hero", "pk")

        app.save_kill_log.assert_not_called()
        self.assertEqual(app.last_detection_time, previous_detection)

    def test_different_map_type_for_same_boss_is_not_debounced(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.kill_log_lock = threading.Lock()
        app.last_detected_timer = ("Orc Hero", "normal")
        app.last_detection_time = datetime.now()
        app.kill_log = {
            "Orc Hero": {
                "normal": make_kill_record(datetime.now(), "normal"),
            }
        }
        app.save_kill_log = Mock()
        app.root = Mock()

        app.log_boss_kill("Orc Hero", "pk")

        self.assertIn("normal", app.kill_log["Orc Hero"])
        self.assertIn("pk", app.kill_log["Orc Hero"])
        app.save_kill_log.assert_called_once()


class CharacterOcrTests(unittest.TestCase):
    def test_corrects_single_character_confusion_for_requested_name(self):
        self.assertEqual(normalize_character_ocr("SocS0Imimimigs"), "minimigs")

    def test_rejects_unrelated_overlay_text_and_empty_input(self):
        self.assertIsNone(normalize_character_ocr("Information"))
        self.assertIsNone(normalize_character_ocr("Adventurer"))
        self.assertIsNone(normalize_character_ocr(""))

    def test_retries_at_higher_scale_for_noisy_expected_name(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        crop = Image.new("RGB", (98, 16), color=(128, 128, 128))
        with patch(
            "boss_timer_final.pytesseract.image_to_string",
            side_effect=["Cyectninincs", "Bveonminimigs 7"],
        ) as ocr:
            result = app.extract_text(crop)

        self.assertEqual(result, "minimigs")
        self.assertEqual(ocr.call_count, 2)
        self.assertEqual(ocr.call_args_list[0].args[0].shape[:2], (64, 392))
        self.assertEqual(ocr.call_args_list[1].args[0].shape[:2], (128, 784))
        self.assertIn(128, np.unique(ocr.call_args_list[0].args[0]))

    def test_does_not_return_overlay_text_after_retries(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        crop = Image.new("RGB", (98, 16))
        with patch(
            "boss_timer_final.pytesseract.image_to_string",
            return_value="Information",
        ):
            self.assertIsNone(app.extract_text(crop))


class ResponsiveUiTests(unittest.TestCase):
    def test_initial_geometry_fits_a_small_secondary_display(self):
        width, height = fit_window_to_screen(640, 480)
        self.assertLessEqual(width, 640)
        self.assertLessEqual(height, 480)

    def test_initial_geometry_is_about_ten_percent_of_screen_area(self):
        for sw, sh, dpi in ((2560, 1440, 2.0), (1920, 1080, 1.0), (3840, 2160, 1.5)):
            width, height = fit_window_to_screen(sw, sh, dpi)
            fraction = width * height / (sw * sh)
            expected_fraction = 0.12 if dpi == 2.0 else 0.10
            self.assertAlmostEqual(fraction, expected_fraction, delta=0.01)

    def test_ui_scale_is_clamped_and_dpi_aware(self):
        self.assertAlmostEqual(ui_scale_for_screen(1920, 1080), 0.8)
        self.assertAlmostEqual(ui_scale_for_screen(1280, 720), 0.8 * 0.8)
        self.assertAlmostEqual(ui_scale_for_screen(3840, 2160, 2.0), 0.8)
        self.assertAlmostEqual(ui_scale_for_screen(7680, 4320), 1.25 * 0.8)

    def test_dialog_size_accepts_preferred_and_minimum(self):
        self.assertEqual(
            fit_dialog_to_screen(2560, 1440, preferred=(640, 320), minimum=(420, 240), margin=48),
            (640, 320),
        )
        width, height = fit_dialog_to_screen(
            400, 300, preferred=(640, 320), minimum=(420, 240), margin=48
        )
        self.assertEqual((width, height), (352, 252))

    def test_dialog_size_stays_within_available_high_dpi_work_area(self):
        width, height = fit_dialog_to_screen(
            500,
            320,
            preferred=(640, 320),
            minimum=(420, 240),
            margin=48,
            dpi_scale=1.5,
        )
        self.assertEqual((width, height), (428, 248))
        self.assertLessEqual(width, 500 - round(48 * 1.5))
        self.assertLessEqual(height, 320 - round(48 * 1.5))

    def test_discord_dialog_size_fits_compact_work_area(self):
        self.assertEqual(
            fit_dialog_to_screen(
                318,
                220,
                preferred=(420, 200),
                minimum=(300, 144),
                margin=40,
                dpi_scale=1.6,
            ),
            (254, 156),
        )

    def test_discord_dialog_keeps_controls_visible_and_actions_wired(self):
        import tkinter as tk

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk unavailable: {exc}")
        self.addCleanup(root.destroy)
        base_dpi = root.winfo_fpixels("1i")
        dpi_scale = base_dpi / 96
        root.tk.call(
            "tk",
            "scaling",
            base_dpi / 72
            * ui_scale_for_screen(
                root.winfo_screenwidth(),
                root.winfo_screenheight(),
                dpi_scale,
            ),
        )
        root.geometry("220x100+0+0")
        root.deiconify()
        root.update()
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.root = root
        app.settings = {
            "boss_discord_enabled": False,
            "boss_discord_webhook_url": "",
            "castle_discord_enabled": False,
            "castle_discord_webhook_url": "",
        }
        app.discord_dialog = None
        app.discord_status = "Automatic posts off."
        app.save_discord_settings = Mock()
        app.test_discord_webhook = Mock()

        with patch(
            "boss_timer_final.get_window_work_area",
            return_value=(0, 0, 318, 220),
        ):
            app.open_discord_settings()
            root.update_idletasks()
            root.update()

        dialog = app.discord_dialog
        self.assertTrue(dialog.winfo_ismapped())
        bounds = get_window_geometry(
            get_root_window_handle(dialog.winfo_id())
        ).physical_bounds
        self.assertGreaterEqual(bounds[0], 0)
        self.assertGreaterEqual(bounds[1], 0)
        self.assertLessEqual(bounds[2], 318)
        self.assertLessEqual(bounds[3], 220)

        widgets = []

        def collect(widget):
            widgets.append(widget)
            for child in widget.winfo_children():
                collect(child)

        collect(dialog)
        entries = [
            widget for widget in widgets if widget.winfo_class() == "TEntry"
        ]
        enables = [
            widget for widget in widgets if widget.winfo_class() == "TCheckbutton"
        ]
        buttons = [
            widget for widget in widgets if widget.winfo_class() == "TButton"
        ]
        test_buttons = [
            widget for widget in buttons if widget.cget("text") == "Test"
        ]
        save_button = next(
            widget for widget in buttons if widget.cget("text") == "Save"
        )
        status_labels = [
            widget
            for widget in widgets
            if widget.winfo_class() == "TLabel"
            and widget.cget("textvariable")
        ]
        self.assertEqual(len(entries), 2)
        self.assertEqual(len(enables), 2)
        self.assertEqual(len(test_buttons), 2)
        self.assertEqual(len(status_labels), 1)
        essential_widgets = [
            *entries,
            *enables,
            *buttons,
            status_labels[0],
        ]
        for widget in essential_widgets:
            label = (
                widget.cget("text")
                if widget.winfo_class() in ("TButton", "TCheckbutton", "TLabel")
                else ""
            )
            self.assertTrue(
                widget.winfo_ismapped(),
                f"{widget.winfo_class()} {label!r} is not mapped",
            )
            self.assertGreater(widget.winfo_width(), 0)
            self.assertGreater(widget.winfo_height(), 0)
            self.assertGreaterEqual(widget.winfo_height(), widget.winfo_reqheight())
            self.assertGreaterEqual(widget.winfo_rooty(), dialog.winfo_rooty())
            self.assertLessEqual(
                widget.winfo_rooty() + widget.winfo_height(),
                dialog.winfo_rooty() + dialog.winfo_height(),
            )

        boss_url = "https://discord.com/api/webhooks/123/boss-token"
        castle_url = "https://discord.com/api/webhooks/456/castle-token"
        entries[0].insert(0, boss_url)
        entries[1].insert(0, castle_url)
        test_buttons[0].invoke()
        test_buttons[1].invoke()
        self.assertEqual(
            app.test_discord_webhook.call_args_list,
            [call("boss", boss_url), call("castle", castle_url)],
        )
        enables[0].invoke()
        save_button.invoke()
        app.save_discord_settings.assert_called_once_with(
            True,
            boss_url,
            False,
            castle_url,
            dialog,
        )

    def test_select_client_dialog_opens_without_error(self):
        import tkinter as tk

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk unavailable: {exc}")
        self.addCleanup(root.destroy)
        root.geometry("220x100+0+0")
        root.deiconify()
        root.update()
        dpi_scale = root.winfo_fpixels("1i") / 96
        root.tk.call(
            "tk",
            "scaling",
            root.winfo_fpixels("1i") / 72
            * ui_scale_for_screen(
                root.winfo_screenwidth(),
                root.winfo_screenheight(),
                dpi_scale,
            ),
        )
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.root = root
        app.selected_window = None
        app.monitoring = False
        fake = {
            "hwnd": 0x1234,
            "pid": 99,
            "title": "Ragnarok : Zero Global",
            "monitor_device": "\\\\.\\DISPLAY1",
            "geometry": WindowGeometry(0x1234, (0, 0, 1924, 1260), (0, 0, 1924, 1260)),
        }
        with patch("boss_timer_final.WindowFinder.list_game_windows", return_value=[fake]), \
                patch("boss_timer_final.get_window_work_area", return_value=(0, 0, 500, 320)):
            app.select_window()
            root.update()
        dialogs = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
        self.assertEqual(len(dialogs), 1)
        dialog = dialogs[0]
        dialog_hwnd = get_root_window_handle(dialog.winfo_id())
        bounds = get_window_geometry(dialog_hwnd).physical_bounds
        self.assertGreaterEqual(bounds[0], 0)
        self.assertGreaterEqual(bounds[1], 0)
        self.assertLessEqual(bounds[2], 500)
        self.assertLessEqual(bounds[3], 320)
        buttons = []
        client_trees = []

        def find_confirm_button(widget):
            if widget.winfo_class() == "TButton":
                if widget.cget("text") == "Use Selected Client":
                    buttons.append(widget)
            if widget.winfo_class() == "Treeview":
                client_trees.append(widget)
            for child in widget.winfo_children():
                find_confirm_button(child)

        find_confirm_button(dialog)
        self.assertEqual(len(client_trees), 1)
        self.assertEqual(client_trees[0].get_children(), ("0",))
        self.assertEqual(len(buttons), 1)
        self.assertTrue(buttons[0].winfo_ismapped())
        self.assertLessEqual(
            buttons[0].winfo_rooty() + buttons[0].winfo_height(),
            dialog.winfo_rooty() + dialog.winfo_height(),
        )
        self.assertIsNone(app.selected_window)
        self.assertFalse(app.monitoring)
        dialogs[0].destroy()

    def test_character_region_is_fixed_client_pixels_for_any_window_size(self):
        # The in-game label does not scale with window size; a proportional
        # region missed it on non-1080p windows (e.g. 1924x1260).
        self.assertEqual(CHARACTER_REGION, (22, 26, 120, 42))
        geometry = WindowGeometry(1, (0, 0, 1924, 1260), (0, 0, 1924, 1260))
        self.assertEqual(
            region_to_frame_bbox(geometry, (1924, 1260), CHARACTER_REGION),
            (22, 26, 120, 42),
        )

    def test_ocr_scale_tracks_crop_height_and_mask_gate_never_exceeds_base(self):
        self.assertEqual(ocr_scale_for_height(16), 4)
        self.assertEqual(ocr_scale_for_height(4), 8)
        self.assertEqual(min_mask_pixels((405, 1728)), 80)
        self.assertEqual(min_mask_pixels((1000, 3000)), 80)
        self.assertLess(min_mask_pixels((270, 1152)), 80)

    def test_always_on_top_setting_round_trips(self):
        path = os.path.join(tempfile.mkdtemp(), "s.json")
        self.addCleanup(shutil.rmtree, os.path.dirname(path))
        self.assertEqual(load_settings(path), {})
        settings = {
            "always_on_top": True,
            "boss_discord_enabled": True,
            "boss_discord_webhook_url": (
                "https://discord.com/api/webhooks/123/boss-token"
            ),
            "castle_discord_enabled": False,
            "castle_discord_webhook_url": "",
        }
        save_settings(settings, path)
        self.assertEqual(load_settings(path), settings)

    def test_toggle_warns_when_settings_cannot_be_saved(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.root = Mock()
        app.pin_var = Mock(get=Mock(return_value=True))
        app.settings = {}
        with patch("boss_timer_final.save_settings", side_effect=OSError("denied")), \
                patch("boss_timer_final.messagebox") as box:
            app.toggle_always_on_top()
        app.root.attributes.assert_called_with("-topmost", True)
        box.showwarning.assert_called_once()

    def test_discord_settings_preserve_existing_local_preferences(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.settings = {
            "always_on_top": True,
            "other_setting": "keep",
            "discord_enabled": True,
            "discord_webhook_url": "legacy-url",
        }
        app._set_discord_status = Mock()
        boss_url = "https://discord.com/api/webhooks/123456/boss-token"
        castle_url = "https://discord.com/api/webhooks/654321/castle-token"

        with patch("boss_timer_final.save_settings") as save:
            app.save_discord_settings(True, boss_url, False, castle_url)

        saved = save.call_args.args[0]
        self.assertEqual(saved["always_on_top"], True)
        self.assertEqual(saved["other_setting"], "keep")
        self.assertTrue(saved["boss_discord_enabled"])
        self.assertEqual(saved["boss_discord_webhook_url"], boss_url)
        self.assertFalse(saved["castle_discord_enabled"])
        self.assertEqual(saved["castle_discord_webhook_url"], castle_url)
        self.assertNotIn("discord_enabled", saved)
        self.assertNotIn("discord_webhook_url", saved)
        app._set_discord_status.assert_called_once_with(
            "Auto posts on: Boss."
        )

    def test_invalid_discord_settings_are_not_saved_or_echoed(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.settings = {"always_on_top": True}
        secret_url = "https://example.com/api/webhooks/123/token"

        with patch("boss_timer_final.save_settings") as save, \
                patch("boss_timer_final.messagebox") as box:
            app.save_discord_settings(True, secret_url, False, "")

        save.assert_not_called()
        box.showerror.assert_called_once()
        self.assertNotIn(secret_url, str(box.showerror.call_args))

    def test_auto_notifications_route_to_their_own_webhook(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        boss_url = "https://discord.com/api/webhooks/123/boss-token"
        castle_url = "https://discord.com/api/webhooks/456/castle-token"
        app.settings = {
            "boss_discord_enabled": True,
            "boss_discord_webhook_url": boss_url,
            "castle_discord_enabled": True,
            "castle_discord_webhook_url": castle_url,
        }
        app._submit_discord = Mock()
        payload = {"content": "snapshot", "allowed_mentions": {"parse": []}}

        app._queue_discord_notification(payload, "boss")
        app._queue_discord_notification(payload, "castle")

        self.assertEqual(
            app._submit_discord.call_args_list,
            [
                call(boss_url, payload, "boss"),
                call(castle_url, payload, "castle"),
            ],
        )

        app.settings["castle_discord_enabled"] = False
        app._submit_discord.reset_mock()
        app._queue_discord_notification(payload, "castle")
        app._submit_discord.assert_not_called()

    def test_manual_boss_snapshot_ignores_auto_toggle_and_preserves_state(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        respawn_at = datetime(2026, 12, 28, 21, 0)
        record = make_kill_record(datetime(2026, 12, 28, 19, 5), "pk")
        app.kill_log = {"Orc Hero": {"pk": record}}
        app.bosses = ["Orc Hero"]
        app.settings = {
            "boss_discord_enabled": False,
            "boss_discord_webhook_url": (
                "https://discord.com/api/webhooks/123/boss-token"
            ),
        }
        app._submit_discord = Mock()
        app._set_discord_status = Mock()
        app.last_detected_timer = ("Orc Hero", "pk")
        app.last_detection_time = datetime(2026, 12, 28, 19, 5)
        original_log = {"Orc Hero": {"pk": dict(record)}}

        app.send_latest_boss_info()

        app._submit_discord.assert_called_once()
        url, payloads, kind = app._submit_discord.call_args.args
        self.assertEqual(kind, "boss_manual")
        self.assertEqual(
            url,
            "https://discord.com/api/webhooks/123/boss-token",
        )
        self.assertIn("Latest boss timer snapshot", payloads[0]["content"])
        self.assertIn("Orc Hero (PK)", payloads[0]["content"])
        self.assertNotIn("Boss kill:", payloads[0]["content"])
        self.assertEqual(app.kill_log, original_log)
        self.assertEqual(app.last_detected_timer, ("Orc Hero", "pk"))

    def test_manual_castle_snapshot_uses_known_owners_and_unknowns(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.woe_owners = {"Holy Shadow": "Guardians"}
        app.settings = {
            "castle_discord_enabled": False,
            "castle_discord_webhook_url": (
                "https://discord.com/api/webhooks/456/castle-token"
            ),
        }
        app._submit_discord = Mock()
        app._set_discord_status = Mock()
        original_owners = dict(app.woe_owners)

        app.send_latest_castle_info()

        app._submit_discord.assert_called_once()
        url, payloads, kind = app._submit_discord.call_args.args
        self.assertEqual(kind, "castle_manual")
        self.assertEqual(
            url,
            "https://discord.com/api/webhooks/456/castle-token",
        )
        content = "\n".join(payload["content"] for payload in payloads)
        self.assertIn("Holy Shadow: Guardians", content)
        self.assertIn("Bamboo Groove Hill: Unknown", content)
        self.assertNotIn("ownership changed", content)
        self.assertEqual(app.woe_owners, original_owners)

    def test_manual_send_reports_missing_channel_webhook(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.kill_log = {}
        app.bosses = ["Orc Hero"]
        app.settings = {
            "boss_discord_enabled": False,
            "boss_discord_webhook_url": "",
        }
        app._submit_discord = Mock(
            side_effect=WebhookError("Enter a Discord webhook URL.")
        )
        app._discord_delivery_result = Mock()

        app.send_latest_boss_info()

        app._discord_delivery_result.assert_called_once()
        kind, succeeded, message = app._discord_delivery_result.call_args.args
        self.assertEqual(kind, "boss_manual")
        self.assertFalse(succeeded)
        self.assertIn("webhook URL", message)


    def test_load_migrates_alpha6_webhook_settings_to_both_channels(self):
        legacy = {
            "discord_enabled": True,
            "discord_webhook_url": (
                "https://discord.com/api/webhooks/123/legacy-token"
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "settings.json")
            for existing_channel_settings in (
                {},
                {
                    "boss_discord_enabled": False,
                    "boss_discord_webhook_url": "",
                    "castle_discord_enabled": False,
                    "castle_discord_webhook_url": "",
                },
            ):
                with self.subTest(
                    existing_channel_settings=existing_channel_settings
                ):
                    with open(path, "w", encoding="utf-8") as settings_file:
                        json.dump(
                            {**legacy, **existing_channel_settings},
                            settings_file,
                        )

                    migrated = load_settings(path)

                    self.assertTrue(migrated["boss_discord_enabled"])
                    self.assertEqual(
                        migrated["boss_discord_webhook_url"],
                        legacy["discord_webhook_url"],
                    )
                    self.assertTrue(migrated["castle_discord_enabled"])
                    self.assertEqual(
                        migrated["castle_discord_webhook_url"],
                        legacy["discord_webhook_url"],
                    )

    def test_alpha6_webhook_settings_keep_both_event_routes(self):
        url = "https://discord.com/api/webhooks/123/legacy-token"
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "settings.json")
            with open(path, "w", encoding="utf-8") as settings_file:
                json.dump(
                    {
                        "discord_enabled": True,
                        "discord_webhook_url": url,
                    },
                    settings_file,
                )
            app = BossRespawnTimer.__new__(BossRespawnTimer)
            app.settings = load_settings(path)

        app._submit_discord = Mock()
        payload = {"content": "event"}
        app._queue_discord_notification(payload, "boss")
        app._queue_discord_notification(payload, "castle")

        self.assertEqual(
            app._submit_discord.call_args_list,
            [
                call(url, payload, "boss"),
                call(url, payload, "castle"),
            ],
        )

    def test_load_preserves_explicit_split_webhook_settings(self):
        settings = {
            "discord_enabled": True,
            "discord_webhook_url": (
                "https://discord.com/api/webhooks/123/legacy-token"
            ),
            "boss_discord_enabled": False,
            "boss_discord_webhook_url": "",
            "castle_discord_enabled": True,
            "castle_discord_webhook_url": (
                "https://discord.com/api/webhooks/456/castle-token"
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "settings.json")
            with open(path, "w", encoding="utf-8") as settings_file:
                json.dump(settings, settings_file)

            migrated = load_settings(path)

        self.assertFalse(migrated["boss_discord_enabled"])
        self.assertEqual(migrated["boss_discord_webhook_url"], "")
        self.assertTrue(migrated["castle_discord_enabled"])
        self.assertEqual(
            migrated["castle_discord_webhook_url"],
            settings["castle_discord_webhook_url"],
        )

        partial_settings = {
            "discord_enabled": True,
            "discord_webhook_url": (
                "https://discord.com/api/webhooks/123/legacy-token"
            ),
            "boss_discord_enabled": False,
            "boss_discord_webhook_url": "",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "settings.json")
            with open(path, "w", encoding="utf-8") as settings_file:
                json.dump(partial_settings, settings_file)

            migrated = load_settings(path)

        self.assertFalse(migrated["boss_discord_enabled"])
        self.assertEqual(migrated["boss_discord_webhook_url"], "")
        self.assertTrue(migrated["castle_discord_enabled"])
        self.assertEqual(
            migrated["castle_discord_webhook_url"],
            partial_settings["discord_webhook_url"],
        )

class AnnouncementDetectionTests(unittest.TestCase):
    def setUp(self):
        self.geometry = WindowGeometry(
            hwnd=1,
            physical_bounds=(0, 0, 1000, 700),
            logical_bounds=(0, 0, 1000, 700),
        )
        self.app = BossRespawnTimer.__new__(BossRespawnTimer)
        self.app.bosses = ["Amon Ra", "Baphomet", "Orc Hero"]

    def make_wrapped_gold_banner(self):
        frame = Image.new("RGB", (1000, 700), (55, 70, 80))
        draw = ImageDraw.Draw(frame, "RGBA")
        draw.rounded_rectangle(
            (70, 48, 930, 245),
            radius=8,
            fill=(22, 20, 25, 235),
        )
        font = ImageFont.load_default(size=18)
        lines = WRAPPED_PVP_ANNOUNCEMENT.splitlines()
        for index, line in enumerate(lines):
            draw.text(
                (95, 65 + index * 36),
                line,
                font=font,
                fill=(220, 155, 65, 255),
            )
        return frame

    def test_top_center_region_includes_a_wrapped_banner(self):
        region = announcement_region_for_window(self.geometry)
        self.assertEqual(region, (50, 18, 950, 280))

        crop = capture_frame_region(
            self.make_wrapped_gold_banner(),
            self.geometry,
            region,
        )
        self.assertEqual(crop.size, (900, 262))

    def test_gold_mask_and_multiline_ocr_detect_pvp_boss(self):
        crop = capture_frame_region(
            self.make_wrapped_gold_banner(),
            self.geometry,
            announcement_region_for_window(self.geometry),
        )
        with patch(
            "boss_timer_final.pytesseract.image_to_string",
            return_value=WRAPPED_PVP_ANNOUNCEMENT,
        ) as ocr:
            result = self.app.detect_announcement(crop)

        self.assertEqual(result, ("Orc Hero", "pk"))
        ocr.assert_called_once()
        self.assertGreater(np.count_nonzero(ocr.call_args.args[0]), 80)
        self.assertIn("--psm 6", ocr.call_args.kwargs["config"])

    @unittest.skipUnless(
        shutil.which(pytesseract.pytesseract.tesseract_cmd),
        "Tesseract is required for the synthetic OCR integration test",
    )
    def test_real_ocr_recognizes_the_wrapped_gold_banner(self):
        crop = capture_frame_region(
            self.make_wrapped_gold_banner(),
            self.geometry,
            announcement_region_for_window(self.geometry),
        )

        self.assertEqual(
            self.app.detect_announcement(crop),
            ("Orc Hero", "pk"),
        )

    def test_non_gold_pixels_do_not_trigger_ocr(self):
        crop = Image.new("RGB", (900, 262), (30, 30, 35))
        with patch("boss_timer_final.pytesseract.image_to_string") as ocr:
            self.assertIsNone(self.app.detect_announcement(crop))
        ocr.assert_not_called()

    def test_multiline_announcement_parser_maps_pvp_to_pk(self):
        self.assertEqual(
            self.app.parse_announcement(WRAPPED_PVP_ANNOUNCEMENT),
            ("Orc Hero", "pk"),
        )

    def test_normal_announcement_maps_to_normal_timer(self):
        self.assertEqual(
            self.app.parse_announcement(
                "Scouting Team Report! Breaking news! Orc Hero, the strongest "
                "boss in Normal, has been defeated by adventurers."
            ),
            ("Orc Hero", "normal"),
        )

    def test_gold_mask_ocr_reads_woe_announcement_for_shared_routing(self):
        crop = capture_frame_region(
            self.make_wrapped_gold_banner(),
            self.geometry,
            announcement_region_for_window(self.geometry),
        )
        with patch(
            "boss_timer_final.pytesseract.image_to_string",
            return_value=WOE_ANNOUNCEMENT,
        ) as ocr:
            text = self.app.extract_announcement_text(crop)

        self.assertEqual(text, WOE_ANNOUNCEMENT)
        self.assertIsNone(self.app.parse_announcement(text))
        self.assertEqual(
            parse_woe_announcement(text),
            ("Monk", "Holy Shadow", "Greenwood Lake"),
        )
        ocr.assert_called_once()

    def test_woe_parser_accepts_wrapped_sample_and_rejects_non_control_text(self):
        wrapped = "Guild [Monk]\nhas taken control of 'Holy Shadow'\nin [Greenwood Lake]."
        self.assertEqual(
            parse_woe_announcement(wrapped),
            ("Monk", "Holy Shadow", "Greenwood Lake"),
        )
        self.assertEqual(
            parse_woe_announcement(
                "Guild (Manki] has taken control of \ufffdHoly Shadow\ufffd "
                "in [Greenwood Lake]."
            ),
            ("Manki", "Holy Shadow", "Greenwood Lake"),
        )
        self.assertIsNone(parse_woe_announcement("Guild [Monk] is attacking Holy Shadow"))

    def test_open_woe_castle_names_and_ocr_variants_are_canonicalized(self):
        self.assertEqual(len(WOE_CASTLE_NAMES), 10)
        for castle in WOE_CASTLE_NAMES:
            with self.subTest(castle=castle):
                self.assertEqual(normalize_woe_castle_name(castle.lower()), castle)

        self.assertEqual(normalize_woe_castle_name("Fadharidh"), "Fadhgridh")
        self.assertEqual(normalize_woe_castle_name("Skaqul"), "Skoegul")
        self.assertEqual(normalize_woe_castle_name("Scar 7 lace"), "Scarlet Palace")
        self.assertIsNone(normalize_woe_castle_name("Unknown Fortress"))
        self.assertEqual(
            parse_woe_announcement(
                "Guild [Owner] has taken control of 'Fadharidh' in (Valkyrie Realm)"
            ),
            ("Owner", "Fadhgridh", "Valkyrie Realm"),
        )
        self.assertIsNone(
            parse_woe_announcement(
                "Guild [Owner] has taken control of 'Unknown Fortress' "
                "in [Prontera]; Bamboo Groove Hill"
            )
        )

    def test_woe_cards_track_current_guild_per_castle(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.woe_castles = {castle: Mock() for castle in WOE_CASTLE_NAMES}
        app.woe_owners = {}
        app.save_castle_owners = Mock()
        app.settings = {}
        app.woe_status = Mock()

        app.log_woe_event("Monk", "Holy Shadow", "Greenwood Lake")
        app.log_woe_event("Monk", "Holy Shadow", "Greenwood Lake")
        app.log_woe_event("Monk", "Holy Shadow", "Greenwood Lab")
        app.log_woe_event("Guardians", "Holy Shadow", "Greenwood Lab")
        app.log_woe_event("Guardians", "Bamboo Groove Hill", "Greenwood Lake")

        app.woe_castles["Holy Shadow"].configure.assert_called_with(
            text="Guardians",
            foreground="#f2f5f7",
        )
        app.woe_castles["Bamboo Groove Hill"].configure.assert_called_once_with(
            text="Guardians",
            foreground="#f2f5f7",
        )
        app.woe_status.configure.assert_called_with(
            text=ANY,
            foreground="green",
        )
        self.assertEqual(app.woe_status.configure.call_count, 3)

    def test_woe_cards_coalesce_clear_ocr_variants_of_unique_castle_names(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.woe_castles = {castle: Mock() for castle in WOE_CASTLE_NAMES}
        app.woe_owners = {}
        app.save_castle_owners = Mock()
        app.settings = {}
        app.woe_status = Mock()

        app.log_woe_event("Guild A", "Scarlet Palace", "Greenwood Lake")
        app.log_woe_event("Guild B", "Scar 7 lace", "Greenwood Lab")
        app.log_woe_event("Guild C", "Skaqul", "Valkyrie Realm")

        app.woe_castles["Scarlet Palace"].configure.assert_called_with(
            text="Guild B",
            foreground="#f2f5f7",
        )
        app.woe_castles["Skoegul"].configure.assert_called_once_with(
            text="Guild C",
            foreground="#f2f5f7",
        )

    def test_only_confirmed_castle_owner_changes_are_queued_once(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.woe_castles = {castle: Mock() for castle in WOE_CASTLE_NAMES}
        app.woe_owners = {}
        app.save_castle_owners = Mock()
        app.woe_status = Mock()
        app.settings = {
            "castle_discord_enabled": True,
            "castle_discord_webhook_url": "local",
        }
        app._queue_discord_notification = Mock()

        app.log_woe_event("Guild B", "Bamboo Groove Hill", "Greenwood Lake")
        app.log_woe_event("Monk", "Holy Shadow", "Greenwood Lake")
        app.log_woe_event("Monk", "Holy Shadow", "Greenwood Lake")
        app.log_woe_event("  monk ", "Holy Shadow", "OCR location text")
        app.log_woe_event("Guardians", "Holy Shadow", "Greenwood Lake")
        app.log_woe_event("Guardians", "Holy Shadow", "Greenwood Lake")

        app._queue_discord_notification.assert_called_once()
        payloads = app._queue_discord_notification.call_args.args[0]
        content = "\n".join(payload["content"] for payload in payloads)
        self.assertIn("Castle ownership changed: Holy Shadow | Monk -> Guardians", content)
        self.assertIn("Current castle owners", content)
        self.assertIn("Holy Shadow: Guardians", content)
        self.assertIn("Bamboo Groove Hill: Guild B", content)
        self.assertIn(f"{WOE_CASTLE_NAMES[0]}: Unknown", content)
        positions = [content.index(f"{castle}: ") for castle in WOE_CASTLE_NAMES]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("Greenwood", content)
        self.assertNotIn("OCR", content)


class CaptureFallbackTests(unittest.TestCase):
    def test_covered_screen_fallback_never_sends_pixels_to_ocr(self):
        class FakeLabel:
            def __init__(self):
                self.values = {}

            def config(self, **values):
                self.values.update(values)

        class FakeRoot:
            def after(self, _delay, callback):
                callback()

        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.root = FakeRoot()
        app.selected_window = {"hwnd": 1, "pid": 2}
        app.monitoring = True
        app.monitoring_label = FakeLabel()
        app.char_label = FakeLabel()
        app.announce_label = FakeLabel()
        app.extract_text = Mock()
        app.detect_announcement = Mock()
        app.monitor_state_last_saved = float("inf")
        geometry = WindowGeometry(1, (0, 0, 1920, 1080), (0, 0, 1920, 1080))

        def stop_monitoring(_delay):
            app.monitoring = False

        with (
            patch("boss_timer_final.is_valid_game_window", return_value=True),
            patch(
                "boss_timer_final.WindowsGraphicsCapture",
                side_effect=RuntimeError("unavailable"),
            ),
            patch("boss_timer_final.get_window_geometry", return_value=geometry),
            patch("boss_timer_final.find_occluding_window", return_value="Browser"),
            patch("boss_timer_final.time.sleep", side_effect=stop_monitoring),
        ):
            app.monitor_screen()

        app.extract_text.assert_not_called()
        app.detect_announcement.assert_not_called()
        self.assertIn("covered by Browser", app.monitoring_label.values["text"])


if __name__ == "__main__":
    unittest.main()
