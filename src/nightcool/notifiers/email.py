"""Email notifications over SMTP."""
from __future__ import annotations

import smtplib
from email.message import EmailMessage
from typing import Any, Callable

from ..config import EmailConfig
from .base import HTTP_TIMEOUT_S, Notifier


class EmailNotifier(Notifier):
    """Plain-text email through any SMTP server.

    A backup channel: mail can sit in a queue for minutes, so don't rely on
    it alone for "close the windows, it's raining".
    """

    name = "email"

    def __init__(
        self,
        cfg: EmailConfig,
        *,
        smtp_factory: Callable[..., Any] = smtplib.SMTP,
    ) -> None:
        missing = [k for k in ("smtp_host", "from_addr", "to_addr") if not getattr(cfg, k)]
        if missing:
            raise ValueError(f"notifications.email is missing: {', '.join(missing)}")
        self.cfg = cfg
        self._smtp_factory = smtp_factory

    def send(self, title: str, body: str) -> None:
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = self.cfg.from_addr
        msg["To"] = self.cfg.to_addr
        msg.set_content(body)
        with self._smtp_factory(self.cfg.smtp_host, self.cfg.smtp_port, timeout=HTTP_TIMEOUT_S) as smtp:
            if self.cfg.starttls:
                smtp.starttls()
            if self.cfg.username:
                smtp.login(self.cfg.username, self.cfg.password or "")
            smtp.send_message(msg)
