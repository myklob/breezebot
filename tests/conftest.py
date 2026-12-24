"""Shared helpers and fixtures for the non-engine tests.

Nothing here touches the network or the real clock. Tests that need HTTP
either hand a provider an `httpx.MockTransport` client or use the
`fake_http` fixture, which stands in for httpx's real transport so code
that builds its own client (the runtime, the notifiers) runs unchanged.
"""
from __future__ import annotations

import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence
from zoneinfo import ZoneInfo

import httpx
import pytest

from nightcool.config import (
    AppConfig,
    ConfigStore,
    DailySchedule,
    DaySchedule,
    Location,
    WebServerConfig,
    Window,
    save_config,
)
from nightcool.engine import HourlyForecast
from nightcool.notifiers import Notifier
from nightcool.providers.aqi import AqiProvider, AqiReading, AqiUnavailable
from nightcool.providers.weather import WeatherError, WeatherProvider
from nightcool.runtime import Runtime


DENVER = ZoneInfo("America/Denver")
UTC = timezone.utc

# A Saturday evening in Denver, well outside quiet hours (22:30-06:00).
SATURDAY_EVENING = datetime(2024, 6, 15, 20, 0, tzinfo=DENVER)


# ---- the network is off limits ---------------------------------------------


@pytest.fixture(scope="session", autouse=True)
def _no_real_network() -> Iterator[None]:
    """Fail loudly if anything tries to open an internet connection."""
    real_connect = socket.socket.connect

    def guarded_connect(self: socket.socket, address: Any, *args: Any) -> Any:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError(f"test tried to open a network connection to {address!r}")
        return real_connect(self, address, *args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", guarded_connect)
        yield


class FakeHttp:
    """Answers every request httpx would otherwise send over the wire.

    Set `handler` to a function taking an `httpx.Request` and returning an
    `httpx.Response` (or raising). Every request is kept in `requests`.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.handler: Callable[[httpx.Request], httpx.Response] = self._unexpected

    @staticmethod
    def _unexpected(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected HTTP request: {request.method} {request.url}")

    def dispatch(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        return self.handler(request)

    @property
    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]

    def paths(self, host: str | None = None) -> list[str]:
        return [r.url.path for r in self.requests if host is None or r.url.host == host]


@pytest.fixture
def fake_http(monkeypatch: pytest.MonkeyPatch) -> FakeHttp:
    """Replace httpx's real transport with an in-process handler."""
    fake = FakeHttp()
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda self, request: fake.dispatch(request)
    )
    return fake


def mock_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    """An httpx client whose requests are answered by `handler`."""
    return httpx.Client(transport=httpx.MockTransport(handler))


# ---- time ---------------------------------------------------------------------


