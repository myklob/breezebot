"""Air-quality providers.

Three sources sit behind one interface, `AqiProvider.current(lat, lon)`:

- `AirNowProvider` — the EPA's official monitors (free API key).
- `PurpleAirProvider` — community sensors, denser and faster to react to
  smoke (API key; readings get the EPA's sensor correction).
- `OpenMeteoAqiProvider` — modeled US AQI with an hourly forecast (no key).

`make_aqi_provider()` chains whichever of them are usable, in the order the
config asks for, and wraps the chain in a 30-minute cache — air quality
doesn't change faster than that, and the keyed services meter their calls.

The AirNow and PurpleAir clients follow those services' published response
formats and are covered by tests against recorded-shape payloads, but have
not been exercised against live keys here; expect to check the first
reading against the service's own map.
"""
from __future__ import annotations

import logging
import math
import statistics
import time as _time
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, MutableMapping, Sequence

import httpx

from ..engine import HourlyForecast


logger = logging.getLogger("nightcool.aqi")

HTTP_TIMEOUT_S = 10.0
AQI_CACHE_TTL_S = 30 * 60
# A provider that just failed isn't retried for this long, so a dead API
# can't add a timeout to every page load.
AQI_ERROR_TTL_S = 5 * 60

AIRNOW_URL = "https://www.airnowapi.org/aq/observation/latLong/current/"
PURPLEAIR_URL = "https://api.purpleair.com/v1/sensors"
OPEN_METEO_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"

# Above this raw cf_1 reading (µg/m³) PurpleAir's response turns non-linear
# and the EPA switches to a quadratic correction.
PURPLEAIR_HIGH_CONCENTRATION = 343.0

# US EPA PM2.5 (µg/m³, 24-hour) → AQI breakpoints, as revised May 2024
# (40 CFR Part 58 Appendix G; AQI 500 corresponds to 325.4 µg/m³):
# (concentration low, concentration high, AQI low, AQI high).
PM25_BREAKPOINTS: tuple[tuple[float, float, int, int], ...] = (
    (0.0, 9.0, 0, 50),
    (9.1, 35.4, 51, 100),
    (35.5, 55.4, 101, 150),
    (55.5, 125.4, 151, 200),
    (125.5, 225.4, 201, 300),
    (225.5, 325.4, 301, 500),
)

AQI_CATEGORIES: tuple[tuple[float, str], ...] = (
    (50, "good"),
    (100, "moderate"),
    (150, "unhealthy for sensitive groups"),
    (200, "unhealthy"),
    (300, "very unhealthy"),
)


# httpx logs every request's full URL at INFO. Among those URLs are the ntfy
# topic, which is as good as a password, and the street address being looked
# up. Logs get pasted into bug reports, so leave the lines out.
logging.getLogger("httpx").setLevel(logging.WARNING)


class _HideKeyedUrls(logging.Filter):
    """For anyone who turns those lines back on: AirNow's URL carries the
    API key. Never log that one."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "API_KEY=" not in record.getMessage()


logging.getLogger("httpx").addFilter(_HideKeyedUrls())


class AqiUnavailable(RuntimeError):
    """No air-quality reading could be obtained."""


@dataclass(frozen=True)
class AqiReading:
    """A US AQI value for one place, now — plus a forecast when there is one."""

    aqi: float
    source: str
    pollutant: str | None = None
    observed_at: datetime | None = None
    # (UTC hour, AQI) pairs for the hours ahead, from providers that forecast.
    hourly: tuple[tuple[datetime, float], ...] = ()


def aqi_category(aqi: float) -> str:
    """The EPA's name for an AQI value: 'good', 'moderate', ..."""
    for ceiling, name in AQI_CATEGORIES:
        if aqi <= ceiling:
            return name
    return "hazardous"


def pm25_to_aqi(pm25: float) -> float:
    """Convert a PM2.5 concentration (µg/m³) to US AQI.

    Per the EPA's method the concentration is truncated to one decimal
    place and interpolated linearly within its breakpoint band.
    """
    c = max(0.0, math.floor(pm25 * 10 + 1e-9) / 10)
    for c_lo, c_hi, aqi_lo, aqi_hi in PM25_BREAKPOINTS:
        if c <= c_hi:
            return float(round((aqi_hi - aqi_lo) / (c_hi - c_lo) * (c - c_lo) + aqi_lo))
    return 500.0


