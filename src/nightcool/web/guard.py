"""Keeps other websites away from an app that has no login.

Whoever can reach the port may use the app, but a web page open in the same
browser is not whoever: it could point its own domain name at this machine
(DNS rebinding) and then read and change everything here as if it belonged
to that page. A request that comes that way carries the page's name in its
Host header, so only names that can't belong to a website are answered.
"""
from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ..config import WebServerConfig


# Endings that are never sold as domain names.
LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa")


def host_name(host: str) -> str:
    """The name in a Host header, without the port."""
    host = host.strip().lower()
    if host.startswith("["):    # IPv6: "[::1]:8765"
        return host[1:].partition("]")[0]
    return host.partition(":")[0].rstrip(".")


def is_known_host(host: str, allowed: list[str]) -> bool:
    name = host_name(host)
    if "." not in name and ":" not in name:
        return True     # "localhost", "raspberrypi", or none given at all.
    if name.endswith(LOCAL_SUFFIXES) or name == socket.gethostname().lower():
        return True
    try:
        ipaddress.ip_address(name.partition("%")[0])
        return True
    except ValueError:
        return name in {host_name(entry) for entry in allowed}


def refusal(method: str, headers: Headers, web: WebServerConfig) -> str | None:
    """Why this request shouldn't be answered, or None if it should."""
    host = headers.get("host", "")
    if not is_known_host(host, web.allowed_hosts):
        name = host_name(host)
        return (
            f"BreezeBot doesn't answer to the name {name}. If that is how you reach it, "
            f'add this to the web section of config.yaml: allowed_hosts: ["{name}"]'
        )
    origin = headers.get("origin")
    if (
        method not in ("GET", "HEAD", "OPTIONS")
        and origin is not None
        and urlsplit(origin).netloc.lower() != host.lower()
        and origin not in web.cors_origins
        # A page can't send JSON to another site without asking that site
        # first, and here the answer is no. Anything else, it can.
        and headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
    ):
        return "This request came from another website."
    return None


class Guard:
    """ASGI middleware around `refusal()`."""

    def __init__(self, app: ASGIApp, web: Callable[[], WebServerConfig]) -> None:
        self.app = app
        self.web = web

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            reason = refusal(scope["method"], Headers(scope=scope), self.web())
            if reason is not None:
                await JSONResponse({"detail": reason}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)