class Clock:
    """A clock that only moves when a test moves it."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def set(self, now: datetime) -> None:
        self.now = now

    def advance(self, **delta: float) -> None:
        self.now = self.now + timedelta(**delta)


class Ticker:
    """A stand-in for `time.monotonic` / `time.time`."""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


# ---- weather --------------------------------------------------------------------


def hour(ts: datetime, temp_f: float, **overrides: Any) -> HourlyForecast:
    fields: dict[str, Any] = {
        "timestamp": ts,
        "temperature_f": temp_f,
        "wind_speed_mph": 5.0,
        "wind_gust_mph": 8.0,
        "wind_direction_deg": 270.0,
        "rain_chance_pct": 0.0,
    }
    fields.update(overrides)
    return HourlyForecast(**fields)


def steady_hours(
    start: datetime, temp_f: float, count: int = 24, **overrides: Any
) -> list[HourlyForecast]:
    """`count` consecutive hours at one temperature, starting on the hour."""
    first = start.replace(minute=0, second=0, microsecond=0)
    return [hour(first + timedelta(hours=i), temp_f, **overrides) for i in range(count)]


class ScriptedWeather(WeatherProvider):
    """A weather provider tests can re-script between polls."""

    def __init__(
        self,
        hours: Sequence[HourlyForecast] = (),
        *,
        timezone: str | None = None,
        error: Exception | None = None,
    ) -> None:
        self.hours = list(hours)
        self.zone = timezone
        self.error = error
        self.forecast_calls = 0
        self.timezone_calls = 0

    def hourly_forecast(self, hours: int = 12) -> list[HourlyForecast]:
        self.forecast_calls += 1
        if self.error is not None:
            raise self.error
        return list(self.hours[:hours])

    def timezone(self) -> str | None:
        self.timezone_calls += 1
        if self.error is not None:
            raise self.error
        return self.zone


def weather_down(message: str = "Could not reach the National Weather Service") -> ScriptedWeather:
    return ScriptedWeather(error=WeatherError(message))


# ---- air quality ------------------------------------------------------------------


class StubAqi(AqiProvider):
    """Returns a fixed reading, or fails with `AqiUnavailable`."""

    name = "stub"

    def __init__(self, aqi: float | None = None, *, error: str | None = None) -> None:
        self.aqi = aqi
        self.error = error
        self.calls: list[tuple[float, float]] = []

    def current(self, latitude: float, longitude: float) -> AqiReading:
        self.calls.append((latitude, longitude))
        if self.error is not None or self.aqi is None:
            raise AqiUnavailable(self.error or "no reading")
        return AqiReading(aqi=self.aqi, source=self.name)


# ---- notifications ----------------------------------------------------------------


class RecordingNotifier(Notifier):
    """Remembers what it was asked to send; can be told to fail."""

    name = "recording"

    def __init__(self, *, failures: int = 0) -> None:
        self.sent: list[tuple[str, str]] = []
        self.attempts = 0
        self.failures = failures

    def send(self, title: str, body: str) -> None:
        self.attempts += 1
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("push service is down")
        self.sent.append((title, body))

    @property
    def titles(self) -> list[str]:
        return [title for title, _ in self.sent]


# ---- config + runtime ---------------------------------------------------------------


def home_all_week(target_f: float = 65.0) -> DailySchedule:
    """No leave times, so nothing about departures interferes with a test."""
    day = DaySchedule(target_f=target_f, home_all_day=True)
    return DailySchedule(mon=day, tue=day, wed=day, thu=day, fri=day, sat=day, sun=day)


def commuter_week(target_f: float = 65.0, leave_at: str = "07:30") -> DailySchedule:
    """Leaves at `leave_at` Monday to Friday, home at the weekend."""
    weekday = DaySchedule.model_validate({"target_f": target_f, "leave_at": leave_at})
    weekend = DaySchedule(target_f=target_f, home_all_day=True)
    return DailySchedule(
        mon=weekday, tue=weekday, wed=weekday, thu=weekday, fri=weekday,
        sat=weekend, sun=weekend,
    )


def make_config(**overrides: Any) -> AppConfig:
    """A valid, already-set-up config: one window, home all week, Denver."""
    fields: dict[str, Any] = {
        "location": Location(latitude=39.74, longitude=-104.99, timezone="America/Denver"),
        "schedule": home_all_week(),
        "windows": [Window(id="bedroom", name="Bedroom")],
        "web": WebServerConfig(data_log_path=Path("data_log.sqlite")),
    }
    fields.update(overrides)
    return AppConfig(**fields)


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    return tmp_path / "state.json"


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "config.yaml"


@pytest.fixture
def clock() -> Clock:
    return Clock(SATURDAY_EVENING)


@pytest.fixture
def make_runtime(
    state_path: Path, config_path: Path, clock: Clock
) -> Callable[..., Runtime]:
    """Build a `Runtime` on tmp files with a fixed clock and no real providers.

    By default the config lives only in memory; pass `on_disk=True` to back
    it with `config.yaml` so changes can be saved.
    """

    def build(
        cfg: AppConfig | None = None,
        *,
        weather: WeatherProvider | None = None,
        aqi: AqiProvider | None = None,
        on_disk: bool = False,
        **runtime_kwargs: Any,
    ) -> Runtime:
        cfg = cfg if cfg is not None else make_config()
        if on_disk:
            save_config(config_path, cfg)
            store = ConfigStore.from_path(config_path)
        else:
            store = ConfigStore(cfg)
        if weather is None:
            weather = ScriptedWeather(steady_hours(clock.now, 62.0))
        runtime_kwargs.setdefault("clock", clock)
        return Runtime(store, state_path, provider=weather, aqi_provider=aqi, **runtime_kwargs)

    return build
