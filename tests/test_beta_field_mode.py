import inspect
import unittest
from unittest.mock import Mock, patch

import boss_timer_final as timer


class BetaFieldModeTests(unittest.TestCase):
    def test_beta_brand_has_no_automatic_client_selection(self):
        source = inspect.getsource(timer.BossRespawnTimer.__init__)

        self.assertIn(
            'self.root.title("MaqTools-RO Beta 1.1")',
            source,
        )
        self.assertNotIn("select_test_target", source)
        self.assertFalse(hasattr(timer, "TEST_TARGET_PID"))
        self.assertTrue(callable(timer.BossRespawnTimer.select_window))

    def test_monitoring_requires_a_selected_client(self):
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.selected_window = None
        app.monitoring = False

        with (
            patch.object(timer.messagebox, "showerror") as showerror,
            patch.object(timer.threading, "Thread") as thread,
        ):
            app.toggle_monitoring()

        showerror.assert_called_once()
        thread.assert_not_called()
        self.assertFalse(app.monitoring)

    def test_monitoring_starts_after_explicit_selection(self):
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.selected_window = {"pid": 123, "hwnd": 456}
        app.monitoring = False
        app.monitoring_label = Mock()
        app.monitor_btn = Mock()
        app.last_monitoring_stopped_at = None
        app.monitoring_gap_message = ""
        app.monitor_gap_label = Mock()
        app._save_monitoring_state = Mock()

        with patch.object(timer.threading, "Thread") as thread:
            app.toggle_monitoring()

        self.assertTrue(app.monitoring)
        thread.assert_called_once()
        thread.return_value.start.assert_called_once()

    def test_enabled_notifications_use_normal_queue_without_network(self):
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.settings = {
            "boss_discord_enabled": True,
            "boss_discord_webhook_url": (
                "https://discord.com/api/webhooks/12345/placeholder"
            ),
        }
        app._submit_discord = Mock()
        payload = [{"content": "local queue-only test"}]

        app._queue_discord_notification(payload, "boss")

        app._submit_discord.assert_called_once_with(
            app.settings["boss_discord_webhook_url"],
            payload,
            "boss",
        )

    def test_discord_settings_test_uses_mocked_dispatch(self):
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        app.discord_dialog = None
        app._submit_discord = Mock()
        app._set_discord_status = Mock()
        test_url = "https://discord.com/api/webhooks/12345/placeholder"
        test_payload = [{"content": "mocked test"}]

        with patch.object(timer, "build_test_payload", return_value=test_payload):
            app.test_discord_webhook("boss", test_url)

        app._submit_discord.assert_called_once_with(
            test_url,
            test_payload,
            "boss_test",
        )

    def test_latest_boss_and_castle_snapshots_use_mocked_dispatch(self):
        app = timer.BossRespawnTimer.__new__(timer.BossRespawnTimer)
        test_url = "https://discord.com/api/webhooks/12345/placeholder"
        app.settings = {
            "boss_discord_webhook_url": test_url,
            "castle_discord_webhook_url": test_url,
        }
        app.kill_log = {}
        app.bosses = []
        app.woe_owners = {}
        app._submit_discord = Mock()
        app._set_discord_status = Mock()
        app._discord_delivery_result = Mock()

        app.send_latest_boss_info()
        app.send_latest_castle_info()

        self.assertEqual(app._submit_discord.call_count, 2)
        self.assertEqual(app._submit_discord.call_args_list[0].args[0], test_url)
        self.assertEqual(app._submit_discord.call_args_list[0].args[2], "boss_manual")
        self.assertEqual(app._submit_discord.call_args_list[1].args[0], test_url)
        self.assertEqual(
            app._submit_discord.call_args_list[1].args[2],
            "castle_manual",
        )

    def test_discord_controls_are_wired_in_the_ui(self):
        source = inspect.getsource(timer.BossRespawnTimer.create_ui)

        self.assertIn('text="Discord settings"', source)
        self.assertIn("command=self.open_discord_settings", source)
        self.assertIn('text="Send latest to Discord"', source)
        self.assertIn("command=self.send_latest_boss_info", source)
        self.assertIn("command=self.send_latest_castle_info", source)

    def test_boss_tab_uses_compact_controls_and_scrollable_content(self):
        source = inspect.getsource(timer.BossRespawnTimer.create_ui)
        queue_tree = source.split("self.tree = ttk.Treeview(", 1)[1].split(
            "self.tree.tag_configure(",
            1,
        )[0]
        refresh_source = inspect.getsource(
            timer.BossRespawnTimer.refresh_respawn_queue
        )

        self.assertIn("self.boss_canvas", source)
        self.assertIn("self.boss_content", source)
        self.assertIn("self.manual_boss_save_button", source)
        self.assertIn("self.send_boss_info_button", source)
        self.assertNotIn("yscrollcommand", queue_tree)
        self.assertIn(
            "self.tree.configure(height=max(2, len(ordered_item_ids)))",
            refresh_source,
        )
        self.assertNotIn('text="Window"', source)
        self.assertNotIn('text="Monitoring"', source)
        self.assertNotIn('text="Detection Status"', source)


if __name__ == "__main__":
    unittest.main()
