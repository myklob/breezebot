"""Browser / PWA push via VAPID."""
from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from ..config import WebPushConfig
from .base import HTTP_TIMEOUT_S, NotificationError, Notifier


logger = logging.getLogger("nightcool.notifier")

# How long a push service should hold a message for a phone that's offline.
# An "open the windows" that arrives the next afternoon is worse than none.
PUSH_TTL_S = 4 * 60 * 60


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def normalize_vapid_private_key(key: str) -> str:
    """Return a VAPID private key in the form pywebpush accepts.

    pywebpush takes the key as unpadded base64url (the raw 32-byte scalar,
    or DER) and cannot read PEM text. Earlier versions of
    `nightcool web-push-keys` printed PEM, so accept that too and convert.
    """
    text = key.strip()
    if "-----BEGIN" not in text:
        return "".join(text.split())
    from cryptography.hazmat.primitives import serialization

    private_key = serialization.load_pem_private_key(text.encode("ascii"), password=None)
    scalar = private_key.private_numbers().private_value  # type: ignore[union-attr]
    return _b64url(scalar.to_bytes(32, "big"))


def generate_vapid_keys() -> tuple[str, str]:
    """Generate a fresh VAPID keypair as (public, private), both base64url.

    The public key is the uncompressed P-256 point the browser Push API
    expects as `applicationServerKey`; the private key is the raw 32-byte
    scalar, which is what pywebpush wants and fits on one YAML line.
    """
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    numbers = key.private_numbers()
    public = numbers.public_numbers
    point = b"\x04" + public.x.to_bytes(32, "big") + public.y.to_bytes(32, "big")
    return _b64url(point), _b64url(numbers.private_value.to_bytes(32, "big"))


class WebPushNotifier(Notifier):
    """Browser/PWA push via VAPID.

    Reads the current subscription list on every send so browsers that
    subscribed since startup also get pings. Subscriptions the push service
    reports as gone (404/410) are removed via `prune_subscription`.
    """

    name = "web_push"

    def __init__(
        self,
        cfg: WebPushConfig,
        state_path: Path,
        *,
        subscription_loader: Callable[[], list[dict[str, Any]]] | None = None,
        prune_subscription: Callable[[str], None] | None = None,
    ) -> None:
        if not (cfg.vapid_public_key and cfg.vapid_private_key):
            raise ValueError("web_push.vapid_public_key and vapid_private_key are required")
        self.cfg = cfg
        self.state_path = Path(state_path)
        self._loader = subscription_loader
        self._pruner = prune_subscription
        self._private_key = normalize_vapid_private_key(cfg.vapid_private_key)

    def _load(self) -> list[dict[str, Any]]:
        if self._loader is not None:
            return self._loader()
        if not self.state_path.exists():
            return []
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        return list(data.get("push_subscriptions", []))

    def send(self, title: str, body: str) -> None:
        try:
            from pywebpush import WebPushException, webpush
        except ImportError as e:  # pragma: no cover — pywebpush is in pyproject deps.
            raise NotificationError("pywebpush is not installed") from e

        subs = self._load()
        if not subs:
            raise NotificationError(
                "no browser has subscribed to push yet (open the app and enable notifications)"
            )
        payload = json.dumps({"title": title, "body": body})
        delivered = 0
        for sub in subs:
            endpoint = sub.get("endpoint")
            try:
                webpush(
                    subscription_info=sub,
                    data=payload,
                    vapid_private_key=self._private_key,
                    # pywebpush adds `aud`/`exp` to this dict; give it its own.
                    vapid_claims={"sub": self.cfg.vapid_subject},
                    ttl=PUSH_TTL_S,
                    headers={"Urgency": "high"},
                    # Without this a push service that stops answering stops
                    # the poll loop too, for every channel.
                    timeout=HTTP_TIMEOUT_S,
                )
                delivered += 1
            except WebPushException as e:
                status = getattr(e.response, "status_code", None)
                if status in (404, 410) and self._pruner is not None and endpoint:
                    logger.info("Pruning a subscription that is gone from %s", _host(endpoint))
                    self._pruner(endpoint)
                else:
                    logger.warning("web push failed for %s: %s", _host(endpoint), e)
            except Exception as e:  # noqa: BLE001 — one bad subscription must not stop the rest.
                logger.warning("web push failed for %s: %s", _host(endpoint), _reason(e, endpoint))
        if not delivered:
            raise NotificationError("web push could not be delivered to any subscribed browser")


def _host(endpoint: Any) -> str:
    """The push service. The rest of the address belongs to one browser."""
    return urlsplit(str(endpoint)).hostname or "an unusable address"


def _reason(e: Exception, endpoint: Any) -> str:
    path = urlsplit(str(endpoint)).path
    return str(e).replace(path, "/…") if len(path) > 1 else str(e)
