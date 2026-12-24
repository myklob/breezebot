"""Print notifications to stdout."""
from __future__ import annotations

from .base import Notifier


class ConsoleNotifier(Notifier):
    """Just print. Useful for dev and for `nightcool check` output."""

    name = "console"

    def send(self, title: str, body: str) -> None:
        print(f"[{title}] {body}")
