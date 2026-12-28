"""Safe, opt-in Discord webhook delivery for boss timer summaries."""

import http.client
import json
import queue
import re
import threading
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


WEBHOOK_PATH = re.compile(r"^/api/webhooks/\d+/[A-Za-z0-9._-]+$")
DEFAULT_TIMEOUT = 5
MAX_PENDING_POSTS = 8


class WebhookError(Exception):
    """A safe-to-display webhook configuration or delivery error."""


def validate_webhook_url(url):
    """Return a valid Discord webhook URL without including it in errors."""
    if (
        not isinstance(url, str)
        or not url
        or url != url.strip()
        or any(character.isspace() for character in url)
        or "?" in url
        or "#" in url
    ):
        raise WebhookError("Enter a Discord webhook URL.")

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise WebhookError("Use a valid HTTPS Discord webhook URL.") from None

    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname != "discord.com"
        or port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not WEBHOOK_PATH.fullmatch(parsed.path)
    ):
        raise WebhookError(
            "Use an HTTPS Discord webhook URL on discord.com."
        )
    return url


def _format_local_time(value):
    if not isinstance(value, datetime):
        raise WebhookError("Boss event time is invalid.")
    if value.tzinfo is not None:
        value = value.astimezone()
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _escape_discord_text(value):
    value = " ".join(value.split()).replace("@", "@\u200b")
    return re.sub(r"([\\*_~`|>])", r"\\\1", value)


def build_boss_payload(
    boss_name,
    map_type,
    detected_at,
    respawn_minutes,
    respawn_at,
):
    """Build a message from the explicitly allowed boss timer fields."""
    if not isinstance(boss_name, str) or not boss_name.strip():
        raise WebhookError("Boss name is invalid.")
    if map_type not in ("normal", "pk"):
        raise WebhookError("Boss map type is invalid.")
    if not isinstance(respawn_minutes, int) or respawn_minutes <= 0:
        raise WebhookError("Boss respawn duration is invalid.")

    mode = "Normal" if map_type == "normal" else "PK"
    content = (
        f"Boss detected: {_escape_discord_text(boss_name.strip())}\n"
        f"Mode: {mode}\n"
        f"Detected: {_format_local_time(detected_at)} (local)\n"
        f"Respawn: {respawn_minutes} minutes\n"
        f"Estimated respawn: {_format_local_time(respawn_at)} (local)"
    )
    return {"content": content, "allowed_mentions": {"parse": []}}


def build_test_payload():
    return {
        "content": "MaqTools-RO Discord webhook test",
        "allowed_mentions": {"parse": []},
    }


def build_castle_change_payload(castle, new_owner, previous_owner):
    """Build a message from an observed owner transition only."""
    if not isinstance(castle, str) or not castle.strip():
        raise WebhookError("Castle name is invalid.")
    if not isinstance(new_owner, str) or not new_owner.strip():
        raise WebhookError("Castle owner is invalid.")
    if not isinstance(previous_owner, str) or not previous_owner.strip():
        raise WebhookError("Previous castle owner is invalid.")

    content = (
        "Castle ownership changed\n"
        f"Castle: {_escape_discord_text(castle.strip())}\n"
        f"New owner: {_escape_discord_text(new_owner.strip())}\n"
        f"Previous owner: {_escape_discord_text(previous_owner.strip())}"
    )
    return {"content": content, "allowed_mentions": {"parse": []}}


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def post_webhook(url, payload, timeout=DEFAULT_TIMEOUT):
    """Post one JSON payload; never follow redirects or expose URL details."""
    validate_webhook_url(url)
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = build_opener(_NoRedirectHandler)

    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.getcode()
            if not 200 <= status < 300:
                raise WebhookError(
                    f"Discord webhook returned HTTP {status}."
                )
    except HTTPError as error:
        if 300 <= error.code < 400:
            raise WebhookError("Discord webhook redirect was refused.") from None
        raise WebhookError(
            f"Discord webhook returned HTTP {error.code}."
        ) from None
    except (URLError, TimeoutError, OSError, http.client.HTTPException):
        raise WebhookError(
            "Discord webhook request failed or timed out."
        ) from None


class DiscordWebhookWorker:
    """Serialize webhook posts off the caller thread with bounded backlog."""

    def __init__(self, on_result, timeout=DEFAULT_TIMEOUT, max_pending=MAX_PENDING_POSTS):
        self._on_result = on_result
        self._timeout = timeout
        self._queue = queue.Queue(maxsize=max_pending)
        self._stopping = threading.Event()
        self._submit_lock = threading.Lock()
        self._thread = None

    def submit(self, url, payload, kind="event"):
        validate_webhook_url(url)
        with self._submit_lock:
            if self._stopping.is_set():
                raise WebhookError("Discord webhook sender is shutting down.")
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run,
                    name="discord-webhook-sender",
                    daemon=True,
                )
                self._thread.start()
            try:
                self._queue.put_nowait((url, payload, kind))
            except queue.Full:
                raise WebhookError(
                    "Discord webhook queue is full; try again later."
                ) from None

    def close(self):
        with self._submit_lock:
            self._stopping.set()

    def _run(self):
        while not self._stopping.is_set():
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                return

            url, payload, kind = item
            try:
                post_webhook(url, payload, timeout=self._timeout)
            except WebhookError as error:
                self._on_result(kind, False, str(error))
            else:
                self._on_result(kind, True, "Discord webhook sent.")
