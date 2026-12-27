"""Indoor temperature sources.

Each source returns a single float (°F) — `current_temperature()` — or
raises `SourceUnavailable` if the reading is missing, stale or not a
temperature. `Runtime.indoor()` then falls back to an earlier reading, the
last one entered by hand, or the default, and says so in the app.

v1 ships working `manual` and `sensor_file` sources. The `nest` and `ble`
sources are stubbed: they hold the config plumbing and document the
integration path without bringing in the OAuth/Bluetooth dependencies at
import time. Drop in the real implementation when you wire your house up.
"""
from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from ..config import (
    BLESensorConfig,
    IndoorSourceKind,
    IndoorTempConfig,
    NestConfig,
)


logger = logging.getLogger("nightcool.sources")
SDM_BASE = "https://smartdevicemanagement.googleapis.com/v1"
HTTP_TIMEOUT_S = 10.0

# The same limits as for a temperature entered by hand. Also catches the
# -999 some sensors report when they have no reading.
PLAUSIBLE_F = (-50.0, 150.0)
# Mention a sensor file this old. It may be fine: some readers only write
# when the temperature changes.
QUIET_FILE_HOURS = 2.0


class SourceUnavailable(RuntimeError):
    """The source could not produce a current reading."""


class IndoorTempSource(ABC):
    """A source of current indoor temperature (°F)."""

    # Set by `current_temperature()`: when the reading was taken, if known,
    # and anything about it the user should hear.
    measured_at: datetime | None = None
    concern: str | None = None

    @abstractmethod
    def current_temperature(self) -> float:
        ...


class ManualSource(IndoorTempSource):
    """User-entered temperature stored in state.json.

    The caller passes a reader closure rather than the state dict itself so
    that this module stays free of state.json import order issues.
    """

    def __init__(self, reader: Callable[[], float | None], default_f: float) -> None:
        self._reader = reader
        self._default = default_f

    def current_temperature(self) -> float:
        val = self._reader()
        return float(val) if val is not None else float(self._default)


class SensorFileSource(IndoorTempSource):
    """A separate process writes a float (°F) to `path`; we read it.

    Pairs well with a tiny BLE reader script that polls a Govee H5075 or
    similar and rewrites the file every minute. If that script dies the file
    stays behind, so one older than `max_age_hours` isn't used (0: always
    use it).
    """

    kind = "sensor file"

    def __init__(
        self,
        path: Path,
        *,
        max_age_hours: float = 0.0,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path)
        self.max_age_hours = max_age_hours
        self._wall_clock = wall_clock

    def current_temperature(self) -> float:
        self.concern = None
        try:
            text = self.path.read_text(encoding="utf-8")
            written = self.path.stat().st_mtime
        except FileNotFoundError as e:
            raise SourceUnavailable(f"{self.kind} missing: {self.path}") from e
        except OSError as e:
            raise SourceUnavailable(
                f"{self.kind} {self.path} can't be read: {e.strerror or e}"
            ) from e
        except ValueError as e:
            raise SourceUnavailable(f"{self.kind} {self.path} did not contain a float") from e
        try:
            value = float(text.strip())
        except ValueError as e:
            raise SourceUnavailable(f"{self.kind} {self.path} did not contain a float") from e
        if not PLAUSIBLE_F[0] < value < PLAUSIBLE_F[1]:    # False for "nan" too.
            raise SourceUnavailable(f"{self.kind} {self.path} says {value:g}, which isn't a temperature")

        self.measured_at = datetime.fromtimestamp(written, timezone.utc)
        hours = (self._wall_clock() - written) / 3600
        if self.max_age_hours and hours >= self.max_age_hours:
            raise SourceUnavailable(
                f"{self.kind} {self.path} was last written {_ago(hours)}, so its reader may have stopped"
            )
        if self.max_age_hours and hours >= QUIET_FILE_HOURS:
            self.concern = (
                f"The indoor {self.kind} was last written {_ago(hours)}. "
                "Still using it, but check that its reader is running."
            )
        return value


def _ago(hours: float) -> str:
    return f"{hours:.0f} hours ago" if hours < 48 else f"{hours / 24:.0f} days ago"


