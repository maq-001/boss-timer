import json
import threading
import unittest
from datetime import datetime
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from discord_webhook import (
    DiscordWebhookWorker,
    WebhookError,
    build_boss_payload,
    build_castle_change_payload,
    build_test_payload,
    post_webhook,
    validate_webhook_url,
)


WEBHOOK_URL = "https://discord.com/api/webhooks/1234567890/test-placeholder-token"


class DiscordWebhookTests(unittest.TestCase):
    def test_only_standard_discord_https_webhook_urls_are_accepted(self):
        self.assertEqual(validate_webhook_url(WEBHOOK_URL), WEBHOOK_URL)
        invalid_urls = (
            "http://discord.com/api/webhooks/1234567890/test-placeholder-token",
            "https://discord.com.evil.example/api/webhooks/1234567890/token",
            "https://discordapp.com/api/webhooks/1234567890/token",
            "https://user@discord.com/api/webhooks/1234567890/token",
            "https://discord.com:443/api/webhooks/1234567890/token",
            "https://discord.com/api/webhooks/1234567890/token?wait=true",
            "https://discord.com/api/webhooks/1234567890/token#fragment",
            "https://discord.com/api/users/@me",
        )
        for url in invalid_urls:
            with self.subTest(url=url), self.assertRaises(WebhookError):
                validate_webhook_url(url)

    def test_boss_payload_contains_only_the_allowlisted_timer_summary(self):
        payload = build_boss_payload(
            "Orc Hero",
            "pk",
            datetime(2026, 12, 28, 12, 30),
            115,
            datetime(2026, 12, 28, 14, 25),
        )

        self.assertEqual(set(payload), {"content", "allowed_mentions"})
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertIn("Boss detected: Orc Hero", payload["content"])
        self.assertIn("Mode: PK", payload["content"])
        self.assertIn("Detected: 2026-12-28 12:30:00 (local)", payload["content"])
        self.assertIn("Respawn: 115 minutes", payload["content"])
        self.assertIn("Estimated respawn: 2026-12-28 14:25:00 (local)", payload["content"])
        self.assertNotIn("character", payload["content"].lower())
        self.assertNotIn("screenshot", payload["content"].lower())
        self.assertNotIn("raw OCR", payload["content"])

    def test_castle_payload_contains_only_actual_change_fields(self):
        payload = build_castle_change_payload(
            "Holy Shadow",
            "Guardians",
            "Monk",
        )

        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertEqual(
            payload["content"],
            "Castle ownership changed\n"
            "Castle: Holy Shadow\n"
            "New owner: Guardians\n"
            "Previous owner: Monk",
        )
        self.assertNotIn("Greenwood", payload["content"])

    def test_test_payload_does_not_contain_the_webhook_url(self):
        self.assertEqual(
            build_test_payload(),
            {
                "content": "MaqTools-RO Discord webhook test",
                "allowed_mentions": {"parse": []},
            },
        )
        self.assertNotIn(WEBHOOK_URL, json.dumps(build_test_payload()))

    def test_post_uses_json_and_disables_redirects(self):
        response = Mock()
        response.getcode.return_value = 204
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = response
        with patch("discord_webhook.build_opener", return_value=opener) as build_opener:
            post_webhook(WEBHOOK_URL, build_test_payload(), timeout=3)

        handler_type = build_opener.call_args.args[0]
        self.assertEqual(handler_type.__name__, "_NoRedirectHandler")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), build_test_payload())
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 3)

    def test_redirect_is_refused_and_error_never_exposes_webhook_url(self):
        opener = Mock()
        opener.open.side_effect = HTTPError(
            WEBHOOK_URL,
            302,
            "Found",
            {},
            None,
        )
        with patch("discord_webhook.build_opener", return_value=opener):
            with self.assertRaisesRegex(WebhookError, "redirect was refused") as raised:
                post_webhook(WEBHOOK_URL, build_test_payload())

        self.assertNotIn(WEBHOOK_URL, str(raised.exception))
        self.assertNotIn("test-placeholder-token", str(raised.exception))

    def test_timeout_is_reported_without_url_or_token(self):
        opener = Mock()
        opener.open.side_effect = TimeoutError("request timed out")
        with patch("discord_webhook.build_opener", return_value=opener):
            with self.assertRaisesRegex(WebhookError, "failed or timed out") as raised:
                post_webhook(WEBHOOK_URL, build_test_payload())

        self.assertNotIn(WEBHOOK_URL, str(raised.exception))
        self.assertNotIn("test-placeholder-token", str(raised.exception))

    def test_worker_posts_off_caller_thread_and_reports_result(self):
        completed = threading.Event()
        results = []
        result_thread_ids = []
        caller_thread_id = threading.get_ident()

        def on_result(kind, succeeded, message):
            results.append((kind, succeeded, message))
            result_thread_ids.append(threading.get_ident())
            completed.set()

        with patch("discord_webhook.post_webhook") as post:
            worker = DiscordWebhookWorker(on_result)
            worker.submit(WEBHOOK_URL, build_test_payload(), "test")
            self.assertTrue(completed.wait(2))
            worker.close()

        post.assert_called_once()
        self.assertEqual(results, [("test", True, "Discord webhook sent.")])
        self.assertNotEqual(result_thread_ids[0], caller_thread_id)


if __name__ == "__main__":
    unittest.main()
