"""Safe, opt-in Discord webhook delivery for boss timer summaries."""

import http.client
import json
import queue
import re
import threading
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


WEBHOOK_PATH = re.compile(r"^/api/webhooks/\d+/[A-Za-z0-9._-]+$")
WEBHOOK_URL_IN_MESSAGE = re.compile(
    r"https?://[^\s\"'<>]*/api/webhooks/\d+/[A-Za-z0-9._~-]+"
    r"(?:[?#][^\s\"'<>]*)?",
    re.IGNORECASE,
)
WEBHOOK_PATH_IN_MESSAGE = re.compile(
    r"/api/webhooks/\d+/[A-Za-z0-9._~-]+(?:[?#][^\s\"'<>]*)?",
    re.IGNORECASE,
)
DEFAULT_TIMEOUT = 5
MAX_PENDING_POSTS = 8
MAX_CONTENT_LENGTH = 2000
DISCORD_USER_AGENT = (
    "DiscordBot (https://github.com/maq-001/boss-timer, 0.1.0-alpha.6)"
)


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


def _format_discord_timestamp(value, style):
    if not isinstance(value, datetime):
        raise WebhookError("Boss event time is invalid.")
    if value.tzinfo is not None:
        value = value.astimezone()
    return f"<t:{int(value.timestamp())}:{style}>"


def _escape_discord_text(value):
    value = " ".join(value.split()).replace("@", "@\u200b")
    return re.sub(r"([\\*_~`|>])", r"\\\1", value)


def _discord_length(value):
    return len(value.encode("utf-16-le")) // 2


def _snapshot_payloads(event_title, section_title, rows):
    rows = list(rows)
    if not rows:
        rows = ["No recorded entries."]

    def pack_rows(suffix_reserve=0):
        header_length = _discord_length(event_title + "\n" + section_title)
        max_body_length = MAX_CONTENT_LENGTH - header_length - suffix_reserve
        if max_body_length < 2:
            raise WebhookError("Discord update header exceeds the message limit.")

        chunks = []
        current = []
        current_length = 1
        for row in rows:
            row_length = _discord_length(row)
            if row_length + 1 > max_body_length:
                raise WebhookError("A Discord update row exceeds the message limit.")
            if current and current_length + row_length + 1 > max_body_length:
                chunks.append(current)
                current = []
                current_length = 1
            current.append(row)
            current_length += row_length + 1
        if current:
            chunks.append(current)
        return chunks

    chunks = pack_rows()
    if len(chunks) > 1:
        chunks = pack_rows(_discord_length(" (999/999)"))

    payloads = []
    for index, chunk in enumerate(chunks, 1):
        section = section_title
        if len(chunks) > 1:
            section = f"{section_title} ({index}/{len(chunks)})"
        content = f"{event_title}\n{section}\n" + "\n".join(chunk)
        if _discord_length(content) > MAX_CONTENT_LENGTH:
            raise WebhookError("Discord update exceeds the message limit.")
        payloads.append({
            "content": content,
            "allowed_mentions": {"parse": []},
        })
    return tuple(payloads)


def _format_boss_respawn_rows(respawn_queue):
    if not isinstance(respawn_queue, (list, tuple)):
        raise WebhookError("Boss respawn queue is invalid.")

    rows = []
    for entry in respawn_queue:
        if not isinstance(entry, dict):
            raise WebhookError("Boss respawn queue is invalid.")
        row_boss = entry.get("boss")
        row_mode = entry.get("mode")
        order = entry.get("order")
        timestamp = entry.get("respawn_timestamp")
        ready = entry.get("ready")
        if (
            not isinstance(row_boss, str)
            or not row_boss.strip()
            or row_mode not in ("Normal", "PK")
            or not isinstance(order, str)
            or not isinstance(timestamp, int)
            or isinstance(timestamp, bool)
            or not isinstance(ready, bool)
        ):
            raise WebhookError("Boss respawn queue is invalid.")
        time_tags = f"<t:{timestamp}:F> (<t:{timestamp}:R>)"
        detail = "ready since" if ready else "respawns"
        rows.append(
            f"{order} | {_escape_discord_text(row_boss)} ({row_mode}) | "
            f"{detail} {time_tags}"
        )
    return rows


def build_boss_payloads(
    boss_name,
    map_type,
    detected_at,
    respawn_minutes,
    respawn_at,
    respawn_queue,
):
    """Build event details and the current recorded respawn queue snapshot."""
    if not isinstance(boss_name, str) or not boss_name.strip():
        raise WebhookError("Boss name is invalid.")
    if map_type not in ("normal", "pk"):
        raise WebhookError("Boss map type is invalid.")
    if not isinstance(respawn_minutes, int) or respawn_minutes <= 0:
        raise WebhookError("Boss respawn duration is invalid.")
    if not isinstance(respawn_queue, (list, tuple)):
        raise WebhookError("Boss respawn queue is invalid.")

    mode = "Normal" if map_type == "normal" else "PK"
    event_title = (
        f"Boss kill: {_escape_discord_text(boss_name.strip())} ({mode}) | "
        f"killed {_format_discord_timestamp(detected_at, 'F')} | "
        f"{respawn_minutes}m | ETA {_format_discord_timestamp(respawn_at, 'F')} "
        f"({_format_discord_timestamp(respawn_at, 'R')})"
    )
    rows = _format_boss_respawn_rows(respawn_queue)
    return _snapshot_payloads(
        event_title,
        "Current respawn queue",
        rows,
    )


