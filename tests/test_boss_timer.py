from datetime import datetime, timedelta
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import pytesseract

from boss_timer_final import (
    BossRespawnTimer,
    RESPAWN_TIMES,
    announcement_region_for_window,
    build_respawn_queue,
    fit_window_to_screen,
    make_kill_record,
    migrate_kill_log,
    normalize_character_ocr,
    normalize_woe_castle_name,
    parse_kill_record,
    parse_woe_announcement,
    timer_display_values,
    WOE_CASTLE_NAMES,
)
from window_capture import WindowGeometry, capture_frame_region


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
        self.order = []
        self.next_id = 1

    def insert(self, _parent, _index, values):
        item_id = f"row-{self.next_id}"
        self.next_id += 1
        self.rows[item_id] = values
        index = _index if isinstance(_index, int) else len(self.order)
        self.order.insert(index, item_id)
        self.updates.append((item_id, values))
        return item_id

    def item(self, item_id, option=None, values=None):
        if values is not None:
            self.rows[item_id] = values
            self.updates.append((item_id, values))
        elif option == "values":
            return self.rows[item_id]

    def move(self, item_id, parent, index):
        self.order.remove(item_id)
        self.order.insert(index, item_id)
        self.moves.append((item_id, parent, index))

    def delete(self, item_id):
        del self.rows[item_id]
        self.order.remove(item_id)

    def get_children(self):
        return list(self.order)


class KillLogTests(unittest.TestCase):
    def make_app(self, timers, bosses=None):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.kill_log = {"Amon Ra": timers}
        app.bosses = bosses or ["Amon Ra"]
        app.tree_items = {}
        app.tree = FakeTree()
        app.queue_status = Mock()
        return app

    def test_incomplete_persisted_record_is_hidden_and_preserved(self):
        record = {"respawn_time": "2999-01-01T00:00:00"}
        app = self.make_app({"normal": record})

        app.refresh_respawn_queue()

        self.assertEqual(app.kill_log["Amon Ra"]["normal"], record)
        self.assertEqual(app.tree.rows, {})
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
            ("AFTER", "Amon Ra", "Normal", normal_record["respawn_time"][11:16], "2:55"),
            values,
        )
        self.assertIn(
            ("NEXT", "Amon Ra", "PK", pk_record["respawn_time"][11:16], "1:55"),
            values,
        )
        app.refresh_respawn_queue()
        self.assertEqual(len(app.tree.rows), 2)
        self.assertEqual(
            app.queue_status.configure.call_args.kwargs["text"],
            "0 ready | 2 upcoming",
        )

    def test_normal_and_pk_kills_use_separate_exact_duration_records(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.kill_log = {}
        app.tree_items = {"Amon Ra": "row-1"}
        app.tree = FakeTree()
        app.save_kill_log = Mock()
        app.root = Mock()
        app.last_detected_timer = None
        app.last_detection_time = None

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
            ("11:59", "0:00"),
        )
        self.assertEqual(
            timer_display_values(pk_record, "pk", now),
            ("13:55", "1:55"),
        )

    def test_positive_countdown_rounds_up_and_expired_countdown_is_zero(self):
        now = datetime(2026, 1, 1, 12, 0)
        timer = {
            "last_kill": now.isoformat(),
            "respawn_time": (now + timedelta(seconds=1)).isoformat(),
            "map_type": "pk",
        }

        self.assertEqual(timer_display_values(timer, "pk", now), ("12:00", "0:01"))
        self.assertEqual(
            timer_display_values(timer, "pk", now + timedelta(seconds=2)),
            ("12:00", "0:00"),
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
                ("READY", "Baphomet", "Normal", "0:00"),
                ("NEXT", "Amon Ra", "Normal", "0:05"),
                ("AFTER", "Amon Ra", "PK", "0:15"),
                ("#3", "Orc Lord", "PK", "0:15"),
                ("#4", "Maya", "Normal", "0:20"),
            ],
        )

    def test_repeated_banner_refreshes_deduplication_window(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
        app.last_detected_timer = ("Orc Hero", "pk")
        app.last_detection_time = datetime.now() - timedelta(seconds=9)
        app.save_kill_log = Mock()
        app.root = Mock()
        app.kill_log = {"Orc Hero": {"pk": make_kill_record(datetime.now(), "pk")}}

        previous_detection = app.last_detection_time
        app.log_boss_kill("Orc Hero", "pk")

        app.save_kill_log.assert_not_called()
        self.assertGreater(app.last_detection_time, previous_detection)

    def test_different_map_type_for_same_boss_is_not_debounced(self):
        app = BossRespawnTimer.__new__(BossRespawnTimer)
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
        self.assertEqual(fit_window_to_screen(640, 480), (608, 448))

    def test_initial_geometry_uses_compact_preferred_size_on_larger_display(self):
        self.assertEqual(fit_window_to_screen(2560, 1440), (760, 700))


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
                "Scouting Team Report! Orc Hero was defeated."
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
        app.last_woe_event = None
        app.last_woe_detection_time = None
        app.woe_castles = {castle: Mock() for castle in WOE_CASTLE_NAMES}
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
        app.last_woe_event = None
        app.last_woe_detection_time = None
        app.woe_castles = {castle: Mock() for castle in WOE_CASTLE_NAMES}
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
