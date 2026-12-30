import json
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import boss_timer_final as timer


class FakeTree:
    def __init__(self):
        self.items = {}
        self.order = []
        self.headings = {}
        self.options = {}

    def exists(self, item_id):
        return item_id in self.items

    def insert(self, _parent, index, iid=None, values=(), tags=()):
        item_id = iid or f"item-{len(self.items)}"
        self.items[item_id] = {"values": values, "tags": tags}
        self.order.insert(index if isinstance(index, int) else len(self.order), item_id)
        return item_id

    def item(self, item_id, values=None, tags=None):
        if values is not None:
            self.items[item_id]["values"] = values
        if tags is not None:
            self.items[item_id]["tags"] = tags
        return self.items[item_id]

    def move(self, item_id, _parent, index):
        if item_id in self.order:
            self.order.remove(item_id)
        self.order.insert(index, item_id)

    def delete(self, item_id):
        self.items.pop(item_id, None)
        if item_id in self.order:
            self.order.remove(item_id)

    def heading(self, column, **options):
        self.headings[column] = options

    def configure(self, **options):
        self.options.update(options)


class Beta11UpdateTests(unittest.TestCase):
    def test_remaining_time_has_hour_and_minute_units(self):
        killed_at = datetime(2026, 12, 1, 10, 0)
        record = {
            "last_kill": killed_at.isoformat(),
            "respawn_time": (killed_at + timedelta(minutes=187)).isoformat(),
            "respawn_minutes": 187,
        }

        _respawn, remaining = timer.timer_display_values(
            record,
            "normal",
            now=killed_at,
        )

        self.assertEqual(remaining, "3 hr 7 min")

    def test_timezone_label_uses_the_system_local_utc_offset(self):
        local_now = datetime.now().astimezone()
        offset_minutes = int(local_now.utcoffset().total_seconds() // 60)
        sign = "+" if offset_minutes >= 0 else "-"
        hours, minutes = divmod(abs(offset_minutes), 60)

        self.assertEqual(
            timer.local_utc_offset_label(),
            f"UTC{sign}{hours:02d}:{minutes:02d}",
        )

    def test_ui_scale_shrinks_with_the_window_and_has_a_readable_floor(self):
        self.assertEqual(timer.ui_resize_scale(800, 600, 800, 600), 1.0)
        self.assertEqual(timer.ui_resize_scale(800, 600, 400, 300), 0.7)
        self.assertEqual(timer.ui_resize_scale(800, 600, 700, 500), 500 / 600)

    def test_initial_window_height_respects_small_display_bounds(self):
        width, height = timer.fit_window_to_screen(
            1024,
            600,
            dpi_scale=1.0,
            margin=32,
            minimum_height=220,
        )

        self.assertLessEqual(height, 568)
        self.assertGreaterEqual(height, 220)

    def test_monitoring_gap_reports_local_span_and_duration(self):
        end = datetime.now().astimezone().replace(second=0, microsecond=0)
        start = end - timedelta(hours=2, minutes=5)

        message = timer.format_monitoring_gap(start, end)

        self.assertIn("Missed announcements", message)
        self.assertIn("2 hr 5 min", message)
        self.assertIn(timer.local_utc_offset_label(start), message)
        self.assertIn(timer.local_utc_offset_label(end), message)

    def test_interrupted_monitoring_is_recovered_from_last_heartbeat(self):
        stopped_at = datetime.now().astimezone() - timedelta(hours=1)
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.monitor_state_lock = threading.Lock()
        app.monitoring = False
        app.last_monitoring_stopped_at = None
        app.monitoring_gap_message = ""

        with TemporaryDirectory() as directory:
            state_path = Path(directory) / "monitoring_state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "active": True,
                        "last_heartbeat": stopped_at.isoformat(),
                        "stopped_at": None,
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(timer, "MONITORING_STATE_FILE", str(state_path)):
                app._load_monitoring_state()

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertFalse(saved_state["active"])
        self.assertEqual(
            datetime.fromisoformat(saved_state["stopped_at"]),
            stopped_at,
        )
        self.assertIn("Missed announcements", app.monitoring_gap_message)

    def test_clean_stop_is_persisted_for_the_next_launch(self):
        stopped_at = datetime.now().astimezone() - timedelta(hours=1)
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.monitor_state_lock = threading.Lock()
        app.last_monitoring_stopped_at = None

        with TemporaryDirectory() as directory:
            state_path = Path(directory) / "monitoring_state.json"
            with patch.object(timer, "MONITORING_STATE_FILE", str(state_path)):
                app._save_monitoring_state(False, stopped_at)

                restarted = timer.BossRespawnTimer.__new__(
                    timer.BossRespawnTimer
                )
                restarted.monitor_state_lock = threading.Lock()
                restarted.monitoring = False
                restarted.last_monitoring_stopped_at = None
                restarted.monitoring_gap_message = ""
                restarted._load_monitoring_state()

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertFalse(saved_state["active"])
        self.assertEqual(
            datetime.fromisoformat(saved_state["stopped_at"]),
            stopped_at,
        )
        self.assertIn("Missed announcements", restarted.monitoring_gap_message)

    def test_queue_renders_ready_and_waiting_as_separate_sections(self):
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.tree = FakeTree()
        app.tree_items = {}
        app.section_item_ids = {}
        app.queue_status = Mock()
        app.root = Mock()
        app._closing = False
        app._boss_fit_pending = False
        app.kill_log = {}
        app.bosses = []
        entries = [
            {
                "boss": "Alive Boss",
                "map_type": "normal",
                "order": "READY",
                "mode": "Normal",
                "respawn": "10:00",
                "remaining": "0 hr 0 min",
                "ready": True,
            },
            {
                "boss": "Waiting Boss",
                "map_type": "pk",
                "order": "NEXT",
                "mode": "PK",
                "respawn": "11:00",
                "remaining": "1 hr 0 min",
                "ready": False,
            },
        ]

        with patch.object(timer, "build_respawn_queue", return_value=entries):
            app.refresh_respawn_queue()

        self.assertEqual(
            app.tree.order,
            [
                "queue-ready-section",
                "item-1",
                "queue-waiting-section",
                "item-3",
            ],
        )
        self.assertIn("READY / ALIVE", app.tree.items["queue-ready-section"]["values"][1])
        self.assertIn(
            "WAITING TO RESPAWN",
            app.tree.items["queue-waiting-section"]["values"][1],
        )
        self.assertIn(
            timer.local_utc_offset_label(),
            app.tree.headings["Respawn"]["text"],
        )
        self.assertEqual(app.tree.options["height"], 4)


if __name__ == "__main__":
    unittest.main()