def build_boss_snapshot_payloads(respawn_queue):
    """Build the current respawn queue without inventing a kill event."""
    return _snapshot_payloads(
        "Latest boss timer snapshot",
        "Current recorded respawn queue",
        _format_boss_respawn_rows(respawn_queue),
    )


def build_test_payload():
    return {
        "content": "MaqTools-RO Discord webhook test",
        "allowed_mentions": {"parse": []},
    }


def _format_castle_roster_rows(owners):
    if not isinstance(owners, (list, tuple)):
        raise WebhookError("Castle roster is invalid.")
    rows = []
    for entry in owners:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            raise WebhookError("Castle roster is invalid.")
        castle_name, owner = entry
        if not isinstance(castle_name, str) or not castle_name.strip():
            raise WebhookError("Castle roster is invalid.")
        if owner is None or (isinstance(owner, str) and not owner.strip()):
            owner = "Unknown"
        if not isinstance(owner, str):
            raise WebhookError("Castle roster is invalid.")
        rows.append(
            f"{_escape_discord_text(castle_name.strip())}: "
            f"{_escape_discord_text(owner.strip())}"
        )
    return rows


def build_castle_change_payloads(castle, new_owner, previous_owner, owners):
    """Build an owner transition message and the current castle roster."""
    if not isinstance(castle, str) or not castle.strip():
        raise WebhookError("Castle name is invalid.")
    if not isinstance(new_owner, str) or not new_owner.strip():
        raise WebhookError("Castle owner is invalid.")
    if not isinstance(previous_owner, str) or not previous_owner.strip():
        raise WebhookError("Previous castle owner is invalid.")
    event_title = (
        f"Castle ownership changed: {_escape_discord_text(castle.strip())} | "
        f"{_escape_discord_text(previous_owner.strip())} -> "
        f"{_escape_discord_text(new_owner.strip())}"
    )
    return _snapshot_payloads(
        event_title,
        "Current castle owners",
        _format_castle_roster_rows(owners),
    )


def build_castle_snapshot_payloads(owners):
    """Build a roster snapshot without inventing an ownership change."""
    return _snapshot_payloads(
        "Latest observed castle-owner snapshot",
        "Current castle owners",
        _format_castle_roster_rows(owners),
    )


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def _sanitize_server_message(message, url):
    if not isinstance(message, str):
        return None
    token = urlsplit(url).path.rsplit("/", 1)[-1]
    message = unquote(message)
    message = re.sub(
        re.escape(url),
        "[webhook URL redacted]",
        message,
        flags=re.IGNORECASE,
    )
    message = WEBHOOK_URL_IN_MESSAGE.sub(
        "[webhook URL redacted]",
        message,
    )
    message = WEBHOOK_PATH_IN_MESSAGE.sub(
        "[webhook URL redacted]",
        message,
    )
    if token:
        message = re.sub(
            re.escape(token),
            "[redacted]",
            message,
            flags=re.IGNORECASE,
        )
    message = "".join(
        character if character.isprintable() else " "
        for character in message
    )
    message = " ".join(message.split())
    message = message[:200]
    if (
        url.casefold() in message.casefold()
        or (token and re.search(re.escape(token), message, re.IGNORECASE))
    ):
        return None
    return message or None


def _server_error_details(error, url):
    try:
        response = json.loads(error.read(8192))
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return None, None
    if not isinstance(response, dict):
        return None, None
    code = response.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        code = None
    message = _sanitize_server_message(response.get("message"), url)
    return code, message


def post_webhook(url, payload, timeout=DEFAULT_TIMEOUT):
    """Post one JSON payload; never follow redirects or expose URL details."""
    validate_webhook_url(url)
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("content"), str)
        or _discord_length(payload["content"]) > MAX_CONTENT_LENGTH
    ):
        raise WebhookError("Discord webhook message exceeds the 2000-character limit.")
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": DISCORD_USER_AGENT,
        },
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
        response_code, response_message = _server_error_details(error, url)
        details = []
        if response_code is not None:
            details.append(f"response code {response_code}")
        if response_message:
            details.append(response_message)
        detail = f" ({': '.join(details)})" if details else ""
        raise WebhookError(
            f"Discord webhook returned HTTP {error.code}{detail}."
        ) from None
    except (
        URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
    ) as error:
        diagnostic = type(error).__name__
        if isinstance(error, URLError) and isinstance(error.reason, BaseException):
            diagnostic += f" ({type(error.reason).__name__})"
        raise WebhookError(
            "Discord webhook request failed or timed out "
            f"({diagnostic})."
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
        if isinstance(payload, dict):
            payloads = (payload,)
        elif isinstance(payload, (list, tuple)) and payload:
            payloads = tuple(payload)
        else:
            raise WebhookError("Discord webhook message is invalid.")
        for item in payloads:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("content"), str)
                or _discord_length(item["content"]) > MAX_CONTENT_LENGTH
            ):
                raise WebhookError(
                    "Discord webhook message exceeds the 2000-character limit."
                )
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
                self._queue.put_nowait((url, payloads, kind))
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

            url, payloads, kind = item
            sent_count = 0
            for payload in payloads:
                try:
                    post_webhook(url, payload, timeout=self._timeout)
                except WebhookError as error:
                    if len(payloads) == 1:
                        message = str(error)
                    else:
                        message = (
                            f"Discord update stopped after {sent_count} of "
                            f"{len(payloads)} messages: {error}"
                        )
                    self._on_result(kind, False, message)
                    break
                sent_count += 1
            else:
                message = (
                    "Discord webhook sent."
                    if len(payloads) == 1
                    else f"Discord update sent in {len(payloads)} messages."
                )
                self._on_result(kind, True, message)
