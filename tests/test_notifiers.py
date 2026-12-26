"""Notification channels: VAPID keys, web push, ntfy, Pushover, email, and
fanning out to several at once."""
from __future__ import annotations

import base64
import json
import logging
from email import message_from_bytes
from email import policy as email_policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from nightcool.config import EmailConfig, NotificationConfig, WebPushConfig
from nightcool.notifiers import (
    ConsoleNotifier,
    EmailNotifier,
    MultiNotifier,
    NotificationError,
    Notifier,
    NtfyNotifier,
    PushoverNotifier,
    WebPushNotifier,
    generate_vapid_keys,
    make_notifier,
    normalize_vapid_private_key,
    send_to_each,
)
from nightcool.state import add_subscription, write_state

from .conftest import RecordingNotifier


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def public_point(private_key: ec.EllipticCurvePrivateKey) -> bytes:
    """The uncompressed P-256 point browsers use as `applicationServerKey`."""
    return private_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def old_style_pem(private_key: ec.EllipticCurvePrivateKey) -> str:
    """What `nightcool web-push-keys` used to print: a PKCS8 PEM block."""
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


# ---- VAPID keys ---------------------------------------------------------------------


def test_generated_keys_load_in_py_vapid_and_match_each_other():
    """The regression that broke web push: pywebpush could not parse the
    private key `generate_vapid_keys()` produced."""
    from py_vapid import Vapid

    public, private = generate_vapid_keys()

    vapid = Vapid.from_string(private_key=private)
    assert public_point(vapid.private_key) == b64url_decode(public)


def test_generated_keys_have_the_shape_browsers_and_yaml_expect():
    public, private = generate_vapid_keys()
    point = b64url_decode(public)
    assert len(point) == 65 and point[0] == 0x04      # Uncompressed P-256 point.
    assert len(b64url_decode(private)) == 32          # Raw scalar.
    for key in (public, private):
        assert "=" not in key and "\n" not in key and "-----" not in key
        assert set(key) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def test_each_call_generates_a_new_pair():
    assert generate_vapid_keys() != generate_vapid_keys()


def test_pem_private_key_is_converted_to_what_pywebpush_accepts():
    from py_vapid import Vapid

    original = ec.generate_private_key(ec.SECP256R1())

    normalized = normalize_vapid_private_key(old_style_pem(original))

    assert "-----" not in normalized
    vapid = Vapid.from_string(private_key=normalized)
    assert public_point(vapid.private_key) == public_point(original)


def test_sec1_pem_private_key_is_also_accepted():
    from py_vapid import Vapid

    original = ec.generate_private_key(ec.SECP256R1())
    pem = original.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")

    vapid = Vapid.from_string(private_key=normalize_vapid_private_key(pem))
    assert public_point(vapid.private_key) == public_point(original)


def test_pem_with_a_small_scalar_keeps_its_leading_zeros():
    from py_vapid import Vapid

    small = ec.derive_private_key(0x1234, ec.SECP256R1())
    normalized = normalize_vapid_private_key(old_style_pem(small))
    assert len(b64url_decode(normalized)) == 32
    assert public_point(Vapid.from_string(private_key=normalized).private_key) == public_point(small)


def test_base64url_key_passes_through_with_whitespace_removed():
    _, private = generate_vapid_keys()
    assert normalize_vapid_private_key(private) == private
    # As it might arrive from a wrapped YAML scalar or a careless paste.
    assert normalize_vapid_private_key(f"  {private[:20]}\n   {private[20:]}\n") == private


# ---- web push, with the real pywebpush and only the HTTP POST faked -----------------------


