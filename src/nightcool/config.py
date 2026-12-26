"""Configuration models, YAML loader, and the on-disk config store.

The user describes their house and preferences in a single YAML file. This
module validates it with pydantic v2 and exposes typed objects to the rest
of the app. The engine-facing models (schedule, prefs, warnings, gating,
windows) live in `models.py` and are re-exported here.
"""
from __future__ import annotations

import re
import threading
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from datetime import time
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from .files import write_atomically
from .models import (
    WEEKDAY_KEYS,
    ComfortFloor,
    DailySchedule,
    DaySchedule,
    Exposure,
    Gating,
    Location,
    Prefs,
    Security,
    WarningPrefs,
    Window,
)

__all__ = [
    "WEEKDAY_KEYS",
    "AppConfig",
    "AqiProviderKind",
    "BLESensorConfig",
    "ComfortFloor",
    "ConfigFileError",
    "ConfigStore",
    "DailySchedule",
    "DaySchedule",
    "EmailConfig",
    "Exposure",
    "Gating",
    "GatingConfig",
    "IndoorSourceKind",
    "IndoorTempConfig",
    "Location",
    "NestConfig",
    "NotificationConfig",
    "Prefs",
    "Security",
    "ServiceName",
    "WarningPrefs",
    "WebPushConfig",
    "WebServerConfig",
    "Window",
    "describe_validation_error",
    "dump_config",
    "load_config",
    "save_config",
]


def _default_schedule() -> DailySchedule:
    """A reasonable starter schedule: 65 °F, 7:30 weekday departures,
    home all weekend."""
    weekday = DaySchedule(target_f=65.0, leave_at=time(7, 30))
    weekend = DaySchedule(target_f=65.0, home_all_day=True)
    return DailySchedule(
        mon=weekday, tue=weekday, wed=weekday, thu=weekday, fri=weekday,
        sat=weekend, sun=weekend,
    )


def _default_windows() -> list[Window]:
    """One stand-in for "the windows" until the user lists theirs."""
    return [Window(id="all", name="All windows")]


AqiProviderKind = Literal["auto", "airnow", "purpleair", "open_meteo"]


class GatingConfig(Gating):
    """The `gating:` section: the engine's gates plus where AQI comes from.

    `aqi_provider` picks the first source to try; the others are used as
    fallbacks when they are usable:

    - `airnow` — the EPA's official monitors. Needs a free API key from
      https://docs.airnowapi.org/.
    - `purpleair` — community sensors, denser and faster to react to
      smoke. Needs an API key from https://develop.purpleair.com/.
    - `open_meteo` — modeled US AQI from open-meteo.com. No key.
    - `auto` — AirNow if it has a key, then PurpleAir if it has a key,
      then Open-Meteo.
    """

    aqi_provider: AqiProviderKind = "auto"
    airnow_api_key: str | None = None
    purpleair_api_key: str | None = None


class IndoorSourceKind(str, Enum):
    """Where the daemon should read the current indoor temperature from."""

    MANUAL = "manual"
    SENSOR_FILE = "sensor_file"
    NEST = "nest"
    BLE = "ble"


class NestConfig(BaseModel):
    """OAuth + device IDs for Google Smart Device Management.

    See https://developers.google.com/nest/device-access. v1 stores the
    refresh token on disk; production should use a secret manager.
    """

    project_id: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    refresh_token: str | None = None
    device_id: str | None = None


class BLESensorConfig(BaseModel):
    """A Bluetooth Low Energy thermometer (Govee/SwitchBot/ThermoPro/etc.).

    v1 stores the MAC and trusts a separate reader process to write its
    most-recent reading to `cache_file`. The thermal model can also use
    multiple BLE sources by listing extras under `extras`.
    """

    mac: str | None = None
    cache_file: Path | None = None
    extras: list["BLESensorConfig"] = Field(default_factory=list)


class IndoorTempConfig(BaseModel):
    """How to obtain the current indoor temperature.

    `manual`: read from state.json, written via `nightcool set-indoor`.
    `sensor_file`: read a single float (°F) from the configured path.
    `nest`: poll Google SDM API for the configured device.
    `ble`: read the cache file maintained by a separate BLE reader.

    When the source can't be read, the last temperature entered by hand is
    used, and `manual_default_f` if there isn't one. A file that hasn't been
    written for `max_age_hours` counts as unreadable; 0 means it never does.
    """

    source: IndoorSourceKind = IndoorSourceKind.MANUAL
    manual_default_f: float = 71.0
    max_age_hours: float = Field(default=12.0, ge=0)
    sensor_file_path: Path | None = None
    nest: NestConfig | None = None
    ble: BLESensorConfig | None = None