def epa_correct_purpleair(pm25_cf1: float, humidity_pct: float) -> float:
    """Apply the US EPA correction to a raw PurpleAir PM2.5 reading.

    PurpleAir's optical sensors over-read, increasingly so in humid air.
    This is the EPA's US-wide correction with its high-concentration (smoke)
    extension, in the form given for the sensor's cf_1 channel:

        PA <= 343 µg/m³:  PM2.5 = 0.52·PA − 0.086·RH + 5.75
        PA  > 343 µg/m³:  PM2.5 = 0.46·PA + 3.93e-4·PA² + 2.97

    where PA is the cf_1 reading and RH the sensor's relative humidity (%).
    Source: US EPA, "Extension of the U.S.-Wide Correction for PurpleAir
    PM2.5 Sensors" (Air Sensor Toolbox webinar, May 2021).
    """
    pa = max(pm25_cf1, 0.0)
    if pa <= PURPLEAIR_HIGH_CONCENTRATION:
        corrected = 0.52 * pa - 0.086 * humidity_pct + 5.75
    else:
        corrected = 0.46 * pa + 3.93e-4 * pa**2 + 2.97
    return max(corrected, 0.0)


class AqiProvider(ABC):
    """A source of the current US AQI at a point."""

    name: str = "aqi"

    @abstractmethod
    def current(self, latitude: float, longitude: float) -> AqiReading:
        """Return the current reading or raise `AqiUnavailable`."""


