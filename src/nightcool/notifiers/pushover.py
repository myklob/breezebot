"""Pushover notifications."""
from __future__ import annotations

import httpx

from .base import HTTP_TIMEOUT_S, Notifier


class PushoverNotifier(Notifier):
    """Pushover — needs both an app token and a user key."""

    name = "pushover"

    def __init__(self, user_key: str, app_token: str) -> None:
        self.user_key = user_key
        self.app_token = app_token

    def send(self, title: str, body: str) -> None:
        r = httpx.post(
            "https://api.pushover.net/1/messages.json",
            data={
                "token": self.app_token,
                "user": self.user_key,
                "title": title,
                "message": body,
            },
            timeout=HTTP_TIMEOUT_S,
        )
        r.raise_for_status()