class PushService:
    """Stands in for `requests.post`, which is what pywebpush sends with."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.status_for: dict[str, int] = {}

    def post(self, endpoint: str, **kwargs: Any) -> Any:
        headers = {str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()}
        self.posts.append({
            "endpoint": endpoint, "headers": headers, "data": kwargs.get("data"),
            "timeout": kwargs.get("timeout"),
        })
        status = self.status_for.get(endpoint, 201)

        class Response:
            status_code = status
            reason = "Created" if status == 201 else "Gone"
            text = ""
            headers: dict[str, str] = {}

        return Response()

    @property
    def endpoints(self) -> list[str]:
        return [p["endpoint"] for p in self.posts]


@pytest.fixture
def push_service(monkeypatch) -> PushService:
    import requests

    service = PushService()
    monkeypatch.setattr(requests, "post", service.post)
    return service


class Browser:
    """One subscribed browser: the keys it generated and its subscription."""

    def __init__(self, name: str, host: str = "push.example.com") -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = name.encode().ljust(16, b".")[:16]
        self.endpoint = f"https://{host}/send/{name}"

    @property
    def subscription(self) -> dict[str, Any]:
        return {
            "endpoint": self.endpoint,
            "keys": {"p256dh": b64url(public_point(self.key)), "auth": b64url(self.auth)},
        }

    def decrypt(self, body: bytes) -> dict[str, Any]:
        import http_ece

        plain = http_ece.decrypt(body, private_key=self.key, auth_secret=self.auth)
        return json.loads(plain)


def web_push_config(private: str | None = None, public: str | None = None) -> WebPushConfig:
    if private is None:
        public, private = generate_vapid_keys()
    return WebPushConfig(
        vapid_public_key=public or "unused-in-this-test",
        vapid_private_key=private,
        vapid_subject="mailto:owner@example.com",
    )


def verify_vapid_jwt(token: str, public_key_b64: str) -> dict[str, Any]:
    """Check the ES256 signature the way a push service would; return the claims."""
    header_b64, claims_b64, signature_b64 = token.split(".")
    signature = b64url_decode(signature_b64)
    r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
    public_key = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), b64url_decode(public_key_b64)
    )
    public_key.verify(
        encode_dss_signature(r, s),
        f"{header_b64}.{claims_b64}".encode("ascii"),
        ec.ECDSA(hashes.SHA256()),
    )
    return json.loads(b64url_decode(claims_b64))


def test_web_push_end_to_end_with_generated_keys(push_service, tmp_path):
    public, private = generate_vapid_keys()
    phone = Browser("phone")
    notifier = WebPushNotifier(
        web_push_config(private, public), tmp_path / "state.json",
        subscription_loader=lambda: [phone.subscription],
    )

    notifier.send("Open the windows", "Outdoor 62.0°F at 20:00 — indoor 71.0°F.")

    (post,) = push_service.posts
    assert post["endpoint"] == phone.endpoint
    # The browser can decrypt it, and gets the documented JSON payload.
    assert phone.decrypt(post["data"]) == {
        "title": "Open the windows",
        "body": "Outdoor 62.0°F at 20:00 — indoor 71.0°F.",
    }
    # Signed with the key whose public half the browser subscribed with.
    scheme, _, params = post["headers"]["authorization"].partition(" ")
    fields = dict(part.strip().split("=", 1) for part in params.split(","))
    assert scheme == "vapid"
    assert fields["k"] == public
    claims = verify_vapid_jwt(fields["t"], public)
    assert claims["aud"] == "https://push.example.com"
    assert claims["sub"] == "mailto:owner@example.com"
    # Held for a few hours if the phone is offline, and delivered promptly.
    assert int(post["headers"]["ttl"]) == 4 * 60 * 60
    assert post["headers"]["urgency"] == "high"


def test_web_push_works_with_a_private_key_saved_by_the_old_version(push_service, tmp_path):
    original = ec.generate_private_key(ec.SECP256R1())
    public = b64url(public_point(original))
    phone = Browser("phone")
    notifier = WebPushNotifier(
        web_push_config(old_style_pem(original), public), tmp_path / "state.json",
        subscription_loader=lambda: [phone.subscription],
    )

    notifier.send("Close the windows", "Rain.")

    (post,) = push_service.posts
    fields = dict(
        part.strip().split("=", 1)
        for part in post["headers"]["authorization"].partition(" ")[2].split(",")
    )
    assert fields["k"] == public
    verify_vapid_jwt(fields["t"], public)
    assert phone.decrypt(post["data"])["title"] == "Close the windows"


def test_web_push_signs_for_each_push_service_separately(push_service, tmp_path):
    """Two browsers on different push services each need a token whose
    audience is their own service."""
    public, private = generate_vapid_keys()
    chrome, firefox = Browser("chrome", "fcm.example.com"), Browser("firefox", "push.example.org")
    notifier = WebPushNotifier(
        web_push_config(private, public), tmp_path / "state.json",
        subscription_loader=lambda: [chrome.subscription, firefox.subscription],
    )

    notifier.send("Open the windows", "Cool air.")

    audiences = []
    for post in push_service.posts:
        params = post["headers"]["authorization"].partition(" ")[2]
        token = dict(p.strip().split("=", 1) for p in params.split(","))["t"]
        audiences.append(verify_vapid_jwt(token, public)["aud"])
    assert audiences == ["https://fcm.example.com", "https://push.example.org"]


def test_web_push_reads_subscriptions_from_the_state_file_on_every_send(push_service, tmp_path):
    state_path = tmp_path / "state.json"
    notifier = WebPushNotifier(web_push_config(), state_path)
    phone, laptop = Browser("phone"), Browser("laptop")

    state: dict[str, Any] = {}
    add_subscription(state, phone.subscription)
    write_state(state_path, state)
    notifier.send("Open the windows", "Cool air.")

    # A browser that subscribes after startup is picked up without a restart.
    add_subscription(state, laptop.subscription)
    write_state(state_path, state)
    notifier.send("Close the windows", "Warm air.")

    assert push_service.endpoints == [phone.endpoint, phone.endpoint, laptop.endpoint]


def test_web_push_with_nobody_subscribed_raises(push_service, tmp_path):
    for loader in (None, lambda: []):
        notifier = WebPushNotifier(
            web_push_config(), tmp_path / "state.json", subscription_loader=loader
        )
        with pytest.raises(NotificationError, match="no browser has subscribed"):
            notifier.send("Open the windows", "Cool air.")
    assert push_service.posts == []


@pytest.mark.parametrize("status", [404, 410])
def test_web_push_prunes_subscriptions_the_push_service_says_are_gone(
    push_service, tmp_path, status
):
    gone, alive = Browser("uninstalled"), Browser("phone")
    push_service.status_for[gone.endpoint] = status
    pruned: list[str] = []
    notifier = WebPushNotifier(
        web_push_config(), tmp_path / "state.json",
        subscription_loader=lambda: [gone.subscription, alive.subscription],
        prune_subscription=pruned.append,
    )

    notifier.send("Open the windows", "Cool air.")

    assert pruned == [gone.endpoint]
    # The live browser after the dead one still got its push.
    assert push_service.endpoints == [gone.endpoint, alive.endpoint]


@pytest.mark.parametrize("status", [400, 401, 403, 413, 429, 500, 503])
def test_web_push_does_not_prune_on_other_errors(push_service, tmp_path, status):
    phone = Browser("phone")
    push_service.status_for[phone.endpoint] = status
    pruned: list[str] = []
    notifier = WebPushNotifier(
        web_push_config(), tmp_path / "state.json",
        subscription_loader=lambda: [phone.subscription],
        prune_subscription=pruned.append,
    )

    with pytest.raises(NotificationError, match="could not be delivered"):
        notifier.send("Open the windows", "Cool air.")
    assert pruned == []


def test_web_push_keeps_going_after_one_bad_subscription(push_service, tmp_path, caplog):
    phone, laptop = Browser("phone"), Browser("laptop")
    garbled = {"endpoint": "https://push.example.com/send/garbled",
               "keys": {"p256dh": "not-a-key", "auth": "xx"}}
    no_keys = {"endpoint": "https://push.example.com/send/no-keys"}
    notifier = WebPushNotifier(
        web_push_config(), tmp_path / "state.json",
        subscription_loader=lambda: [garbled, phone.subscription, no_keys, laptop.subscription],
        prune_subscription=lambda endpoint: pytest.fail("nothing should be pruned"),
    )

    with caplog.at_level(logging.WARNING, logger="nightcool.notifier"):
        notifier.send("Open the windows", "Cool air.")

    assert push_service.endpoints == [phone.endpoint, laptop.endpoint]
    assert caplog.text.count("web push failed for push.example.com") == 2
    # The rest of the address is what lets someone push to that browser.
    assert "/send/" not in caplog.text


def test_web_push_does_not_wait_forever_for_an_answer(push_service, tmp_path):
    """The poll loop is waiting on it, and with it every other channel."""
    phone = Browser("phone")
    WebPushNotifier(
        web_push_config(), tmp_path / "state.json", subscription_loader=lambda: [phone.subscription]
    ).send("Open the windows", "Cool air.")
    assert push_service.posts[0]["timeout"] == 10.0


def test_web_push_connection_errors_are_logged_without_the_subscription(
    push_service, tmp_path, monkeypatch, caplog
):
    import requests

    phone = Browser("phone")

    def refused(endpoint: str, **kwargs: Any) -> Any:
        raise requests.ConnectionError(
            "HTTPSConnectionPool(host='push.example.com', port=443): Max retries exceeded "
            "with url: /send/phone (Caused by NewConnectionError)"
        )

    monkeypatch.setattr(requests, "post", refused)
    notifier = WebPushNotifier(
        web_push_config(), tmp_path / "state.json", subscription_loader=lambda: [phone.subscription]
    )
    with pytest.raises(NotificationError):
        notifier.send("Open the windows", "Cool air.")
    assert "Max retries exceeded" in caplog.text
    assert "/send/phone" not in caplog.text


def test_web_push_raises_when_nothing_was_delivered(push_service, tmp_path):
    """So the daemon knows the user was not told, and tries again."""
    gone = Browser("uninstalled")
    push_service.status_for[gone.endpoint] = 410
    pruned: list[str] = []
    notifier = WebPushNotifier(
        web_push_config(), tmp_path / "state.json",
        subscription_loader=lambda: [gone.subscription],
        prune_subscription=pruned.append,
    )

    with pytest.raises(NotificationError, match="could not be delivered"):
        notifier.send("Open the windows", "Cool air.")
    assert pruned == [gone.endpoint]


def test_web_push_survives_a_connection_error(push_service, tmp_path, monkeypatch):
    import requests

    phone, laptop = Browser("phone"), Browser("laptop")
    real_post = push_service.post

    def flaky_post(endpoint: str, **kwargs: Any) -> Any:
        if endpoint == phone.endpoint:
            raise requests.ConnectionError("network unreachable")
        return real_post(endpoint, **kwargs)

    monkeypatch.setattr(requests, "post", flaky_post)
    notifier = WebPushNotifier(
        web_push_config(), tmp_path / "state.json",
        subscription_loader=lambda: [phone.subscription, laptop.subscription],
    )

    notifier.send("Open the windows", "Cool air.")
    assert push_service.endpoints == [laptop.endpoint]


def test_web_push_gone_subscription_without_a_pruner_is_just_skipped(push_service, tmp_path):
    gone, alive = Browser("uninstalled"), Browser("phone")
    push_service.status_for[gone.endpoint] = 410
    notifier = WebPushNotifier(
        web_push_config(), tmp_path / "state.json",
        subscription_loader=lambda: [gone.subscription, alive.subscription],
    )
    notifier.send("Open the windows", "Cool air.")
    assert push_service.endpoints == [gone.endpoint, alive.endpoint]


@pytest.mark.parametrize(
    "cfg",
    [WebPushConfig(), WebPushConfig(vapid_public_key="pub"), WebPushConfig(vapid_private_key="priv")],
    ids=["no keys", "public only", "private only"],
)
def test_web_push_needs_both_keys(cfg, tmp_path):
    with pytest.raises(ValueError, match="vapid_public_key and vapid_private_key are required"):
        WebPushNotifier(cfg, tmp_path / "state.json")


# ---- ntfy -------------------------------------------------------------------------------------


def test_ntfy_posts_the_body_to_the_topic(fake_http):
    fake_http.handler = lambda request: httpx.Response(200, json={"id": "abc"})

    NtfyNotifier("my-topic", "https://ntfy.example.com/").send(
        "Open the windows", "Outdoor 62.0°F — indoor 71.0°F."
    )

    (request,) = fake_http.requests
    assert request.method == "POST"
    assert str(request.url) == "https://ntfy.example.com/my-topic"
    assert request.content.decode("utf-8") == "Outdoor 62.0°F — indoor 71.0°F."
    assert request.headers["Title"] == "Open the windows"


def test_ntfy_defaults_to_the_public_server(fake_http):
    fake_http.handler = lambda request: httpx.Response(200)
    NtfyNotifier("my-topic").send("Open the windows", "Cool air.")
    assert fake_http.urls == ["https://ntfy.sh/my-topic"]


@pytest.mark.parametrize(
    "title",
    ["Open: Café window", "Close: Niño's room", "Open: Küche, Bad", "Close: 寝室", "Open: Bedroom — west"],
)
def test_ntfy_title_with_non_ascii_window_names_is_sent(fake_http, title):
    """Window names are whatever the user typed, and they end up in titles."""
    fake_http.handler = lambda request: httpx.Response(200)

    NtfyNotifier("my-topic").send(title, "Cool air.")

    (request,) = fake_http.requests
    sent = request.headers["Title"]
    assert sent.isascii()
    # ntfy decodes RFC 2047 "encoded words" in headers.
    assert sent.startswith("=?UTF-8?B?") and sent.endswith("?=")
    assert base64.b64decode(sent[len("=?UTF-8?B?"):-2]).decode("utf-8") == title


def test_ntfy_failure_raises(fake_http):
    fake_http.handler = lambda request: httpx.Response(507, text="topic full")
    with pytest.raises(NotificationError) as excinfo:
        NtfyNotifier("my-topic").send("Open the windows", "Cool air.")
    # Whoever knows the topic can read along, so it stays out of the message.
    assert str(excinfo.value) == "the ntfy server returned HTTP 507"


# ---- Pushover ---------------------------------------------------------------------------------


def test_pushover_posts_token_user_title_and_message(fake_http):
    fake_http.handler = lambda request: httpx.Response(200, json={"status": 1})

    PushoverNotifier(user_key="user-key", app_token="app-token").send(
        "Close: Café window", "Rain chance 80% — close up."
    )

    (request,) = fake_http.requests
    assert str(request.url) == "https://api.pushover.net/1/messages.json"
    form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
    assert form == {
        "token": "app-token",
        "user": "user-key",
        "title": "Close: Café window",
        "message": "Rain chance 80% — close up.",
    }


def test_pushover_failure_raises(fake_http):
    fake_http.handler = lambda request: httpx.Response(400, json={"errors": ["user identifier is invalid"]})
    with pytest.raises(httpx.HTTPStatusError):
        PushoverNotifier("user-key", "app-token").send("Open the windows", "Cool air.")


# ---- email ------------------------------------------------------------------------------------


class FakeSmtp:
    """Records an SMTP conversation instead of having one."""

    sessions: list["FakeSmtp"] = []

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self.steps: list[str] = []
        self.credentials: tuple[str, str] | None = None
        self.messages: list[EmailMessage] = []
        self.closed = False
        FakeSmtp.sessions.append(self)

    def __enter__(self) -> "FakeSmtp":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.closed = True

    def starttls(self) -> None:
        self.steps.append("starttls")

    def login(self, username: str, password: str) -> None:
        self.steps.append("login")
        self.credentials = (username, password)

    def send_message(self, message: EmailMessage) -> None:
        self.steps.append("send")
        self.messages.append(message)


@pytest.fixture
def smtp():
    FakeSmtp.sessions = []
    return FakeSmtp


def email_config(**overrides: Any) -> EmailConfig:
    fields: dict[str, Any] = {
        "smtp_host": "smtp.example.com",
        "from_addr": "breezebot@example.com",
        "to_addr": "owner@example.com",
        "username": "breezebot@example.com",
        "password": "app-password",
    }
    fields.update(overrides)
    return EmailConfig(**fields)


def test_email_is_sent_over_starttls_with_login(smtp):
    notifier = EmailNotifier(email_config(), smtp_factory=smtp)

    notifier.send("Open the windows", "Outdoor 62.0°F at 20:00 — indoor 71.0°F.")

    (session,) = smtp.sessions
    assert (session.host, session.port) == ("smtp.example.com", 587)
    assert session.timeout and session.timeout > 0
    # Encrypt before the password goes over the wire.
    assert session.steps == ["starttls", "login", "send"]
    assert session.credentials == ("breezebot@example.com", "app-password")
    assert session.closed

    (message,) = session.messages
    assert message["Subject"] == "Open the windows"
    assert message["From"] == "breezebot@example.com"
    assert message["To"] == "owner@example.com"
    assert message.get_content().strip() == "Outdoor 62.0°F at 20:00 — indoor 71.0°F."
    # It must also survive being put on the wire and read back by a mail client.
    received = message_from_bytes(message.as_bytes(), policy=email_policy.default)
    assert received.get_content().strip() == "Outdoor 62.0°F at 20:00 — indoor 71.0°F."


def test_email_without_starttls_or_login_for_a_local_relay(smtp):
    cfg = email_config(smtp_host="localhost", smtp_port=25, starttls=False, username=None, password=None)
    EmailNotifier(cfg, smtp_factory=smtp).send("Close the windows", "Warm air.")

    (session,) = smtp.sessions
    assert (session.host, session.port) == ("localhost", 25)
    assert session.steps == ["send"]


def test_email_login_with_no_password_sends_an_empty_one(smtp):
    EmailNotifier(email_config(password=None), smtp_factory=smtp).send("t", "b")
    assert smtp.sessions[0].credentials == ("breezebot@example.com", "")


def test_email_subject_with_non_ascii_window_names(smtp):
    EmailNotifier(email_config(), smtp_factory=smtp).send("Close: Café window", "Rain.")
    message = smtp.sessions[0].messages[0]
    received = message_from_bytes(message.as_bytes(), policy=email_policy.default)
    assert received["Subject"] == "Close: Café window"


def test_email_failure_propagates_so_the_caller_knows(smtp):
    class Refusing(FakeSmtp):
        def login(self, username: str, password: str) -> None:
            raise OSError("authentication failed")

    with pytest.raises(OSError, match="authentication failed"):
        EmailNotifier(email_config(), smtp_factory=Refusing).send("t", "b")
    assert smtp.sessions[0].messages == []


@pytest.mark.parametrize("missing", ["smtp_host", "from_addr", "to_addr"])
def test_email_needs_host_sender_and_recipient(missing):
    with pytest.raises(ValueError, match=f"notifications.email is missing: {missing}"):
        EmailNotifier(email_config(**{missing: None}))


def test_email_lists_everything_that_is_missing():
    with pytest.raises(ValueError, match="smtp_host, from_addr, to_addr"):
        EmailNotifier(EmailConfig())


# ---- console ----------------------------------------------------------------------------------


def test_console_prints_title_and_body(capsys):
    ConsoleNotifier().send("Open the windows", "Cool air.")
    assert capsys.readouterr().out == "[Open the windows] Cool air.\n"


# ---- several channels at once -------------------------------------------------------------------


def test_multi_sends_to_every_channel():
    first, second = RecordingNotifier(), RecordingNotifier()
    MultiNotifier([first, second]).send("Open the windows", "Cool air.")
    assert first.sent == second.sent == [("Open the windows", "Cool air.")]


def test_multi_one_failing_channel_does_not_stop_the_others(caplog):
    broken_first, working, broken_last = (
        RecordingNotifier(failures=1), RecordingNotifier(), RecordingNotifier(failures=1)
    )
    with caplog.at_level(logging.WARNING, logger="nightcool.notifier"):
        MultiNotifier([broken_first, working, broken_last]).send("Open the windows", "Cool air.")

    assert working.sent == [("Open the windows", "Cool air.")]
    assert broken_first.attempts == broken_last.attempts == 1
    assert "push service is down" in caplog.text


def test_multi_raises_only_when_nobody_got_the_message():
    class Named(RecordingNotifier):
        def __init__(self, name: str) -> None:
            super().__init__(failures=1)
            self.name = name

    multi = MultiNotifier([Named("ntfy"), Named("email")])
    with pytest.raises(NotificationError) as excinfo:
        multi.send("Open the windows", "Cool air.")
    assert "ntfy: push service is down" in str(excinfo.value)
    assert "email: push service is down" in str(excinfo.value)


def test_the_console_does_not_count_next_to_a_channel_that_failed(capsys):
    """Printing to the log always works, but nobody was told, so the daemon
    has to try again."""
    phone = RecordingNotifier(failures=1)
    multi = MultiNotifier([ConsoleNotifier(), phone])
    with pytest.raises(NotificationError, match="push service is down"):
        multi.send("Open the windows", "Cool air.")
    multi.send("Open the windows", "Cool air.")
    assert phone.titles == ["Open the windows"]


def test_send_to_each_says_who_took_it_and_who_did_not(capsys):
    phone, mail = RecordingNotifier(), RecordingNotifier(failures=1)
    phone.name, mail.name = "ntfy", "email"
    assert send_to_each(MultiNotifier([phone, mail]), "Test", "Hello") == (
        ["ntfy"], ["email: push service is down"]
    )
    assert send_to_each(phone, "Test", "Hello") == (["ntfy"], [])
    assert send_to_each(ConsoleNotifier(), "Test", "Hello") == (["console"], [])
    mail.failures = 1
    assert send_to_each(MultiNotifier([ConsoleNotifier(), mail]), "Test", "Hello") == (
        [], ["email: push service is down"]
    )


def test_multi_with_no_channels_raises():
    with pytest.raises(NotificationError, match="no notification channels"):
        MultiNotifier([]).send("Open the windows", "Cool air.")


# ---- building notifiers from config -----------------------------------------------------------------


def _vapid() -> dict[str, str]:
    public, private = generate_vapid_keys()
    return {"vapid_public_key": public, "vapid_private_key": private}


def test_default_config_notifies_on_the_console():
    assert isinstance(make_notifier(NotificationConfig()), ConsoleNotifier)
    assert isinstance(make_notifier(NotificationConfig(services=[])), ConsoleNotifier)


def test_single_service_builds_that_notifier_directly(tmp_path):
    ntfy = make_notifier(NotificationConfig(services=["ntfy"], ntfy_topic="t", ntfy_server="https://n.example.com/"))
    assert isinstance(ntfy, NtfyNotifier)
    assert (ntfy.topic, ntfy.server) == ("t", "https://n.example.com")

    pushover = make_notifier(
        NotificationConfig(services=["pushover"], pushover_user_key="u", pushover_app_token="a")
    )
    assert isinstance(pushover, PushoverNotifier)
    assert (pushover.user_key, pushover.app_token) == ("u", "a")

    email = make_notifier(NotificationConfig(services=["email"], email=email_config()))
    assert isinstance(email, EmailNotifier)

    web_push = make_notifier(
        NotificationConfig(services=["web_push"], web_push=_vapid()), state_path=tmp_path / "s.json"
    )
    assert isinstance(web_push, WebPushNotifier)


def test_legacy_single_service_config_still_builds_a_notifier():
    cfg = NotificationConfig.model_validate({"service": "ntfy", "ntfy_topic": "nightcool-topic"})
    notifier = make_notifier(cfg)
    assert isinstance(notifier, NtfyNotifier)
    assert notifier.topic == "nightcool-topic"


def test_several_services_build_a_multi_notifier_in_order(tmp_path):
    cfg = NotificationConfig(
        services=["web_push", "ntfy", "console"], ntfy_topic="t", web_push=_vapid()
    )
    notifier = make_notifier(cfg, state_path=tmp_path / "state.json")
    assert isinstance(notifier, MultiNotifier)
    assert [n.name for n in notifier.notifiers] == ["web_push", "ntfy", "console"]


def test_web_push_notifier_gets_the_loader_and_pruner(push_service, tmp_path):
    gone = Browser("uninstalled")
    push_service.status_for[gone.endpoint] = 410
    pruned: list[str] = []
    notifier = make_notifier(
        NotificationConfig(services=["web_push", "console"], web_push=_vapid()),
        state_path=tmp_path / "state.json",
        subscription_loader=lambda: [gone.subscription],
        prune_subscription=pruned.append,
    )
    with pytest.raises(NotificationError):      # The console alone tells nobody.
        notifier.send("Open the windows", "Cool air.")
    assert pruned == [gone.endpoint]


def test_a_channel_with_settings_missing_does_not_take_the_others_down(fake_http, tmp_path):
    fake_http.handler = lambda request: httpx.Response(200)
    cfg = NotificationConfig(services=["email", "ntfy"], ntfy_topic="t")
    with pytest.raises(ValueError, match="email section required"):
        make_notifier(cfg)
    notifier = make_notifier(cfg, strict=False)
    notifier.send("Open the windows", "Cool air.")
    assert [r.url.path for r in fake_http.requests] == ["/t"]
    assert send_to_each(notifier, "Test", "Hello") == (
        ["ntfy"], ["email: notifications.email section required for the email channel"]
    )


@pytest.mark.parametrize(
    ("cfg", "message"),
    [
        (NotificationConfig(services=["ntfy"]), "ntfy_topic is required"),
        (NotificationConfig(services=["pushover"]), "pushover_user_key and pushover_app_token"),
        (NotificationConfig(services=["pushover"], pushover_user_key="u"),
         "pushover_user_key and pushover_app_token"),
        (NotificationConfig(services=["pushover"], pushover_app_token="a"),
         "pushover_user_key and pushover_app_token"),
        (NotificationConfig(services=["web_push"]), "web_push section required"),
        (NotificationConfig(services=["web_push"], web_push=WebPushConfig()),
         "vapid_public_key and vapid_private_key are required"),
        (NotificationConfig(services=["email"]), "email section required"),
        (NotificationConfig(services=["email"], email=EmailConfig(smtp_host="smtp.example.com")),
         "notifications.email is missing: from_addr, to_addr"),
        # One incomplete channel among good ones is still an error.
        (NotificationConfig(services=["console", "ntfy"]), "ntfy_topic is required"),
    ],
    ids=["ntfy no topic", "pushover no keys", "pushover no token", "pushover no user",
         "web_push no section", "web_push no keys", "email no section", "email incomplete",
         "one bad among good"],
)
def test_incomplete_channel_config_is_a_clear_error(cfg, message, tmp_path):
    with pytest.raises(ValueError, match=message):
        make_notifier(cfg, state_path=tmp_path / "state.json")


def test_web_push_needs_a_state_path():
    cfg = NotificationConfig(services=["web_push"], web_push=_vapid())
    with pytest.raises(ValueError, match="state_path required"):
        make_notifier(cfg)


# ---- the old import path ---------------------------------------------------------------------------


def test_old_import_path_still_works():
    import nightcool.notifier as old

    assert old.Notifier is Notifier
    assert old.ConsoleNotifier is ConsoleNotifier
    assert old.NtfyNotifier is NtfyNotifier
    assert old.PushoverNotifier is PushoverNotifier
    assert old.WebPushNotifier is WebPushNotifier
    assert old.make_notifier is make_notifier
    assert old.generate_vapid_keys is generate_vapid_keys