def _get_json(
    client: httpx.Client | None,
    url: str,
    *,
    params: dict[str, Any],
    headers: dict[str, str] | None,
    service: str,
) -> Any:
    """GET and decode JSON. Errors never include the URL or params — those
    carry API keys, and these messages end up in logs and the UI."""
    own = client is None
    c = client or httpx.Client(timeout=HTTP_TIMEOUT_S)
    try:
        r = c.get(url, params=params, headers=headers)
    except httpx.HTTPError as e:
        raise AqiUnavailable(f"{service} request failed ({type(e).__name__})") from None
    finally:
        if own:
            c.close()
    if r.status_code in (401, 403):
        raise AqiUnavailable(f"{service} rejected the API key (HTTP {r.status_code})")
    if r.status_code >= 400:
        raise AqiUnavailable(f"{service} returned HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise AqiUnavailable(f"{service} returned something that isn't JSON") from None


class AirNowProvider(AqiProvider):
    """EPA AirNow current observations near a point.

    AirNow reports one AQI per pollutant (ozone, PM2.5, PM10) for the
    nearest reporting area; the headline AQI is the worst of them.
    """

    name = "airnow"

    def __init__(
        self,
        api_key: str,
        *,
        distance_miles: int = 25,
        client: httpx.Client | None = None,
    ) -> None:
        self._api_key = api_key
        self._distance = distance_miles
        self._client = client

    def current(self, latitude: float, longitude: float) -> AqiReading:
        data = _get_json(
            self._client,
            AIRNOW_URL,
            params={
                "format": "application/json",
                "latitude": f"{latitude:.4f}",
                "longitude": f"{longitude:.4f}",
                "distance": self._distance,
                "API_KEY": self._api_key,
            },
            headers=None,
            service="AirNow",
        )
        rows = [
            row for row in (data if isinstance(data, list) else [])
            if isinstance(row, dict) and isinstance(row.get("AQI"), (int, float)) and row["AQI"] >= 0
        ]
        if not rows:
            raise AqiUnavailable(f"AirNow has no monitor within {self._distance} miles")
        worst = max(rows, key=lambda row: row["AQI"])
        return AqiReading(
            aqi=float(worst["AQI"]),
            source=self.name,
            pollutant=worst.get("ParameterName"),
        )


class PurpleAirProvider(AqiProvider):
    """Median of the outdoor PurpleAir sensors around a point.

    Individual sensors are noisy (and sometimes sit next to a barbecue), so
    this takes every outdoor sensor heard from in the last hour within a
    few miles, corrects each with the EPA formula, and uses the median.
    """

    name = "purpleair"

    def __init__(
        self,
        api_key: str,
        *,
        radius_deg: float = 0.06,
        max_age_s: int = 3600,
        client: httpx.Client | None = None,
    ) -> None:
        self._api_key = api_key
        self._radius = radius_deg
        self._max_age = max_age_s
        self._client = client

    def current(self, latitude: float, longitude: float) -> AqiReading:
        lon_radius = self._radius / max(math.cos(math.radians(latitude)), 0.1)
        data = _get_json(
            self._client,
            PURPLEAIR_URL,
            params={
                "fields": "pm2.5_cf_1,humidity",
                "location_type": 0,  # Outdoor sensors only.
                "max_age": self._max_age,
                "nwlat": f"{latitude + self._radius:.4f}",
                "nwlng": f"{longitude - lon_radius:.4f}",
                "selat": f"{latitude - self._radius:.4f}",
                "selng": f"{longitude + lon_radius:.4f}",
            },
            headers={"X-API-Key": self._api_key},
            service="PurpleAir",
        )
        try:
            fields = list(data["fields"])
            pm_idx = fields.index("pm2.5_cf_1")
            rh_idx = fields.index("humidity")
            rows = data["data"]
        except (KeyError, TypeError, ValueError):
            raise AqiUnavailable("PurpleAir returned an unexpected format") from None
        corrected: list[float] = []
        for row in rows:
            pm = row[pm_idx]
            if pm is None:
                continue
            rh = row[rh_idx]
            corrected.append(epa_correct_purpleair(float(pm), float(rh) if rh is not None else 50.0))
        if not corrected:
            raise AqiUnavailable("No PurpleAir sensors reporting nearby")
        return AqiReading(
            aqi=pm25_to_aqi(statistics.median(corrected)),
            source=self.name,
            pollutant="PM2.5",
        )


class OpenMeteoAqiProvider(AqiProvider):
    """Modeled US AQI from open-meteo.com. No key, and it forecasts.

    It's an atmospheric model rather than a monitor on your block, so it's
    the last resort in `auto` — but it needs no account, which makes the
    AQI gate usable out of the box. Data: Open-Meteo / CAMS, CC BY 4.0.
    """

    name = "open_meteo"

    def __init__(self, *, client: httpx.Client | None = None) -> None:
        self._client = client

    def current(self, latitude: float, longitude: float) -> AqiReading:
        data = _get_json(
            self._client,
            OPEN_METEO_URL,
            params={
                "latitude": f"{latitude:.4f}",
                "longitude": f"{longitude:.4f}",
                "current": "us_aqi",
                "hourly": "us_aqi",
                "forecast_days": 2,
                "timezone": "UTC",
            },
            headers=None,
            service="Open-Meteo",
        )
        try:
            value = data["current"]["us_aqi"]
        except (KeyError, TypeError):
            raise AqiUnavailable("Open-Meteo returned an unexpected format") from None
        if value is None:
            raise AqiUnavailable("Open-Meteo has no AQI for this location")
        hourly: list[tuple[datetime, float]] = []
        block = data.get("hourly") or {}
        for stamp, hour_value in zip(block.get("time") or [], block.get("us_aqi") or []):
            if hour_value is None:
                continue
            try:
                when = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
            hourly.append((when, float(hour_value)))
        return AqiReading(aqi=float(value), source=self.name, hourly=tuple(hourly))


class FallbackAqiProvider(AqiProvider):
    """Try each provider in turn; the first reading wins."""

    name = "fallback"

    def __init__(self, providers: Sequence[AqiProvider]) -> None:
        self.providers = list(providers)

    @property
    def names(self) -> list[str]:
        return [p.name for p in self.providers]

    def current(self, latitude: float, longitude: float) -> AqiReading:
        problems: list[str] = []
        for provider in self.providers:
            try:
                return provider.current(latitude, longitude)
            except AqiUnavailable as e:
                problems.append(str(e))
                logger.info("AQI provider %s unavailable: %s", provider.name, e)
        raise AqiUnavailable("; ".join(problems) or "no AQI provider is configured")


def _reading_to_json(reading: AqiReading) -> dict[str, Any]:
    return {
        "aqi": reading.aqi,
        "source": reading.source,
        "pollutant": reading.pollutant,
        "hourly": [[when.isoformat(), value] for when, value in reading.hourly],
    }


def _reading_from_json(data: dict[str, Any]) -> AqiReading:
    return AqiReading(
        aqi=float(data["aqi"]),
        source=str(data["source"]),
        pollutant=data.get("pollutant"),
        hourly=tuple(
            (datetime.fromisoformat(when), float(value))
            for when, value in data.get("hourly") or []
        ),
    )


class CachedAqiProvider(AqiProvider):
    """Remember a reading for 30 minutes (and a failure for 5).

    `store` is any mutable mapping of JSON-friendly values. Hand it a dict
    that gets saved with the app's state and the cache survives restarts —
    which matters for `nightcool poll-once` under cron, where every run is
    a new process.
    """

    def __init__(
        self,
        inner: AqiProvider,
        *,
        ttl_s: float = AQI_CACHE_TTL_S,
        error_ttl_s: float = AQI_ERROR_TTL_S,
        store: MutableMapping[str, Any] | None = None,
        wall_clock: Callable[[], float] = _time.time,
    ) -> None:
        self._inner = inner
        self._ttl_s = ttl_s
        self._error_ttl_s = error_ttl_s
        self._store: MutableMapping[str, Any] = store if store is not None else {}
        self._wall_clock = wall_clock

    @property
    def name(self) -> str:  # type: ignore[override]
        return self._inner.name

    def current(self, latitude: float, longitude: float) -> AqiReading:
        key = f"{latitude:.2f},{longitude:.2f}"
        now = self._wall_clock()
        entry = self._store.get(key)
        if isinstance(entry, dict):
            age = now - float(entry.get("fetched_at", 0))
            if "reading" in entry and 0 <= age < self._ttl_s:
                try:
                    return _reading_from_json(entry["reading"])
                except (KeyError, TypeError, ValueError):
                    pass  # Unreadable cache entry: fall through and refetch.
            elif "error" in entry and 0 <= age < self._error_ttl_s:
                raise AqiUnavailable(str(entry["error"]))
        try:
            reading = self._inner.current(latitude, longitude)
        except AqiUnavailable as e:
            self._store[key] = {"fetched_at": now, "error": str(e)}
            raise
        self._store[key] = {"fetched_at": now, "reading": _reading_to_json(reading)}
        return reading


def make_aqi_provider(
    gating: Any,
    *,
    client: httpx.Client | None = None,
    store: MutableMapping[str, Any] | None = None,
) -> AqiProvider | None:
    """Build the AQI source described by a `GatingConfig`.

    Returns None when the AQI gate is off (`max_aqi` unset) — with no gate
    there's no reason to tell another service where the house is.
    """
    if getattr(gating, "max_aqi", None) is None:
        return None
    builders: dict[str, Callable[[], AqiProvider | None]] = {
        "airnow": lambda: (
            AirNowProvider(gating.airnow_api_key, client=client)
            if gating.airnow_api_key else None
        ),
        "purpleair": lambda: (
            PurpleAirProvider(gating.purpleair_api_key, client=client)
            if gating.purpleair_api_key else None
        ),
        "open_meteo": lambda: OpenMeteoAqiProvider(client=client),
    }
    order = ["airnow", "purpleair", "open_meteo"]
    preferred = getattr(gating, "aqi_provider", "auto")
    if preferred in builders:
        order.remove(preferred)
        order.insert(0, preferred)
        if builders[preferred]() is None:
            logger.warning(
                "gating.aqi_provider is %r but it has no API key; using the fallbacks",
                preferred,
            )
    chain = [p for p in (builders[name]() for name in order) if p is not None]
    return CachedAqiProvider(FallbackAqiProvider(chain), store=store)


def apply_aqi(
    forecast: Sequence[HourlyForecast], reading: AqiReading | None
) -> list[HourlyForecast]:
    """Stamp an AQI onto each forecast hour.

    The current hour gets the observed value. Later hours get the
    provider's own forecast when it has one, and otherwise assume the
    current air persists — smoke rarely clears on the hour.
    """
    if reading is None:
        return list(forecast)
    by_hour = dict(reading.hourly)
    out: list[HourlyForecast] = []
    for i, hour in enumerate(forecast):
        value = reading.aqi
        if i > 0 and by_hour and hour.timestamp.tzinfo is not None:
            key = hour.timestamp.astimezone(timezone.utc).replace(
                minute=0, second=0, microsecond=0
            )
            value = by_hour.get(key, reading.aqi)
        out.append(replace(hour, aqi=value))
    return out