class WebPushConfig(BaseModel):
    """VAPID keys + admin contact for browser push.

    Generate keys with `nightcool web-push-keys`. The public key is served
    to the PWA; the private key signs each push.
    """

    vapid_public_key: str | None = None
    vapid_private_key: str | None = None
    vapid_subject: str = "mailto:owner@example.invalid"


class EmailConfig(BaseModel):
    """SMTP settings for the email channel. A backup channel: fine for a
    morning summary, not for "it's raining in the bedroom right now"."""

    smtp_host: str | None = None
    smtp_port: int = 587
    username: str | None = None
    password: str | None = None
    from_addr: str | None = None
    to_addr: str | None = None
    starttls: bool = True


ServiceName = Literal["console", "web_push", "ntfy", "pushover", "email"]


class NotificationConfig(BaseModel):
    """Which notification channels to use, and their settings.

    `services` lists every channel a notification goes to. The older
    single-channel spelling `service: ntfy` is still accepted.
    """

    services: list[ServiceName] = Field(default_factory=lambda: ["console"])
    ntfy_topic: str | None = None
    ntfy_server: str = "https://ntfy.sh"
    pushover_user_key: str | None = None
    pushover_app_token: str | None = None
    web_push: WebPushConfig | None = None
    email: EmailConfig | None = None

    @model_validator(mode="before")
    @classmethod
    def _accept_single_service(cls, data: Any) -> Any:
        if isinstance(data, dict) and "service" in data:
            data = dict(data)
            single = data.pop("service")
            if "services" not in data and single is not None:
                data["services"] = [single]
        return data

    @field_validator("services")
    @classmethod
    def _dedupe_services(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))

    @property
    def service(self) -> str:
        """The first configured channel (the pre-multi-channel field)."""
        return self.services[0] if self.services else "console"


class WebServerConfig(BaseModel):
    """HTTP API + PWA host/port. Loopback by default; bind 0.0.0.0 only on
    a trusted LAN."""

    host: str = "127.0.0.1"
    port: int = 8765
    data_log_path: Path = Path("data_log.sqlite")
    # Only for a frontend served from somewhere else (e.g. a static host)
    # that should be allowed to call this API from the browser.
    cors_origins: list[str] = Field(default_factory=list)
    # Names this server answers to, besides its IP address, `localhost` and
    # local names like `raspberrypi.local`. Needed behind a reverse proxy.
    allowed_hosts: list[str] = Field(default_factory=list)


class AppConfig(BaseModel):
    """Top-level config: a complete description of the install."""

    # None until setup has been done (the app's onboarding fills it in).
    location: Location | None = None
    preset: str | None = None
    schedule: DailySchedule = Field(default_factory=_default_schedule)
    comfort_floor: ComfortFloor = Field(default_factory=ComfortFloor)
    prefs: Prefs = Field(default_factory=Prefs)
    warnings: WarningPrefs = Field(default_factory=WarningPrefs)
    gating: GatingConfig = Field(default_factory=GatingConfig)
    indoor_temp: IndoorTempConfig = Field(default_factory=IndoorTempConfig)
    windows: list[Window] = Field(default_factory=_default_windows)
    notifications: NotificationConfig = Field(default_factory=NotificationConfig)
    web: WebServerConfig = Field(default_factory=WebServerConfig)

    @model_validator(mode="before")
    @classmethod
    def _migrate_dew_point_gate(cls, data: Any) -> Any:
        """`warnings.max_dew_point_f` (0.1.x) moved to `gating.max_dew_point_f`."""
        if not isinstance(data, dict):
            return data
        warnings = data.get("warnings")
        if isinstance(warnings, dict) and "max_dew_point_f" in warnings:
            data = dict(data)
            warnings = dict(warnings)
            legacy = warnings.pop("max_dew_point_f")
            data["warnings"] = warnings
            gating = dict(data.get("gating") or {})
            if gating.get("max_dew_point_f") is None:
                gating["max_dew_point_f"] = legacy
            data["gating"] = gating
        return data

    @field_validator("windows")
    @classmethod
    def _windows_unique(cls, v: list[Window]) -> list[Window]:
        ids = [w.id for w in v]
        if len(ids) != len(set(ids)):
            raise ValueError("window ids must be unique")
        return v

    @model_validator(mode="after")
    def _check_timezone(self) -> "AppConfig":
        tz = self.location.timezone if self.location is not None else None
        if tz is not None:
            try:
                ZoneInfo(tz)
            except (ZoneInfoNotFoundError, ValueError) as e:
                raise ValueError(
                    f"location.timezone {tz!r} is not a known IANA time zone "
                    f"(expected something like 'America/Denver')"
                ) from e
        return self


class _Loader(yaml.SafeLoader):
    """Safe YAML, minus one surprise: YAML reads a bare `7:30` as a base-60
    number, 450. In this file it can only be a time, so leave it as text."""


