"""Notification channels: web push, ntfy, Pushover, email, and the console.

Every channel implements `Notifier.send(title, body)`. `make_notifier()`
builds whatever `notifications.services` lists; with more than one, a
notification counts as delivered if any channel takes it. The console is a
stand-in for having no channel, so next to a real one it doesn't count.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Sequence

from ..config import NotificationConfig
from .base import NotificationError, Notifier
from .console import ConsoleNotifier
from .email import EmailNotifier
from .ntfy import NtfyNotifier
from .pushover import PushoverNotifier
from .web_push import (
    WebPushNotifier,
    generate_vapid_keys,
    normalize_vapid_private_key,
)

__all__ = [
    "ConsoleNotifier",
    "EmailNotifier",
    "MultiNotifier",
    "NotificationError",
    "Notifier",
    "NtfyNotifier",
    "PushoverNotifier",
    "WebPushNotifier",
    "generate_vapid_keys",
    "make_notifier",
    "normalize_vapid_private_key",
    "send_to_each",
]

logger = logging.getLogger("nightcool.notifier")


class MultiNotifier(Notifier):
    """Fan one notification out to several channels.

    A channel that fails is logged and skipped; the send as a whole only
    fails if nobody got the message, and is then tried again next time.
    """

    name = "multi"

    def __init__(self, notifiers: Sequence[Notifier]) -> None:
        self.notifiers = list(notifiers)

    def send(self, title: str, body: str) -> None:
        delivered, problems = send_to_each(self, title, body)
        if not delivered:
            raise NotificationError("; ".join(problems) or "no notification channels configured")


def send_to_each(notifier: Notifier, title: str, body: str) -> tuple[list[str], list[str]]:
    """Send on every channel of `notifier`. Returns the names of those that
    took it, and what went wrong with the others."""
    channels = notifier.notifiers if isinstance(notifier, MultiNotifier) else [notifier]
    delivered: list[str] = []
    problems: list[str] = []
    for channel in channels:
        try:
            channel.send(title, body)
            delivered.append(channel.name)
        except Exception as e:  # noqa: BLE001 — isolate channels from each other.
            logger.warning("%s notification failed: %s", channel.name, e)
            problems.append(f"{channel.name}: {e}")
    if problems and all(name == ConsoleNotifier.name for name in delivered):
        # Printing to the log always works. Nobody was told anything.
        delivered = []
    return delivered, problems


class _Unusable(Notifier):
    """Stands in for a channel whose settings are incomplete, so that it
    fails on its own instead of taking the others down with it."""

    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason

    def send(self, title: str, body: str) -> None:
        raise NotificationError(self.reason)


def _build_one(
    service: str,
    cfg: NotificationConfig,
    state_path: Path | None,
    subscription_loader: Callable[[], list[dict[str, Any]]] | None,
    prune_subscription: Callable[[str], None] | None,
) -> Notifier:
    if service == "ntfy":
        if not cfg.ntfy_topic:
            raise ValueError("notifications.ntfy_topic is required for the ntfy channel")
        return NtfyNotifier(cfg.ntfy_topic, cfg.ntfy_server)
    if service == "pushover":
        if not (cfg.pushover_user_key and cfg.pushover_app_token):
            raise ValueError(
                "notifications.pushover_user_key and pushover_app_token are required "
                "for the pushover channel"
            )
        return PushoverNotifier(cfg.pushover_user_key, cfg.pushover_app_token)
    if service == "web_push":
        if not cfg.web_push:
            raise ValueError("notifications.web_push section required for the web_push channel")
        if state_path is None:
            raise ValueError("state_path required to build a WebPushNotifier")
        return WebPushNotifier(
            cfg.web_push,
            state_path,
            subscription_loader=subscription_loader,
            prune_subscription=prune_subscription,
        )
    if service == "email":
        if not cfg.email:
            raise ValueError("notifications.email section required for the email channel")
        return EmailNotifier(cfg.email)
    return ConsoleNotifier()


def make_notifier(
    cfg: NotificationConfig,
    *,
    state_path: Path | None = None,
    subscription_loader: Callable[[], list[dict[str, Any]]] | None = None,
    prune_subscription: Callable[[str], None] | None = None,
    strict: bool = True,
) -> Notifier:
    """Construct the notifier(s) named in config.

    A channel with required settings missing raises ValueError. With
    `strict=False` it only fails when something is sent, so the channels
    that are complete go on working.
    """
    built: list[Notifier] = []
    for service in cfg.services or ["console"]:
        try:
            built.append(
                _build_one(service, cfg, state_path, subscription_loader, prune_subscription)
            )
        except ValueError as e:
            if strict:
                raise
            built.append(_Unusable(service, str(e)))
    return built[0] if len(built) == 1 else MultiNotifier(built)
