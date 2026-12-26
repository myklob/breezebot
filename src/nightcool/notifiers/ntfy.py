"""ntfy.sh notifications."""
from __future__ import annotations

import httpx

from .base import HTTP_TIMEOUT_S, NotificationError, Notifier


class NtfyNotifier(Notifier):
    """ntfy.sh — pick any topic string, install the app, subscribe to it."""

    name = "ntfy"

    def __init__(self, topic: str, server: str = "https://ntfy.sh") -> None:
        self.topic = topic
        self.server = server.rstrip("/")

    def send(self, title: str, body: str) -> None:
        r = httpx.post(
            f"{self.server}/{self.topic}",
            content=body.encode("utf-8"),
            # httpx only sends ASCII header values; ntfy accepts RFC 2047 for anything else.
            headers={"Title": _header_safe(title), "Tags": "house"},
            timeout=HTTP_TIMEOUT_S,
        )
        if not r.is_success:
            # Not raise_for_status(): its message has the topic in it, and
            # whoever knows the topic can read along.
            raise NotificationError(f"the ntfy server returned HTTP {r.status_code}")


def _header_safe(text: str) -> str:
    try:
        text.encode("ascii")
        return text
    except UnicodeEncodeError:
        import base64

        return "=?UTF-8?B?" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "?="