class NestSource(IndoorTempSource):
    """Google Smart Device Management API.

    Requires a Device Access project ($5 one-time), an OAuth client, and a
    long-lived refresh token. The endpoint we poll is `devices.get` on the
    configured thermostat; the response's
    `sdm.devices.traits.Temperature.ambientTemperatureCelsius` is what we
    convert to °F.

    This implementation is wired but unproven against a live account —
    expect to debug the OAuth handshake the first time you run it.
    """

    def __init__(self, cfg: NestConfig, *, client: httpx.Client | None = None) -> None:
        self.cfg = cfg
        self._client = client
        self._access_token: str | None = None

    def _ensure_complete(self) -> None:
        missing = [
            k for k in ("project_id", "client_id", "client_secret", "refresh_token", "device_id")
            if not getattr(self.cfg, k)
        ]
        if missing:
            raise SourceUnavailable(f"nest config missing fields: {', '.join(missing)}")

    def _refresh_access_token(self) -> str:
        client = self._client or httpx.Client(timeout=HTTP_TIMEOUT_S)
        try:
            r = client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": self.cfg.client_id,
                    "client_secret": self.cfg.client_secret,
                    "refresh_token": self.cfg.refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            r.raise_for_status()
            token = r.json()["access_token"]
            self._access_token = token
            return token
        finally:
            if self._client is None:
                client.close()

    def current_temperature(self) -> float:
        self._ensure_complete()
        url = (
            f"{SDM_BASE}/enterprises/{self.cfg.project_id}"
            f"/devices/{self.cfg.device_id}"
        )
        client = self._client or httpx.Client(timeout=HTTP_TIMEOUT_S)
        try:
            # Inside the try: a failed token refresh must also fall back.
            token = self._access_token or self._refresh_access_token()
            r = client.get(url, headers={"Authorization": f"Bearer {token}"})
            if r.status_code == 401:
                token = self._refresh_access_token()
                r = client.get(url, headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            data: dict[str, Any] = r.json()
        except (httpx.HTTPError, KeyError, ValueError) as e:
            # KeyError / ValueError: an answer with no token in it, or not JSON.
            raise SourceUnavailable(f"nest API error: {e}") from e
        finally:
            if self._client is None:
                client.close()

        traits = data.get("traits", {})
        temp_c = traits.get("sdm.devices.traits.Temperature", {}).get(
            "ambientTemperatureCelsius"
        )
        if temp_c is None:
            raise SourceUnavailable("nest response missing ambientTemperatureCelsius")
        return float(temp_c) * 9.0 / 5.0 + 32.0


class BLESource(SensorFileSource):
    """A BLE thermometer (Govee, SwitchBot, ThermoPro, Inkbird, …).

    v1 does not embed a Bluetooth stack. Instead, a tiny external reader —
    one example below — writes the most recent reading to `cache_file`,
    and we read it.

    Example reader (Govee H5075 with `bleak`):
        async with BleakScanner() as scanner:
            ad = await scanner.find_device_by_address(MAC)
            ...
            cache_file.write_text(f"{temperature_f:.2f}")

    The intent is to keep the daemon process simple and let the reader
    handle reconnect logic, OS permissions, and adapter quirks.
    """

    kind = "ble cache file"

    def __init__(self, cfg: BLESensorConfig, **options: Any) -> None:
        super().__init__(cfg.cache_file or Path(), **options)
        self.cfg = cfg

    def current_temperature(self) -> float:
        if not self.cfg.cache_file:
            raise SourceUnavailable("ble cache_file not configured")
        return super().current_temperature()


def make_source(
    cfg: IndoorTempConfig,
    manual_reader: Callable[[], float | None],
) -> IndoorTempSource:
    """Build the configured indoor-temp source."""
    if cfg.source == IndoorSourceKind.SENSOR_FILE:
        if not cfg.sensor_file_path:
            raise ValueError("indoor_temp.sensor_file_path required for source=sensor_file")
        return SensorFileSource(cfg.sensor_file_path, max_age_hours=cfg.max_age_hours)
    if cfg.source == IndoorSourceKind.NEST:
        if not cfg.nest:
            raise ValueError("indoor_temp.nest section required for source=nest")
        return NestSource(cfg.nest)
    if cfg.source == IndoorSourceKind.BLE:
        if not cfg.ble:
            raise ValueError("indoor_temp.ble section required for source=ble")
        return BLESource(cfg.ble, max_age_hours=cfg.max_age_hours)
    return ManualSource(manual_reader, cfg.manual_default_f)


def read_indoor_with_fallback(
    primary: IndoorTempSource,
    fallback_f: float,
) -> tuple[float, str]:
    """Try `primary`; fall back to `fallback_f` on `SourceUnavailable`.

    Returns (value, source_used) so callers can log/show provenance.
    """
    try:
        return primary.current_temperature(), primary.__class__.__name__
    except SourceUnavailable as e:
        logger.warning("Indoor source unavailable (%s); using fallback %.1f°F", e, fallback_f)
        return float(fallback_f), "fallback"
