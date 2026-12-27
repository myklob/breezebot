"""Weather providers.

`NWSProvider` talks to api.weather.gov (free, no key, US only);
`MockWeatherProvider` returns canned data for tests; `CachedWeatherProvider`
wraps either so a busy web UI doesn't hammer the upstream.
"""
from __future__ import annotations

import re
import time as _time
from abc import ABC, abstractmethod
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from ..engine import HourlyForecast


NWS_BASE = "https://api.weather.gov"
# How long to keep a looked-up grid cell. NWS now and then redraws its grid,
# and the old address may go on answering, for somewhere else.
GRID_MAX_AGE = timedelta(days=7)
HTTP_TIMEOUT_S = 10.0
HTTP_MAX_ATTEMPTS = 2  # One try plus one retry.
# NWS only resolves points to 4 decimal places; more than that earns a 301.
COORD_DECIMALS = 4
KMH_TO_MPH = 0.621371
MS_TO_MPH = 2.236936

WIND_DIRECTIONS_DEG: dict[str, float] = {
    "N": 0.0, "NNE": 22.5, "NE": 45.0, "ENE": 67.5,
    "E": 90.0, "ESE": 112.5, "SE": 135.0, "SSE": 157.5,
    "S": 180.0, "SSW": 202.5, "SW": 225.0, "WSW": 247.5,
    "W": 270.0, "WNW": 292.5, "NW": 315.0, "NNW": 337.5,
}

_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?)?$"
)


class WeatherError(RuntimeError):
    """The forecast could not be fetched or understood."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status    # The HTTP status, when that was the trouble.


def parse_wind_speed_mph(s: str | None) -> float:
    """Parse a NWS wind string like '10 mph' or '5 to 10 mph' to a float in mph.

    Returns the upper bound when a range is given (worst case for our gate logic).
    """
    if not s:
        return 0.0
    nums = re.findall(r"\d+(?:\.\d+)?", s)
    if not nums:
        return 0.0
    return float(nums[-1])


def parse_wind_direction_deg(s: str | None) -> float | None:
    """Convert a cardinal-direction string like 'NNW' to degrees. None if there
    isn't one: NWS leaves it blank on calm hours, and 0 would mean north."""
    if not s:
        return None
    return WIND_DIRECTIONS_DEG.get(s.strip().upper())


def format_coordinate(value: float) -> str:
    """Round to the precision NWS accepts and drop trailing zeros.

    `39.7400000001` and `39.7400` both redirect; `39.74` does not.
    """
    text = f"{round(value, COORD_DECIMALS):.{COORD_DECIMALS}f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def parse_valid_time(valid_time: str) -> tuple[datetime, datetime] | None:
    """Parse an NWS grid `validTime` such as `2024-06-15T22:00:00+00:00/PT3H`
    into (start, end). Returns None for anything unexpected."""
    start_text, sep, duration_text = valid_time.partition("/")
    if not sep:
        return None
    match = _DURATION_RE.match(duration_text)
    if match is None:
        return None
    try:
        start = datetime.fromisoformat(start_text)
    except ValueError:
        return None
    span = timedelta(
        days=int(match["days"] or 0),
        hours=int(match["hours"] or 0),
        minutes=int(match["minutes"] or 0),
    )
    return start, start + span


class WeatherProvider(ABC):
    """Abstract base; implementations return a normalized hourly forecast."""

    @abstractmethod
    def hourly_forecast(self, hours: int = 12) -> list[HourlyForecast]:
        """Return up to `hours` HourlyForecast records, current hour first."""

    def timezone(self) -> str | None:
        """IANA time zone of the forecast location, when the provider knows it."""
        return None


class MockWeatherProvider(WeatherProvider):
    """Returns a pre-baked list of HourlyForecast objects. Used by tests."""

    def __init__(self, hours: list[HourlyForecast], *, timezone: str | None = None) -> None:
        self._hours = list(hours)
        self._timezone = timezone

    def hourly_forecast(self, hours: int = 12) -> list[HourlyForecast]:
        return list(self._hours[:hours])

    def timezone(self) -> str | None:
        return self._timezone


