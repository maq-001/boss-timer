import io
import json
import socket
import threading
import unittest
from datetime import datetime
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch

from discord_webhook import (
    DiscordWebhookWorker,
    DISCORD_USER_AGENT,
    MAX_CONTENT_LENGTH,
    WebhookError,
    build_boss_payloads,
    build_boss_snapshot_payloads,
    build_castle_change_payloads,
    build_castle_snapshot_payloads,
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
        detected_at = datetime(2026, 12, 28, 12, 30)
        respawn_at = datetime(2026, 12, 28, 14, 25)
        ready_at = datetime(2026, 12, 28, 10, 0)
        payloads = build_boss_payloads(
            "Orc Hero",
            "pk",
            detected_at,
            115,
            respawn_at,
            [
                {
                    "order": "READY",
                    "boss": "Orc Hero",
                    "mode": "Normal",
                    "respawn": "2026-12-28 10:00",
                    "respawn_timestamp": int(ready_at.timestamp()),
                    "remaining": "READY",
                    "ready": True,
                },
                {
                    "order": "NEXT",
                    "boss": "Orc Hero",
                    "mode": "PK",
                    "respawn": "2026-12-28 14:25",
                    "respawn_timestamp": int(respawn_at.timestamp()),
                    "remaining": "01:55",
                    "ready": False,
                },
            ],
        )

        self.assertEqual(len(payloads), 1)
        payload = payloads[0]
        self.assertEqual(set(payload), {"content", "allowed_mentions"})
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertIn("Boss kill: Orc Hero (PK)", payload["content"])
        self.assertIn(
            f"killed <t:{int(detected_at.timestamp())}:F>",
            payload["content"],
        )
        self.assertIn("115m", payload["content"])
        self.assertIn(
            f"ETA <t:{int(respawn_at.timestamp())}:F> "
            f"(<t:{int(respawn_at.timestamp())}:R>)",
            payload["content"],
        )
        self.assertIn("Current respawn queue", payload["content"])
        self.assertIn(
            f"READY | Orc Hero (Normal) | ready since "
            f"<t:{int(ready_at.timestamp())}:F> "
            f"(<t:{int(ready_at.timestamp())}:R>)",
            payload["content"],
        )
        self.assertIn(
            f"NEXT | Orc Hero (PK) | respawns "
            f"<t:{int(respawn_at.timestamp())}:F> "
            f"(<t:{int(respawn_at.timestamp())}:R>)",
            payload["content"],
        )
        self.assertNotIn("character", payload["content"].lower())
        self.assertNotIn("screenshot", payload["content"].lower())
        self.assertNotIn("raw OCR", payload["content"])

    def test_boss_snapshot_uses_timestamps_without_a_fake_kill_event(self):
        respawn_at = datetime(2026, 12, 28, 14, 25)
        payloads = build_boss_snapshot_payloads(
            [
                {
                    "order": "NEXT",
                    "boss": "Orc Hero",
                    "mode": "PK",
                    "respawn_timestamp": int(respawn_at.timestamp()),
                    "ready": False,
                }
            ]
        )

        self.assertEqual(len(payloads), 1)
        content = payloads[0]["content"]
        self.assertIn("Latest boss timer snapshot", content)
        self.assertIn(
            f"respawns <t:{int(respawn_at.timestamp())}:F> "
            f"(<t:{int(respawn_at.timestamp())}:R>)",
            content,
        )
        self.assertNotIn("Boss kill:", content)
        self.assertNotIn("remaining", content)

    def test_boss_snapshot_splits_sequential_messages_without_truncation(self):
        entries = [
            {
                "order": f"#{index + 1}",
                "boss": f"Boss {index:03d}",
                "mode": "Normal",
                "respawn": "2026-12-28 14:25",
                "respawn_timestamp": int(
                    datetime(2026, 12, 28, 14, 25).timestamp()
                ),
                "remaining": "01:55",
                "ready": False,
            }
            for index in range(80)
        ]
        payloads = build_boss_payloads(
            "Orc Hero",
            "normal",
            datetime(2026, 12, 28, 12, 30),
            175,
            datetime(2026, 12, 28, 15, 25),
            entries,
        )

        self.assertGreater(len(payloads), 1)
        self.assertIn("(1/", payloads[0]["content"])
        self.assertIn(f"({len(payloads)}/{len(payloads)})", payloads[-1]["content"])
        content = "\n".join(payload["content"] for payload in payloads)
        for index in range(80):
            self.assertIn(f"Boss {index:03d}", content)
        self.assertTrue(
            all(
                len(payload["content"].encode("utf-16-le")) // 2
                <= MAX_CONTENT_LENGTH
                for payload in payloads
            )
        )

    def test_oversized_snapshot_row_is_rejected_instead_of_truncated(self):
        with self.assertRaisesRegex(WebhookError, "row exceeds the message limit"):
            build_castle_change_payloads(
                "Holy Shadow",
                "Guardians",
                "Monk",
                [("Holy Shadow", "G" * 2100)],
            )

    def test_castle_payload_contains_full_owner_roster(self):
        payloads = build_castle_change_payloads(
            "Holy Shadow",
            "Guardians",
            "Monk",
            [
                ("Holy Shadow", "Guardians"),
                ("Bamboo Groove Hill", "Guild B"),
                ("Scarlet Palace", "Unknown"),
            ],
        )
        payload = payloads[0]

        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertEqual(
            payload["content"],
            "Castle ownership changed: Holy Shadow | Monk -> Guardians\n"
            "Current castle owners\n"
            "Holy Shadow: Guardians\n"
            "Bamboo Groove Hill: Guild B\n"
            "Scarlet Palace: Unknown",
        )
        self.assertNotIn("Greenwood", payload["content"])

    def test_castle_snapshot_marks_unobserved_owners_unknown(self):
        payloads = build_castle_snapshot_payloads(
            [
                ("Holy Shadow", "Guardians"),
                ("Bamboo Groove Hill", None),
            ]
        )

        self.assertEqual(len(payloads), 1)
        content = payloads[0]["content"]
        self.assertIn("Latest observed castle-owner snapshot", content)
        self.assertIn("Holy Shadow: Guardians", content)
        self.assertIn("Bamboo Groove Hill: Unknown", content)
        self.assertNotIn("ownership changed", content)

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
        self.assertEqual(
            request.get_header("User-agent"),
            DISCORD_USER_AGENT,
        )
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), build_test_payload())
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 3)

    def test_post_rejects_oversized_content_before_network(self):
        with patch("discord_webhook.build_opener") as build_opener:
            with self.assertRaisesRegex(WebhookError, "2000-character limit"):
                post_webhook(
                    WEBHOOK_URL,
                    {
                        "content": "x" * (MAX_CONTENT_LENGTH + 1),
                        "allowed_mentions": {"parse": []},
                    },
                )

        build_opener.assert_not_called()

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

    def test_http_error_shows_only_numeric_server_code(self):
        token = "test-placeholder-token"
        response = {
            "code": 50013,
            "message": f"Forbidden for {WEBHOOK_URL}; token={token}",
            "debug": f"raw body containing {WEBHOOK_URL}",
        }
        opener = Mock()
        opener.open.side_effect = HTTPError(
            WEBHOOK_URL,
            403,
            "Forbidden",
            {"Content-Type": "application/json"},
            io.BytesIO(json.dumps(response).encode("utf-8")),
        )
        with patch("discord_webhook.build_opener", return_value=opener):
            with self.assertRaisesRegex(
                WebhookError,
                "returned HTTP 403 \\(response code 50013: Forbidden for "
                "\\[webhook URL redacted\\]; token=\\[redacted\\]\\)",
            ) as raised:
                post_webhook(WEBHOOK_URL, build_test_payload())

        message = str(raised.exception)
        self.assertNotIn(WEBHOOK_URL, message)
        self.assertNotIn(token, message)
        self.assertNotIn("raw body", message)

    def test_timeout_reports_only_exception_type_without_url_or_token(self):
        token = "test-placeholder-token"
        opener = Mock()
        opener.open.side_effect = TimeoutError(
            f"request timed out for {WEBHOOK_URL}; token={token}"
        )
        with patch("discord_webhook.build_opener", return_value=opener):
            with self.assertRaises(WebhookError) as raised:
                post_webhook(WEBHOOK_URL, build_test_payload())

        message = str(raised.exception)
        self.assertEqual(
            message,
            "Discord webhook request failed or timed out (TimeoutError).",
        )
        self.assertNotIn(WEBHOOK_URL, message)
        self.assertNotIn(token, message)
        self.assertNotIn("request timed out", message)

    def test_url_error_reports_only_exception_type_without_details(self):
        token = "test-placeholder-token"
        reason = socket.gaierror(
            -2,
            f"temporary resolution detail for {WEBHOOK_URL}; token={token}",
        )
        opener = Mock()
        opener.open.side_effect = URLError(reason)
        with patch("discord_webhook.build_opener", return_value=opener):
            with self.assertRaises(WebhookError) as raised:
                post_webhook(WEBHOOK_URL, build_test_payload())

        message = str(raised.exception)
        self.assertEqual(
            message,
            "Discord webhook request failed or timed out (URLError (gaierror)).",
        )
        self.assertNotIn(WEBHOOK_URL, message)
        self.assertNotIn(token, message)
        self.assertNotIn("temporary resolution detail", message)

    def test_url_error_with_text_reason_does_not_expose_details(self):
        token = "test-placeholder-token"
        reason = f"failed to reach {WEBHOOK_URL}; token={token}"
        opener = Mock()
        opener.open.side_effect = URLError(reason)
        with patch("discord_webhook.build_opener", return_value=opener):
            with self.assertRaises(WebhookError) as raised:
                post_webhook(WEBHOOK_URL, build_test_payload())

        message = str(raised.exception)
        self.assertEqual(
            message,
            "Discord webhook request failed or timed out (URLError).",
        )
        self.assertNotIn(WEBHOOK_URL, message)
        self.assertNotIn(token, message)
        self.assertNotIn(reason, message)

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

    def test_worker_posts_snapshot_parts_sequentially_and_reports_once(self):
        results = []
        completed = threading.Event()
        payloads = (
            {"content": "part 1", "allowed_mentions": {"parse": []}},
            {"content": "part 2", "allowed_mentions": {"parse": []}},
        )

        with patch("discord_webhook.post_webhook") as post:
            def on_result(kind, succeeded, message):
                results.append((kind, succeeded, message))
                completed.set()

            worker = DiscordWebhookWorker(
                on_result
            )
            worker.submit(WEBHOOK_URL, payloads, "boss")
            self.assertTrue(completed.wait(2))
            worker.close()

        self.assertEqual(
            [call.args[1] for call in post.call_args_list],
            list(payloads),
        )
        self.assertEqual(
            results,
            [("boss", True, "Discord update sent in 2 messages.")],
        )

    def test_worker_reports_partial_snapshot_failure_without_retrying(self):
        results = []
        completed = threading.Event()
        payloads = tuple(
            {"content": f"part {index}", "allowed_mentions": {"parse": []}}
            for index in range(1, 4)
        )

        def on_result(kind, succeeded, message):
            results.append((kind, succeeded, message))
            completed.set()

        with patch(
            "discord_webhook.post_webhook",
            side_effect=[
                None,
                WebhookError("Discord webhook request failed or timed out."),
            ],
        ) as post:
            worker = DiscordWebhookWorker(on_result)
            worker.submit(WEBHOOK_URL, payloads, "castle")
            self.assertTrue(completed.wait(2))
            worker.close()

        self.assertEqual(post.call_count, 2)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0:2], ("castle", False))
        self.assertIn("1 of 3 messages", results[0][2])
        self.assertNotIn(WEBHOOK_URL, results[0][2])


if __name__ == "__main__":
    unittest.main()
