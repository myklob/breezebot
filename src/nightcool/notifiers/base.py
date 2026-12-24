"""The notifier interface."""
from __future__ import annotations

from abc import ABC, abstractmethod


HTTP_TIMEOUT_S = 10.0


class NotificationError(RuntimeError):
    """A notification could not be delivered to anyone."""


class Notifier(ABC):
    """Send one notification. Raises if it could not be delivered at all,
    so the caller knows not to count the user as told."""

    name: str = "notifier"

    @abstractmethod
    def send(self, title: str, body: str) -> None:
        ...
