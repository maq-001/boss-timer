import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import boss_timer_final as timer


class ManualOverrideTests(unittest.TestCase):
    def test_manual_boss_correction_replaces_only_same_boss_and_mode(self):
        now = datetime.now().replace(second=0, microsecond=0)
        corrected_time = now - timedelta(minutes=50)
        previous_pk = timer.make_kill_record(
            now - timedelta(minutes=10),
            "pk",
        )
        normal_record = timer.make_kill_record(
            now - timedelta(minutes=70),
            "normal",
        )
        other_boss_record = timer.make_kill_record(
            now - timedelta(minutes=90),
            "pk",
        )
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.bosses = ["Phreeoni", "Orc Hero"]
        app.manual_boss_var = Mock()
        app.manual_boss_var.get.return_value = "Phreeoni"
        app.manual_map_var = Mock()
        app.manual_map_var.get.return_value = "PK"
        app.manual_kill_time_var = Mock()
        app.manual_kill_time_var.get.return_value = corrected_time.strftime(
            "%Y-%m-%d %H:%M"
        )
        app.kill_log = {
            "Phreeoni": {
                "pk": previous_pk,
                "normal": normal_record,
            },
            "Orc Hero": {"pk": other_boss_record},
        }
        app.kill_log_lock = threading.Lock()
        app.root = Mock()
        app.root.after.side_effect = lambda _delay, callback: callback()
        app.refresh_respawn_queue = Mock()
        app.announce_label = Mock()
        app.raw_announcement_label = Mock()
        app._queue_discord_notification = Mock()

        with tempfile.TemporaryDirectory() as temp_dir:
            log_path = Path(temp_dir) / "kill_log.json"
            with (
                patch.object(timer, "KILL_LOG_FILE", str(log_path)),
                patch.object(timer.messagebox, "showerror") as showerror,
            ):
                app.add_manual_boss_kill()

            expected = timer.make_kill_record(corrected_time, "pk")
            self.assertEqual(app.kill_log["Phreeoni"]["pk"], expected)
            self.assertEqual(app.kill_log["Phreeoni"]["normal"], normal_record)
            self.assertEqual(app.kill_log["Orc Hero"]["pk"], other_boss_record)
            self.assertEqual(
                json.loads(log_path.read_text(encoding="utf-8")),
                app.kill_log,
            )
            app.refresh_respawn_queue.assert_called_once()
            app._queue_discord_notification.assert_not_called()
            showerror.assert_not_called()

    def test_manual_castle_correction_replaces_and_persists_one_castle(self):
        initial_owners = {
            "Kriemhild": "Old Guild",
            "Swanhild": "Unchanged Guild",
        }
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.woe_owners = dict(initial_owners)
        app.woe_castles = {"Kriemhild": Mock()}
        app.woe_status = Mock()
        app.manual_castle_var = Mock()
        app.manual_castle_var.get.return_value = "Kriemhild"
        app.manual_guild_var = Mock()
        app.manual_guild_var.get.return_value = "Correct Guild"
        app._queue_discord_notification = Mock()

        with tempfile.TemporaryDirectory() as temp_dir:
            owners_path = Path(temp_dir) / "castle_owners.json"
            with (
                patch.object(timer, "CASTLE_OWNERS_FILE", str(owners_path)),
                patch.object(timer.messagebox, "showerror") as showerror,
            ):
                app.correct_manual_castle_owner()
                saved = json.loads(owners_path.read_text(encoding="utf-8"))
                restored = timer.BossRespawnTimer.__new__(
                    timer.BossRespawnTimer
                )
                restored.load_castle_owners()

            self.assertEqual(
                app.woe_owners,
                {
                    "Kriemhild": "Correct Guild",
                    "Swanhild": "Unchanged Guild",
                },
            )
            self.assertEqual(saved, app.woe_owners)
            self.assertEqual(restored.woe_owners, app.woe_owners)
            app.woe_castles["Kriemhild"].configure.assert_called_once_with(
                text="Correct Guild",
                foreground="#f2f5f7",
            )
            app.woe_status.configure.assert_called_once()
            app._queue_discord_notification.assert_not_called()
            showerror.assert_not_called()

    def test_ocr_castle_update_persists_without_losing_other_owners(self):
        initial_owners = {
            "Kriemhild": "Old Guild",
            "Swanhild": "Unchanged Guild",
        }
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.woe_owners = dict(initial_owners)
        app.woe_castles = {"Kriemhild": Mock()}
        app.woe_status = Mock()
        app.settings = {"castle_discord_enabled": False}
        app._queue_discord_notification = Mock()

        with tempfile.TemporaryDirectory() as temp_dir:
            owners_path = Path(temp_dir) / "castle_owners.json"
            with patch.object(timer, "CASTLE_OWNERS_FILE", str(owners_path)):
                app.log_woe_event("New Guild", "Kriemhild", "ignored")
                saved = json.loads(owners_path.read_text(encoding="utf-8"))

            self.assertEqual(
                saved,
                {
                    "Kriemhild": "New Guild",
                    "Swanhild": "Unchanged Guild",
                },
            )
            self.assertEqual(app.woe_owners, saved)
            app._queue_discord_notification.assert_not_called()


if __name__ == "__main__":
    unittest.main()
