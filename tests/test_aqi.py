"""Air quality: the PM2.5 maths, each provider, the fallback chain and cache,
and the AQI gate end to end."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from nightcool.config import GatingConfig
from nightcool.daemon import run_once
from nightcool.providers.aqi import (
    AirNowProvider,
    AqiReading,
    AqiUnavailable,
    CachedAqiProvider,
    FallbackAqiProvider,
    OpenMeteoAqiProvider,
    PurpleAirProvider,
    apply_aqi,
    aqi_category,
    epa_correct_purpleair,
    make_aqi_provider,
    pm25_to_aqi,
)

from .conftest import (
    DENVER,
    RecordingNotifier,
    ScriptedWeather,
    StubAqi,
    Ticker,
    hour,
    make_config,
    mock_client,
    steady_hours,
)


AIRNOW_HOST = "www.airnowapi.org"
PURPLEAIR_HOST = "api.purpleair.com"
OPEN_METEO_HOST = "air-quality-api.open-meteo.com"
AIRNOW_KEY = "AIRNOW-SECRET-0000"
PURPLEAIR_KEY = "PURPLEAIR-SECRET-1111"
DENVER_LATLON = (39.7392, -104.9903)


# ---- payloads shaped like the real services' ----------------------------------------


def airnow_payload(*readings: tuple[str, int]) -> list[dict[str, Any]]:
    return [
        {
            "DateObserved": "2024-06-15 ",
            "HourObserved": 20,
            "LocalTimeZone": "MST",
            "ReportingArea": "Denver-Boulder",
            "StateCode": "CO",
            "Latitude": 39.768,
            "Longitude": -104.873,
            "ParameterName": parameter,
            "AQI": aqi,
            "Category": {"Number": 2, "Name": "Moderate"},
        }
        for parameter, aqi in readings
    ]


def purpleair_payload(*sensors: tuple[float | None, float | None]) -> dict[str, Any]:
    """`sensors` are (raw pm2.5 cf_1, humidity %) pairs."""
    return {
        "api_version": "V1.0.11-0.0.49",
        "time_stamp": 1718500000,
        "location_type": 0,
        "max_age": 3600,
        # The real API puts the sensor index first and its own order after.
        "fields": ["sensor_index", "humidity", "pm2.5_cf_1"],
        "data": [[131000 + i, rh, pm] for i, (pm, rh) in enumerate(sensors)],
    }


def open_meteo_payload(
    current: float | None, hourly: dict[str, float | None] | None = None
) -> dict[str, Any]:
    hourly = hourly or {}
    return {
        "latitude": 39.75,
        "longitude": -105.0,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "current": {"time": "2024-06-16T02:00", "interval": 3600, "us_aqi": current},
        "hourly": {"time": list(hourly), "us_aqi": list(hourly.values())},
    }


def respond_with(payload: Any, status: int = 200, seen: list[httpx.Request] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, json=payload)

    return handler


# ---- PM2.5 -> AQI ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pm25", "aqi"),
    [
        (0.0, 0),
        (9.0, 50), (9.1, 51),            # good | moderate
        (35.4, 100), (35.5, 101),        # moderate | unhealthy for sensitive groups
        (55.4, 150), (55.5, 151),        # ... | unhealthy
        (125.4, 200), (125.5, 201),      # ... | very unhealthy
        (225.4, 300), (225.5, 301),      # ... | hazardous
        (325.4, 500),
    ],
)
def test_pm25_breakpoint_edges(pm25, aqi):
    assert pm25_to_aqi(pm25) == aqi


@pytest.mark.parametrize(
    ("pm25", "aqi"),
    [
        (4.5, 25),        # halfway through "good"
        (12.0, 56),       # 51 + 49/26.3 * 2.9 = 56.4
        (22.25, 75),      # truncated to 22.2 → 75.4
        (45.45, 125),     # truncated to 45.4 → 101 + 49/19.9 * 9.9 = 125.4
        (90.45, 175),     # truncated to 90.4 → 151 + 49/69.9 * 34.9 = 175.46
        (275.45, 400),    # truncated to 275.4 → 301 + 199/99.9 * 49.9 = 400.4
    ],
)
def test_pm25_interpolates_within_a_band(pm25, aqi):
    assert pm25_to_aqi(pm25) == aqi


@pytest.mark.parametrize(
    ("pm25", "aqi"),
    [(9.09, 50), (35.49, 100), (55.499, 150), (125.49, 200), (225.49, 300)],
)
def test_pm25_is_truncated_to_one_decimal_not_rounded(pm25, aqi):
    """The EPA method truncates, so 35.49 is still "moderate"."""
    assert pm25_to_aqi(pm25) == aqi


def test_pm25_off_either_end_of_the_scale():
    assert pm25_to_aqi(-3.0) == 0
    assert pm25_to_aqi(325.5) == 500
    assert pm25_to_aqi(5000.0) == 500


@given(st.floats(min_value=0, max_value=600), st.floats(min_value=0, max_value=50))
def test_pm25_to_aqi_never_decreases_and_stays_on_the_scale(pm25, more):
    low, high = pm25_to_aqi(pm25), pm25_to_aqi(pm25 + more)
    assert 0 <= low <= high <= 500
    assert low == int(low)


@pytest.mark.parametrize(
    ("aqi", "name"),
    [
        (0, "good"), (50, "good"),
        (51, "moderate"), (100, "moderate"),
        (101, "unhealthy for sensitive groups"), (150, "unhealthy for sensitive groups"),
        (151, "unhealthy"), (200, "unhealthy"),
        (201, "very unhealthy"), (300, "very unhealthy"),
        (301, "hazardous"), (500, "hazardous"),
    ],
)
def test_aqi_category_names(aqi, name):
    assert aqi_category(aqi) == name


# ---- the PurpleAir correction -------------------------------------------------------------


def test_purpleair_correction_everyday_range():
    # 0.52 * 50 - 0.086 * 40 + 5.75
    assert epa_correct_purpleair(50.0, 40.0) == pytest.approx(28.31)
    # Humid air reads high, so the correction takes more off.
    assert epa_correct_purpleair(50.0, 90.0) == pytest.approx(24.01)
    assert epa_correct_purpleair(50.0, 90.0) < epa_correct_purpleair(50.0, 20.0)


def test_purpleair_correction_smoke_range_ignores_humidity():
    # 0.46 * 400 + 3.93e-4 * 400² + 2.97
    assert epa_correct_purpleair(400.0, 40.0) == pytest.approx(249.85)
    assert epa_correct_purpleair(400.0, 95.0) == pytest.approx(249.85)


def test_purpleair_correction_switches_formula_above_343():
    assert epa_correct_purpleair(343.0, 50.0) == pytest.approx(0.52 * 343 - 0.086 * 50 + 5.75)
    assert epa_correct_purpleair(343.5, 50.0) == pytest.approx(
        0.46 * 343.5 + 3.93e-4 * 343.5**2 + 2.97
    )


def test_purpleair_correction_never_goes_negative():
    assert epa_correct_purpleair(0.0, 100.0) == 0.0
    assert epa_correct_purpleair(-5.0, 50.0) == pytest.approx(1.45)   # Treated as a reading of zero.


@given(st.floats(min_value=0, max_value=343), st.floats(min_value=0, max_value=100))
def test_purpleair_correction_reads_lower_than_the_raw_sensor_in_dirty_air(pm, rh):
    corrected = epa_correct_purpleair(pm, rh)
    assert corrected >= 0
    if pm >= 12:
        assert corrected < pm


# ---- AirNow ------------------------------------------------------------------------------------


def test_airnow_reports_the_worst_pollutant():
    seen: list[httpx.Request] = []
    payload = airnow_payload(("O3", 87), ("PM2.5", 150), ("PM10", 40))
    provider = AirNowProvider(AIRNOW_KEY, client=mock_client(respond_with(payload, seen=seen)))

    reading = provider.current(*DENVER_LATLON)

    assert reading == AqiReading(aqi=150.0, source="airnow", pollutant="PM2.5")
    request = seen[0]
    assert request.url.host == AIRNOW_HOST
    params = dict(request.url.params)
    assert params["API_KEY"] == AIRNOW_KEY
    assert params["format"] == "application/json"
    assert (params["latitude"], params["longitude"]) == ("39.7392", "-104.9903")
    assert params["distance"] == "25"


def test_airnow_ignores_placeholder_readings():
    # AirNow uses -1 for "no value"; it must not win or drag the answer down.
    payload = airnow_payload(("O3", -1), ("PM2.5", 42))
    payload.append({"ParameterName": "PM10", "AQI": None})
    provider = AirNowProvider(AIRNOW_KEY, client=mock_client(respond_with(payload)))
    assert provider.current(*DENVER_LATLON).aqi == 42.0


@pytest.mark.parametrize(
    "payload", [[], airnow_payload(("O3", -1)), {"WebServiceError": [{"Message": "x"}]}],
    ids=["no rows", "only placeholders", "not a list"],
)
def test_airnow_with_no_usable_monitor_is_unavailable(payload):
    provider = AirNowProvider(AIRNOW_KEY, client=mock_client(respond_with(payload)))
    with pytest.raises(AqiUnavailable, match="no monitor within 25 miles"):
        provider.current(*DENVER_LATLON)


# ---- PurpleAir ---------------------------------------------------------------------------------


def test_purpleair_uses_the_median_of_the_corrected_sensors():
    seen: list[httpx.Request] = []
    # Corrected: 12.54, 28.31, 106.31 (someone's barbecue) → median 28.31 → AQI 87.
    payload = purpleair_payload((20.0, 42.0), (50.0, 40.0), (200.0, 40.0))
    provider = PurpleAirProvider(PURPLEAIR_KEY, client=mock_client(respond_with(payload, seen=seen)))

    reading = provider.current(*DENVER_LATLON)

    assert reading.source == "purpleair"
    assert reading.pollutant == "PM2.5"
    assert reading.aqi == pm25_to_aqi(28.31) == 87

    request = seen[0]
    assert request.url.host == PURPLEAIR_HOST
    assert request.headers["X-API-Key"] == PURPLEAIR_KEY
    assert PURPLEAIR_KEY not in str(request.url)
    params = dict(request.url.params)
    assert params["location_type"] == "0"   # Outdoor sensors only.
    assert set(params["fields"].split(",")) == {"pm2.5_cf_1", "humidity"}
    # A box around the house: north-west corner above and left of south-east.
    lat, lon = DENVER_LATLON
    assert float(params["selat"]) < lat < float(params["nwlat"])
    assert float(params["nwlng"]) < lon < float(params["selng"])


def test_purpleair_skips_sensors_without_a_reading_and_assumes_average_humidity():
    payload = purpleair_payload((None, 40.0), (50.0, None))
    provider = PurpleAirProvider(PURPLEAIR_KEY, client=mock_client(respond_with(payload)))
    # 0.52 * 50 - 0.086 * 50 + 5.75 = 27.45
    assert provider.current(*DENVER_LATLON).aqi == pm25_to_aqi(27.45)


def test_purpleair_heavy_smoke_uses_the_high_concentration_formula():
    payload = purpleair_payload((400.0, 30.0))
    provider = PurpleAirProvider(PURPLEAIR_KEY, client=mock_client(respond_with(payload)))
    assert provider.current(*DENVER_LATLON).aqi == pm25_to_aqi(249.85) == 349


@pytest.mark.parametrize(
    "payload", [purpleair_payload(), purpleair_payload((None, 40.0))], ids=["no sensors", "all blank"]
)
def test_purpleair_with_no_sensors_nearby_is_unavailable(payload):
    provider = PurpleAirProvider(PURPLEAIR_KEY, client=mock_client(respond_with(payload)))
    with pytest.raises(AqiUnavailable, match="No PurpleAir sensors"):
        provider.current(*DENVER_LATLON)


@pytest.mark.parametrize(
    "payload",
    [{}, {"fields": ["sensor_index"], "data": []}, {"fields": None, "data": []}, []],
    ids=["empty", "fields missing", "fields null", "list"],
)
def test_purpleair_unexpected_format_is_unavailable(payload):
    provider = PurpleAirProvider(PURPLEAIR_KEY, client=mock_client(respond_with(payload)))
    with pytest.raises(AqiUnavailable, match="unexpected format"):
        provider.current(*DENVER_LATLON)


# ---- Open-Meteo --------------------------------------------------------------------------------


def test_open_meteo_reads_the_current_value_and_the_hourly_forecast():
    seen: list[httpx.Request] = []
    payload = open_meteo_payload(
        150,
        {"2024-06-16T02:00": 150, "2024-06-16T03:00": 120, "2024-06-16T04:00": None,
         "2024-06-16T05:00": 60},
    )
    provider = OpenMeteoAqiProvider(client=mock_client(respond_with(payload, seen=seen)))

    reading = provider.current(*DENVER_LATLON)

    assert reading.aqi == 150.0
    assert reading.source == "open_meteo"
    assert reading.hourly == (
        (datetime(2024, 6, 16, 2, tzinfo=timezone.utc), 150.0),
        (datetime(2024, 6, 16, 3, tzinfo=timezone.utc), 120.0),
        (datetime(2024, 6, 16, 5, tzinfo=timezone.utc), 60.0),
    )
    request = seen[0]
    assert request.url.host == OPEN_METEO_HOST
    params = dict(request.url.params)
    assert params["current"] == params["hourly"] == "us_aqi"
    assert params["timezone"] == "UTC"   # The hourly keys above are read as UTC.
    assert (params["latitude"], params["longitude"]) == ("39.7392", "-104.9903")


def test_open_meteo_without_a_value_is_unavailable():
    provider = OpenMeteoAqiProvider(client=mock_client(respond_with(open_meteo_payload(None))))
    with pytest.raises(AqiUnavailable, match="no AQI for this location"):
        provider.current(*DENVER_LATLON)


@pytest.mark.parametrize("payload", [{}, {"current": {}}, {"current": None}, []])
def test_open_meteo_unexpected_format_is_unavailable(payload):
    provider = OpenMeteoAqiProvider(client=mock_client(respond_with(payload)))
    with pytest.raises(AqiUnavailable, match="unexpected format"):
        provider.current(*DENVER_LATLON)


def test_open_meteo_works_without_an_hourly_block():
    payload = {"current": {"us_aqi": 33}}
    provider = OpenMeteoAqiProvider(client=mock_client(respond_with(payload)))
    assert provider.current(*DENVER_LATLON) == AqiReading(aqi=33.0, source="open_meteo")


# ---- errors must not leak keys ----------------------------------------------------------------------


def _keyed_provider(kind: str, handler) -> tuple[Any, str]:
    if kind == "airnow":
        return AirNowProvider(AIRNOW_KEY, client=mock_client(handler)), AIRNOW_KEY
    return PurpleAirProvider(PURPLEAIR_KEY, client=mock_client(handler)), PURPLEAIR_KEY


def _leaky_network_error(request: httpx.Request) -> httpx.Response:
    # httpx puts the URL (and so the key) into some of its messages.
    raise httpx.ConnectError(f"cannot connect to {request.url} with {dict(request.headers)}")


FAILURES = {
    "unauthorized": lambda request: httpx.Response(401, text=f"bad key in {request.url}"),
    "forbidden": lambda request: httpx.Response(403, json={"error": "ApiKeyInvalidError"}),
    "rate limited": lambda request: httpx.Response(429, text=str(request.url)),
    "server error": lambda request: httpx.Response(500, text=str(request.url)),
    "not json": lambda request: httpx.Response(200, text=f"<html>{request.url}</html>"),
    "network down": _leaky_network_error,
}


@pytest.mark.parametrize("kind", ["airnow", "purpleair"])
@pytest.mark.parametrize("failure", list(FAILURES))
def test_provider_errors_never_contain_the_api_key(kind, failure, caplog):
    provider, key = _keyed_provider(kind, FAILURES[failure])
    chain = FallbackAqiProvider([provider])

    with caplog.at_level(logging.DEBUG), pytest.raises(AqiUnavailable) as excinfo:
        chain.current(*DENVER_LATLON)

    error = excinfo.value
    assert key not in str(error)
    assert key not in repr(error)
    assert "http" not in str(error).lower().replace("http 4", "").replace("http 5", "")
    # Nothing chained that a traceback in the log would print.
    assert error.__cause__ is None
    assert key not in caplog.text


@pytest.mark.parametrize("kind", ["airnow", "purpleair"])
@pytest.mark.parametrize("status", [401, 403])
def test_rejected_key_says_so(kind, status):
    provider, _ = _keyed_provider(kind, lambda request: httpx.Response(status))
    with pytest.raises(AqiUnavailable, match=f"rejected the API key \\(HTTP {status}\\)"):
        provider.current(*DENVER_LATLON)


def test_error_messages_name_the_service():
    down = lambda request: httpx.Response(503)  # noqa: E731
    for provider, label in [
        (AirNowProvider(AIRNOW_KEY, client=mock_client(down)), "AirNow"),
        (PurpleAirProvider(PURPLEAIR_KEY, client=mock_client(down)), "PurpleAir"),
        (OpenMeteoAqiProvider(client=mock_client(down)), "Open-Meteo"),
    ]:
        with pytest.raises(AqiUnavailable, match=f"{label} returned HTTP 503"):
            provider.current(*DENVER_LATLON)


def test_request_addresses_stay_out_of_the_log(caplog):
    """httpx logs each request URL at INFO, the level the daemon runs at.
    One of those URLs is the ntfy topic, another the street address."""
    open_meteo = OpenMeteoAqiProvider(client=mock_client(respond_with(open_meteo_payload(42))))
    with caplog.at_level(logging.INFO):
        open_meteo.current(*DENVER_LATLON)
    assert caplog.text == ""


def test_even_with_request_logging_on_the_airnow_key_is_left_out(caplog):
    airnow = AirNowProvider(
        AIRNOW_KEY, client=mock_client(respond_with(airnow_payload(("PM2.5", 42))))
    )
    open_meteo = OpenMeteoAqiProvider(client=mock_client(respond_with(open_meteo_payload(42))))

    with caplog.at_level(logging.INFO, logger="httpx"):
        assert airnow.current(*DENVER_LATLON).aqi == 42
        assert open_meteo.current(*DENVER_LATLON).aqi == 42

    assert AIRNOW_KEY not in caplog.text
    assert "API_KEY" not in caplog.text
    # Only the keyed URL is kept out for someone who asked for the others.
    assert OPEN_METEO_HOST in caplog.text


# ---- fallback chain ----------------------------------------------------------------------------------


def test_fallback_uses_the_first_provider_that_answers():
    first, second, third = StubAqi(error="first is down"), StubAqi(88), StubAqi(12)
    chain = FallbackAqiProvider([first, second, third])

    assert chain.current(*DENVER_LATLON).aqi == 88
    assert (len(first.calls), len(second.calls), len(third.calls)) == (1, 1, 0)


def test_fallback_does_not_bother_later_providers_when_the_first_works():
    first, second = StubAqi(40), StubAqi(90)
    assert FallbackAqiProvider([first, second]).current(*DENVER_LATLON).aqi == 40
    assert second.calls == []


def test_fallback_with_everything_down_reports_every_reason():
    chain = FallbackAqiProvider([StubAqi(error="AirNow returned HTTP 500"),
                                 StubAqi(error="No PurpleAir sensors reporting nearby")])
    with pytest.raises(AqiUnavailable) as excinfo:
        chain.current(*DENVER_LATLON)
    assert "AirNow returned HTTP 500" in str(excinfo.value)
    assert "No PurpleAir sensors reporting nearby" in str(excinfo.value)


def test_empty_fallback_chain_is_unavailable():
    with pytest.raises(AqiUnavailable, match="no AQI provider is configured"):
        FallbackAqiProvider([]).current(*DENVER_LATLON)


# ---- cache -----------------------------------------------------------------------------------------------


def test_cache_reuses_a_reading_for_thirty_minutes():
    inner, wall = StubAqi(80), Ticker()
    cached = CachedAqiProvider(inner, wall_clock=wall)

    assert cached.current(*DENVER_LATLON).aqi == 80
    inner.aqi = 160
    wall.advance(29 * 60 + 59)
    assert cached.current(*DENVER_LATLON).aqi == 80
    assert len(inner.calls) == 1

    wall.advance(1)
    assert cached.current(*DENVER_LATLON).aqi == 160
    assert len(inner.calls) == 2


def test_cache_remembers_a_failure_briefly_so_a_dead_api_is_not_hammered():
    inner, wall = StubAqi(error="AirNow returned HTTP 500"), Ticker()
    cached = CachedAqiProvider(inner, wall_clock=wall)

    with pytest.raises(AqiUnavailable, match="HTTP 500"):
        cached.current(*DENVER_LATLON)
    wall.advance(4 * 60 + 59)
    with pytest.raises(AqiUnavailable, match="HTTP 500"):
        cached.current(*DENVER_LATLON)
    assert len(inner.calls) == 1

    # After five minutes it tries again, and recovers.
    inner.error, inner.aqi = None, 55
    wall.advance(1)
    assert cached.current(*DENVER_LATLON).aqi == 55
    assert len(inner.calls) == 2


def test_cache_is_per_location():
    inner = StubAqi(80)
    cached = CachedAqiProvider(inner, wall_clock=Ticker())
    cached.current(39.74, -104.99)
    cached.current(39.7401, -104.9901)   # Same block: same reading.
    cached.current(40.71, -74.01)        # Another city.
    assert inner.calls == [(39.74, -104.99), (40.71, -74.01)]


def test_cache_survives_a_restart_through_its_store():
    """`poll-once` under cron is a new process every run; the store is what
    gets saved between them."""
    forecast = ((datetime(2024, 6, 16, 3, tzinfo=timezone.utc), 120.0),)

    class Forecasting(StubAqi):
        def current(self, latitude, longitude):
            super().current(latitude, longitude)
            return AqiReading(aqi=150.0, source="open_meteo", pollutant="PM2.5", hourly=forecast)

    store: dict[str, Any] = {}
    wall = Ticker()
    CachedAqiProvider(Forecasting(150), store=store, wall_clock=wall).current(*DENVER_LATLON)

    saved = json.loads(json.dumps(store))     # What a state file would hold.
    after_restart = StubAqi(error="should not be asked")
    wall.advance(600)
    reading = CachedAqiProvider(after_restart, store=saved, wall_clock=wall).current(*DENVER_LATLON)

    assert reading == AqiReading(aqi=150.0, source="open_meteo", pollutant="PM2.5", hourly=forecast)
    assert after_restart.calls == []


@pytest.mark.parametrize(
    "entry",
    [
        {"fetched_at": 1000.0, "reading": {"source": "airnow"}},
        {"fetched_at": 1000.0, "reading": {"aqi": "lots", "source": "airnow"}},
        {"fetched_at": 1000.0, "reading": None},
        "garbage",
        {"fetched_at": 5000.0, "reading": {"aqi": 10, "source": "airnow"}},
    ],
    ids=["missing value", "bad value", "null reading", "not a dict", "from the future"],
)
def test_unreadable_or_implausible_cache_entry_is_refetched(entry):
    inner = StubAqi(70)
    store = {"39.74,-104.99": entry}
    cached = CachedAqiProvider(inner, store=store, wall_clock=Ticker(1000.0))
    assert cached.current(*DENVER_LATLON).aqi == 70
    assert len(inner.calls) == 1


def test_cache_reports_the_name_of_what_it_wraps():
    assert CachedAqiProvider(StubAqi(1)).name == "stub"


# ---- building the provider from config ------------------------------------------------------------------------


def _order_tried(gating: GatingConfig) -> list[str]:
    """Which services `make_aqi_provider` asks, in order, when all are down."""
    hosts: list[str] = []

    def down(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(500)

    provider = make_aqi_provider(gating, client=mock_client(down))
    assert provider is not None
    with pytest.raises(AqiUnavailable):
        provider.current(*DENVER_LATLON)
    names = {AIRNOW_HOST: "airnow", PURPLEAIR_HOST: "purpleair", OPEN_METEO_HOST: "open_meteo"}
    return [names[h] for h in hosts]


def test_no_provider_when_the_gate_is_off():
    """With no AQI limit there is no reason to tell another service where the house is."""
    assert make_aqi_provider(GatingConfig()) is None
    assert make_aqi_provider(GatingConfig(airnow_api_key=AIRNOW_KEY, aqi_provider="airnow")) is None
    assert make_aqi_provider(GatingConfig(max_dew_point_f=60)) is None


def test_gate_at_zero_is_still_on():
    assert make_aqi_provider(GatingConfig(max_aqi=0)) is not None


def test_auto_without_keys_uses_only_the_keyless_service():
    assert _order_tried(GatingConfig(max_aqi=100)) == ["open_meteo"]


def test_auto_prefers_airnow_then_purpleair_then_open_meteo():
    gating = GatingConfig(max_aqi=100, airnow_api_key=AIRNOW_KEY, purpleair_api_key=PURPLEAIR_KEY)
    assert _order_tried(gating) == ["airnow", "purpleair", "open_meteo"]


def test_auto_skips_a_service_that_has_no_key():
    gating = GatingConfig(max_aqi=100, purpleair_api_key=PURPLEAIR_KEY)
    assert _order_tried(gating) == ["purpleair", "open_meteo"]


def test_chosen_provider_goes_first_and_the_rest_are_fallbacks():
    keys = {"airnow_api_key": AIRNOW_KEY, "purpleair_api_key": PURPLEAIR_KEY}
    assert _order_tried(GatingConfig(max_aqi=100, aqi_provider="purpleair", **keys)) == [
        "purpleair", "airnow", "open_meteo",
    ]
    assert _order_tried(GatingConfig(max_aqi=100, aqi_provider="open_meteo", **keys)) == [
        "open_meteo", "airnow", "purpleair",
    ]
    assert _order_tried(GatingConfig(max_aqi=100, aqi_provider="airnow", **keys)) == [
        "airnow", "purpleair", "open_meteo",
    ]


def test_chosen_provider_without_a_key_falls_back_and_says_so(caplog):
    with caplog.at_level(logging.WARNING, logger="nightcool.aqi"):
        order = _order_tried(GatingConfig(max_aqi=100, aqi_provider="airnow"))
    assert order == ["open_meteo"]
    assert "airnow" in caplog.text
    assert "no API key" in caplog.text


def test_built_provider_caches_in_the_store_it_is_given():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json=open_meteo_payload(42))

    store: dict[str, Any] = {}
    provider = make_aqi_provider(GatingConfig(max_aqi=100), client=mock_client(handler), store=store)

    assert provider.current(*DENVER_LATLON).aqi == 42
    assert provider.current(*DENVER_LATLON).aqi == 42
    assert calls == [OPEN_METEO_HOST]
    assert json.loads(json.dumps(store))     # JSON-friendly, so it can live in state.json.


def test_built_provider_falls_through_to_the_next_service():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == AIRNOW_HOST:
            return httpx.Response(200, json=[])       # No monitor nearby.
        return httpx.Response(200, json=open_meteo_payload(64))

    gating = GatingConfig(max_aqi=100, airnow_api_key=AIRNOW_KEY)
    reading = make_aqi_provider(gating, client=mock_client(handler)).current(*DENVER_LATLON)
    assert (reading.aqi, reading.source) == (64.0, "open_meteo")


# ---- stamping AQI onto the forecast --------------------------------------------------------------------------------


EVENING_UTC = datetime(2024, 6, 16, 2, 0, tzinfo=timezone.utc)   # 20:00 in Denver


def test_apply_aqi_without_a_reading_changes_nothing():
    forecast = steady_hours(EVENING_UTC, 60.0, 3)
    assert apply_aqi(forecast, None) == forecast
    assert all(h.aqi is None for h in apply_aqi(forecast, None))


def test_apply_aqi_assumes_current_air_persists_when_there_is_no_forecast():
    forecast = steady_hours(EVENING_UTC, 60.0, 4)
    stamped = apply_aqi(forecast, AqiReading(aqi=150.0, source="airnow"))
    assert [h.aqi for h in stamped] == [150.0] * 4
    # Nothing else about the hours changes, and the input is left alone.
    assert [h.temperature_f for h in stamped] == [60.0] * 4
    assert all(h.aqi is None for h in forecast)


def test_apply_aqi_uses_the_observation_now_and_the_providers_forecast_later():
    forecast = steady_hours(EVENING_UTC, 60.0, 4)
    reading = AqiReading(
        aqi=150.0,
        source="open_meteo",
        hourly=(
            (EVENING_UTC, 999.0),                          # Hour 0 is what was observed, not modeled.
            (EVENING_UTC + timedelta(hours=1), 120.0),
            (EVENING_UTC + timedelta(hours=3), 40.0),
        ),
    )
    stamped = apply_aqi(forecast, reading)
    # Hour 2 has no forecast value, so the current air is assumed to persist.
    assert [h.aqi for h in stamped] == [150.0, 120.0, 150.0, 40.0]


def test_apply_aqi_matches_local_time_forecasts_to_utc_hours():
    local = EVENING_UTC.astimezone(DENVER)
    forecast = steady_hours(local, 60.0, 3)
    reading = AqiReading(
        aqi=150.0, source="open_meteo",
        hourly=((EVENING_UTC + timedelta(hours=1), 120.0), (EVENING_UTC + timedelta(hours=2), 90.0)),
    )
    assert [h.aqi for h in apply_aqi(forecast, reading)] == [150.0, 120.0, 90.0]


def test_apply_aqi_with_naive_timestamps_falls_back_to_persistence():
    naive = [hour(datetime(2024, 6, 15, 20) + timedelta(hours=i), 60.0) for i in range(3)]
    reading = AqiReading(aqi=150.0, source="open_meteo",
                         hourly=((EVENING_UTC + timedelta(hours=1), 20.0),))
    assert [h.aqi for h in apply_aqi(naive, reading)] == [150.0] * 3


def test_apply_aqi_on_an_empty_forecast():
    assert apply_aqi([], AqiReading(aqi=150.0, source="airnow")) == []


# ---- the acceptance test: AQI 150 with a limit of 100 blocks OPEN -----------------------------------------------------


def _smoky(kind: str):
    """A service response that works out to an AQI of 150, and the gating config for it."""
    if kind == "airnow":
        return airnow_payload(("O3", 60), ("PM2.5", 150)), {"airnow_api_key": AIRNOW_KEY}
    if kind == "purpleair":
        # 0.52 * 102.1 - 0.086 * 40 + 5.75 = 55.4 µg/m³ → AQI 150.
        return purpleair_payload((102.1, 40.0)), {"purpleair_api_key": PURPLEAIR_KEY}
    return open_meteo_payload(150), {}


def _clean(kind: str):
    if kind == "airnow":
        return airnow_payload(("O3", 30), ("PM2.5", 40))
    if kind == "purpleair":
        return purpleair_payload((10.0, 40.0))
    return open_meteo_payload(40)


@pytest.mark.parametrize("kind", ["airnow", "purpleair", "open_meteo"])
def test_aqi_150_with_a_limit_of_100_blocks_open(kind, make_runtime, clock):
    smoky_payload, keys = _smoky(kind)
    payload = {"current": smoky_payload}
    cfg = make_config(gating=GatingConfig(max_aqi=100, aqi_provider=kind, **keys))
    aqi = make_aqi_provider(
        cfg.gating, client=mock_client(lambda request: httpx.Response(200, json=payload["current"]))
    )
    # A cool, dry evening: without the smoke this is a clear "open the windows".
    rt = make_runtime(cfg, weather=ScriptedWeather(steady_hours(clock.now, 62.0)), aqi=aqi)

    snap = rt.snapshot()

    assert snap.aqi is not None and snap.aqi.aqi == 150
    assert snap.forecast[0].aqi == 150
    assert snap.decision.action != "open"
    assert snap.decision.cause == "air_quality"
    assert "150" in snap.decision.reason and "100" in snap.decision.reason
    assert snap.problems == []

    # The same evening with clean air does say OPEN, so it is the gate doing the blocking.
    payload["current"] = _clean(kind)
    clean_rt = make_runtime(
        cfg,
        weather=ScriptedWeather(steady_hours(clock.now, 62.0)),
        aqi=make_aqi_provider(
            cfg.gating, client=mock_client(lambda request: httpx.Response(200, json=payload["current"]))
        ),
    )
    clean = clean_rt.snapshot()
    assert clean.decision.action == "open"
    assert clean.forecast[0].aqi is not None and clean.forecast[0].aqi <= 100


def test_aqi_exactly_at_the_limit_does_not_block(make_runtime):
    cfg = make_config(gating=GatingConfig(max_aqi=100))
    assert make_runtime(cfg, aqi=StubAqi(100)).snapshot().decision.action == "open"
    assert make_runtime(cfg, aqi=StubAqi(101)).snapshot().decision.action != "open"


def test_daemon_sends_no_open_notification_in_smoke(make_runtime):
    cfg = make_config(gating=GatingConfig(max_aqi=100))
    aqi = make_aqi_provider(
        cfg.gating,
        client=mock_client(lambda request: httpx.Response(200, json=open_meteo_payload(150))),
    )
    rt = make_runtime(cfg, aqi=aqi)
    notifier = RecordingNotifier()

    decision = run_once(rt, notifier=notifier)

    assert decision.action != "open"
    assert notifier.sent == []
    assert rt.window_state().last_action != "open"


def test_daemon_tells_you_to_close_when_smoke_arrives_while_windows_are_open(make_runtime, clock):
    cfg = make_config(gating=GatingConfig(max_aqi=100))
    air = StubAqi(40)
    rt = make_runtime(cfg, aqi=air)
    notifier = RecordingNotifier()

    run_once(rt, notifier=notifier)
    assert notifier.titles == ["Open the windows"]

    clock.advance(minutes=15)
    air.aqi = 150
    decision = run_once(rt, notifier=notifier)

    assert decision.action == "close"
    assert notifier.titles == ["Open the windows", "Close the windows"]
    assert "150" in notifier.sent[-1][1]
    assert rt.window_state().last_action == "close"