_INT_TAG = "tag:yaml.org,2002:int"
_Loader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != _INT_TAG]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(
    _INT_TAG,
    re.compile(r"^(?:[-+]?0b[01_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+)$"),
    list("-+0123456789"),
)


def load_config(path: Path) -> AppConfig:
    """Load and validate config.yaml from disk."""
    with Path(path).open("r", encoding="utf-8") as f:
        try:
            raw = yaml.load(f, Loader=_Loader)  # noqa: S506 - a SafeLoader.
        except yaml.YAMLError as e:
            # One line: this is shown as a CLI error and in the app's problem list.
            raise ValueError(f"{path} is not valid YAML: {' '.join(str(e).split())}") from e
    if not isinstance(raw, dict):
        raise ValueError(f"{path} is empty or is not a YAML mapping")
    return AppConfig.model_validate(raw)


def dump_config(cfg: AppConfig) -> str:
    """Serialize `cfg` to YAML text."""
    data = cfg.model_dump(mode="json", exclude_none=True)
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def save_config(path: Path, cfg: AppConfig) -> None:
    """Atomically write `cfg` to `path` as YAML. Comments are not preserved."""
    write_atomically(Path(path), dump_config(cfg))


def describe_validation_error(e: ValidationError) -> str:
    """Which settings are wrong and why, without the values: one of them may
    be a password, and this text is logged and shown in the app."""
    parts = []
    for error in e.errors():
        where = ".".join(str(p) for p in error.get("loc", ()))
        message = error["msg"].removeprefix("Value error, ")
        parts.append(f"{where}: {message}" if where else message)
    return "; ".join(parts)


class ConfigFileError(RuntimeError):
    """config.yaml has a mistake in it, so it must not be written over."""


class ConfigStore:
    """The current config, kept in step with config.yaml.

    The daemon and the web server are usually separate processes that both
    read the same file — and the web UI, the CLI and a text editor can all
    change it. `get()` re-reads the file whenever it has changed on disk,
    so an edit made anywhere reaches everyone without a restart.
    `update()` applies a change and writes it back atomically.

    Without a path (tests, or an embedder that manages its own config) the
    store just holds the object in memory.

    The live `AppConfig` object is updated in place, so references handed
    out earlier stay current.
    """

    def __init__(self, cfg: AppConfig, path: Path | None = None) -> None:
        self._cfg = cfg
        self._path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._mtime = self._stat_mtime()
        self.last_error: str | None = None

    @classmethod
    def from_path(cls, path: Path) -> "ConfigStore":
        return cls(load_config(path), path)

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def can_persist(self) -> bool:
        return self._path is not None

    def _stat_mtime(self) -> int | None:
        if self._path is None:
            return None
        try:
            return self._path.stat().st_mtime_ns
        except OSError:
            return None

    def _adopt(self, fresh: AppConfig) -> None:
        for name in AppConfig.model_fields:
            setattr(self._cfg, name, getattr(fresh, name))

    def get(self) -> AppConfig:
        """The current config, reloaded first if the file changed.

        A file that no longer parses or validates is ignored (the last good
        config stays in effect) and the problem is recorded in `last_error`.
        """
        with self._lock:
            mtime = self._stat_mtime()
            if mtime is not None and mtime != self._mtime:
                self._mtime = mtime
                try:
                    self._adopt(load_config(self._path))  # type: ignore[arg-type]
                    self.last_error = None
                except ValidationError as e:
                    self.last_error = f"{self._path}: {describe_validation_error(e)}"
                except Exception as e:  # noqa: BLE001 — any bad edit must not kill us.
                    self.last_error = f"{self._path}: {e}"
            return self._cfg

    def update(self, mutate: Callable[[AppConfig], None], *, persist: bool = True) -> AppConfig:
        """Apply `mutate` to a copy, validate, write it out, then adopt it.

        Raises pydantic's ValidationError (nothing is changed) if the result
        is not a valid config. With `persist=True` and no backing file,
        raises RuntimeError.

        Raises ConfigFileError if someone's edit of the file has a mistake
        in it. What's in memory is older than that edit, so saving it would
        throw their work away.
        """
        with self._lock:
            if persist and self._path is None:
                raise RuntimeError("no config file to persist to")
            current = self.get()
            if persist and self.last_error is not None:
                raise ConfigFileError(
                    "Nothing was saved, because the config file has a mistake in it that "
                    f"needs fixing first. {self.last_error}"
                )
            draft = current.model_copy(deep=True)
            mutate(draft)
            fresh = AppConfig.model_validate(draft.model_dump())
            if persist and self._path is not None:
                save_config(self._path, fresh)
                self._mtime = self._stat_mtime()
            self._adopt(fresh)
            return self._cfg