class NWSProvider(WeatherProvider):
    """National Weather Service hourly forecast.

    NWS requires a two-step lookup: first resolve the gridpoint from
    lat/lon, then fetch the hourly forecast. That first step also tells us
    the location's time zone. Pass the `metadata` from an earlier instance
    (it's JSON-friendly) to skip the lookup; it is looked up again once a
    week, or when the forecast it points to is gone. NWS asks API consumers
    to send a descriptive User-Agent header.

    The hourly forecast carries sustained wind but no gusts; set
    `include_gusts=True` to pull them from the raw grid data (one more
    request, best effort).
    """

    def __init__(
        self,
        latitude: float,
        longitude: float,
        *,
        user_agent: str = "nightcool/0.2 (https://github.com/myklob/breezebot)",
        client: httpx.Client | None = None,
        include_gusts: bool = False,
        metadata: dict[str, Any] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.latitude = latitude
        self.longitude = longitude
        self.user_agent = user_agent
        self.include_gusts = include_gusts
        self._client = client
        self._metadata: dict[str, Any] | None = None
        if metadata and metadata.get("forecast_hourly"):
            self._metadata = dict(metadata)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def metadata(self) -> dict[str, Any] | None:
        """The resolved gridpoint URLs + time zone, once known."""
        return dict(self._metadata) if self._metadata else None

    def _get(self, url: str) -> dict[str, Any]:
        headers = {"User-Agent": self.user_agent, "Accept": "application/geo+json"}
        client = self._client or httpx.Client(timeout=HTTP_TIMEOUT_S)
        own_client = self._client is None
        last_exc: Exception | None = None
        try:
            for _ in range(HTTP_MAX_ATTEMPTS):
                try:
                    r = client.get(url, headers=headers, follow_redirects=True)
                except httpx.HTTPError as e:
                    last_exc = e
                    continue
                if r.status_code >= 500:
                    last_exc = WeatherError(
                        f"NWS returned HTTP {r.status_code} for {_what(url)}", status=r.status_code
                    )
                    continue
                if r.status_code >= 400:
                    raise WeatherError(_describe_nws_error(r, url), status=r.status_code)
                try:
                    return r.json()
                except ValueError as e:
                    raise WeatherError(
                        f"NWS returned something that isn't JSON for {_what(url)}"
                    ) from e
        finally:
            if own_client:
                client.close()
        if isinstance(last_exc, WeatherError):
            raise last_exc
        raise WeatherError(f"Could not reach the National Weather Service: {last_exc}") from last_exc

    def _resolve(self) -> dict[str, Any]:
        if self._metadata is None:
            return self._look_up()
        if self._is_old(self._metadata):
            try:
                return self._look_up()
            except WeatherError:
                pass    # The one we have is better than none.
        return self._metadata

    def _is_old(self, metadata: dict[str, Any]) -> bool:
        try:
            age = self._clock() - datetime.fromisoformat(metadata["resolved_at"])
        except (KeyError, TypeError, ValueError):
            return True
        return not timedelta(0) <= age < GRID_MAX_AGE

    def _look_up(self) -> dict[str, Any]:
        point = f"{format_coordinate(self.latitude)},{format_coordinate(self.longitude)}"
        meta = self._get(f"{NWS_BASE}/points/{point}")
        props = meta.get("properties") or {}
        hourly_url = props.get("forecastHourly")
        if not hourly_url:
            raise WeatherError("NWS has no hourly forecast for this location")
        self._metadata = {
            "forecast_hourly": hourly_url,
            "grid_data": props.get("forecastGridData"),
            "timezone": props.get("timeZone"),
            "resolved_at": self._clock().isoformat(),
        }
        return self._metadata

    def timezone(self) -> str | None:
        return self._resolve().get("timezone")

    def hourly_forecast(self, hours: int = 12) -> list[HourlyForecast]:
        meta = self._resolve()
        try:
            data = self._get(meta["forecast_hourly"])
        except WeatherError as e:
            if e.status != 404:
                raise
            # The grid was redrawn. Ask once where this place is now.
            old_url, meta = meta["forecast_hourly"], self._look_up()
            if meta["forecast_hourly"] == old_url:
                raise
            data = self._get(meta["forecast_hourly"])
        try:
            periods = data["properties"]["periods"]
            now = self._clock()
            current = [p for p in periods if not _period_is_over(p, now)]
            parsed = [self._parse_period(p) for p in current[:hours]]
        except (KeyError, TypeError, ValueError) as e:
            raise WeatherError(f"Unexpected NWS forecast format: {e!r}") from e
        if self.include_gusts and parsed and meta.get("grid_data"):
            parsed = self._with_gusts(parsed, meta["grid_data"])
        return parsed

    def _with_gusts(self, hours: list[HourlyForecast], grid_url: str) -> list[HourlyForecast]:
        """Fill in real gust speeds from the raw grid. Gusts are a refinement:
        if the grid can't be read, keep the sustained wind as a stand-in."""
        try:
            grid = self._get(grid_url)
            gusts = parse_grid_gusts(grid)
        except (WeatherError, KeyError, TypeError, ValueError):
            return hours
        out: list[HourlyForecast] = []
        for hour in hours:
            gust = next((mph for start, end, mph in gusts if start <= hour.timestamp < end), None)
            if gust is None:
                out.append(hour)
            else:
                out.append(replace(hour, wind_gust_mph=max(gust, hour.wind_speed_mph)))
        return out

    @staticmethod
    def _parse_period(period: dict[str, Any]) -> HourlyForecast:
        ts = datetime.fromisoformat(period["startTime"])
        temp = float(period["temperature"])
        if period.get("temperatureUnit") == "C":
            temp = temp * 9.0 / 5.0 + 32.0

        rain_obj = period.get("probabilityOfPrecipitation") or {}
        rain_val = rain_obj.get("value")
        rain_pct = float(rain_val) if rain_val is not None else 0.0

        wind_mph = parse_wind_speed_mph(period.get("windSpeed"))
        gust_str = period.get("windGust")
        gust_mph = parse_wind_speed_mph(gust_str) if gust_str else wind_mph
        wind_dir = parse_wind_direction_deg(period.get("windDirection"))

        dew_point_f = _parse_dewpoint_f(period.get("dewpoint"))

        return HourlyForecast(
            timestamp=ts,
            temperature_f=temp,
            wind_speed_mph=wind_mph,
            wind_gust_mph=gust_mph,
            wind_direction_deg=wind_dir,
            rain_chance_pct=rain_pct,
            dew_point_f=dew_point_f,
        )


def parse_grid_gusts(grid: dict[str, Any]) -> list[tuple[datetime, datetime, float]]:
    """Extract (start, end, gust mph) spans from an NWS raw gridpoint payload."""
    layer = (grid.get("properties") or {}).get("windGust") or {}
    uom = (layer.get("uom") or "").lower()
    if "km_h" in uom:
        factor = KMH_TO_MPH
    elif "m_s" in uom:
        factor = MS_TO_MPH
    else:
        factor = 1.0
    spans: list[tuple[datetime, datetime, float]] = []
    for item in layer.get("values") or []:
        value = item.get("value")
        span = parse_valid_time(item.get("validTime") or "")
        if value is None or span is None:
            continue
        spans.append((span[0], span[1], float(value) * factor))
    return spans


def _period_is_over(period: dict[str, Any], now: datetime) -> bool:
    """True if this forecast period ended before `now` (NWS sometimes serves
    a forecast whose first periods are already in the past)."""
    end = period.get("endTime")
    if not end:
        return False
    return datetime.fromisoformat(end) <= now


def _describe_nws_error(response: httpx.Response, url: str) -> str:
    detail = ""
    try:
        detail = (response.json() or {}).get("detail") or ""
    except ValueError:
        pass
    if response.status_code == 404 and "/points/" in url:
        return (
            "The National Weather Service has no forecast for this location "
            "(it only covers the United States)."
            + (f" {detail}" if detail else "")
        )
    return f"NWS returned HTTP {response.status_code} for {_what(url)}" + (
        f": {detail}" if detail else ""
    )


def _what(url: str) -> str:
    """`url` for a message. A /points/ address holds the house's coordinates,
    and messages end up in logs that people share."""
    return f"{NWS_BASE}/points" if "/points/" in url else url


def _parse_dewpoint_f(dewpoint: dict[str, Any] | None) -> float | None:
    """Extract NWS dew point and normalize to °F. NWS reports dewpoint as
    `{"unitCode": "wmoUnit:degC", "value": 12.2}` — degrees Celsius by
    convention even when the rest of the forecast is in Fahrenheit. Older
    fixtures omit the field; treat that as unknown rather than 0.
    """
    if not dewpoint:
        return None
    value = dewpoint.get("value")
    if value is None:
        return None
    unit_code = (dewpoint.get("unitCode") or "").lower()
    val_f = float(value)
    if "degc" in unit_code or unit_code == "":
        # NWS default unit is Celsius; assume C when unit is missing.
        val_f = val_f * 9.0 / 5.0 + 32.0
    return val_f


class CachedWeatherProvider(WeatherProvider):
    """Serve a recent forecast from memory instead of refetching it.

    The forecast only changes hourly, but the web UI asks for it on every
    page load. Hours that have since passed are trimmed off the front.

    If a refresh fails, the last forecast is served for up to `max_stale_s`
    and `stale_reason` says so: one failed request shouldn't leave a house
    with its windows open and nobody watching.
    """

    def __init__(
        self,
        inner: WeatherProvider,
        *,
        ttl_s: float = 600.0,
        max_stale_s: float = 3 * 3600.0,
        monotonic: Callable[[], float] = _time.monotonic,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._inner = inner
        self._ttl_s = ttl_s
        self._max_stale_s = max_stale_s
        self._monotonic = monotonic
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._cached: list[HourlyForecast] | None = None
        self._cached_hours = 0
        self._fetched_at = 0.0
        self.stale_reason: str | None = None

    def timezone(self) -> str | None:
        return self._inner.timezone()

    def hourly_forecast(self, hours: int = 12) -> list[HourlyForecast]:
        fresh = (
            self._cached is not None
            and hours <= self._cached_hours
            and self._monotonic() - self._fetched_at < self._ttl_s
        )
        if fresh:
            self.stale_reason = None
        else:
            try:
                self._cached = self._inner.hourly_forecast(hours=hours)
                self._cached_hours = hours
                self._fetched_at = self._monotonic()
                self.stale_reason = None
            except WeatherError as e:
                if not self._live() or self._monotonic() - self._fetched_at >= self._max_stale_s:
                    raise
                self.stale_reason = f"{e} Using the last forecast that arrived."
        return self._live()[:hours]

    def _live(self) -> list[HourlyForecast]:
        """What's in memory, from the current hour on."""
        now = self._clock()
        return [
            h for h in self._cached or ()
            if h.timestamp.tzinfo is None or h.timestamp + timedelta(hours=1) > now
        ]
