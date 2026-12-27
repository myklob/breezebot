"""Weather providers: the NWS client, the cache in front of it, and the mock."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from nightcool.providers.weather import (
    CachedWeatherProvider,
    MockWeatherProvider,
    NWSProvider,
    WeatherError,
    format_coordinate,
    parse_grid_gusts,
    parse_valid_time,
    parse_wind_direction_deg,
    parse_wind_speed_mph,
)

from .conftest import Clock, ScriptedWeather, Ticker, hour, mock_client, steady_hours


FIXTURE = Path(__file__).parent / "fixtures" / "nws_sample.json"
MDT = timezone(timedelta(hours=-6))
HOURLY_URL = "https://api.weather.gov/gridpoints/BOU/62,61/forecast/hourly"
GRID_URL = "https://api.weather.gov/gridpoints/BOU/62,61"
# Before the first period of every forecast built below.
EVENING = datetime(2024, 6, 15, 21, 30, tzinfo=MDT)


def period(start: datetime, temp: float = 68, **extra: Any) -> dict[str, Any]:
    """One hourly period shaped like the NWS hourly forecast."""
    body: dict[str, Any] = {
        "startTime": start.isoformat(),
        "endTime": (start + timedelta(hours=1)).isoformat(),
        "temperature": temp,
        "temperatureUnit": "F",
        "probabilityOfPrecipitation": {"unitCode": "wmoUnit:percent", "value": 5},
        "dewpoint": {"unitCode": "wmoUnit:degC", "value": 10.0},
        "windSpeed": "8 mph",
        "windDirection": "NW",
    }
    body.update(extra)
    return body


def night_periods(count: int = 6, first: datetime | None = None) -> list[dict[str, Any]]:
    first = first or datetime(2024, 6, 15, 22, 0, tzinfo=MDT)
    return [period(first + timedelta(hours=i), temp=68 - 2 * i) for i in range(count)]


class FakeNws:
    """api.weather.gov, in miniature.

    Each path can be given a queue of responses; the last one repeats.
    """

    def __init__(
        self,
        periods: list[dict[str, Any]] | None = None,
        *,
        time_zone: str = "America/Denver",
        grid: dict[str, Any] | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.points_props: dict[str, Any] = {
            "forecastHourly": HOURLY_URL,
            "forecastGridData": GRID_URL,
            "timeZone": time_zone,
        }
        self.periods = periods if periods is not None else night_periods()
        self.grid = grid
        self.scripted: dict[str, list[httpx.Response | Exception]] = {}

    def script(self, kind: str, *responses: httpx.Response | Exception) -> None:
        """Queue responses for "points", "hourly" or "grid" requests."""
        self.scripted[kind] = list(responses)

    @staticmethod
    def kind_of(request: httpx.Request) -> str:
        path = request.url.path
        if path.startswith("/points/"):
            return "points"
        if path.endswith("/forecast/hourly"):
            return "hourly"
        return "grid"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        kind = self.kind_of(request)
        queue = self.scripted.get(kind)
        if queue:
            response = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(response, Exception):
                raise response
            return response
        if kind == "points":
            return httpx.Response(200, json={"properties": self.points_props})
        if kind == "hourly":
            return httpx.Response(200, json={"properties": {"periods": self.periods}})
        if self.grid is None:
            return httpx.Response(404, json={"detail": "no grid"})
        return httpx.Response(200, json=self.grid)

    def kinds(self) -> list[str]:
        return [self.kind_of(r) for r in self.requests]

    def provider(self, lat: float = 39.74, lon: float = -104.99, **kwargs: Any) -> NWSProvider:
        kwargs.setdefault("clock", Clock(EVENING))
        return NWSProvider(lat, lon, client=mock_client(self), **kwargs)


def gust_grid(*spans: tuple[str, float | None], uom: str = "wmoUnit:km_h-1") -> dict[str, Any]:
    return {
        "properties": {
            "windGust": {
                "uom": uom,
                "values": [{"validTime": valid, "value": value} for valid, value in spans],
            }
        }
    }


# ---- wind strings ---------------------------------------------------------------


def test_parse_wind_speed_single_value():
    assert parse_wind_speed_mph("8 mph") == 8.0


def test_parse_wind_speed_range_returns_upper():
    # Range strings like "5 to 10 mph" — we take the upper bound (worst case).
    assert parse_wind_speed_mph("5 to 10 mph") == 10.0


def test_parse_wind_speed_empty():
    assert parse_wind_speed_mph(None) == 0.0
    assert parse_wind_speed_mph("") == 0.0
    assert parse_wind_speed_mph("calm") == 0.0


def test_parse_wind_direction_known_and_unknown():
    assert parse_wind_direction_deg("N") == 0.0
    assert parse_wind_direction_deg("ESE") == 112.5
    assert parse_wind_direction_deg("nw") == 315.0
    assert parse_wind_direction_deg(" SSW ") == 202.5
    # Unknown must not look like north. NWS sends "" on calm hours.
    assert parse_wind_direction_deg("") is None
    assert parse_wind_direction_deg("WAT") is None
    assert parse_wind_direction_deg(None) is None


# ---- coordinates NWS will not redirect ----------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (39.7400000001, "39.74"),      # float noise from a geocoder
        (39.7400, "39.74"),            # trailing zeros
        (-104.990000, "-104.99"),
        (38.897699999, "38.8977"),     # rounds to 4 places
        (64.123456789, "64.1235"),
        (-77.03650000001, "-77.0365"),
        (40.0, "40"),                  # no dangling decimal point
        (-105.00004, "-105"),
        (100.0, "100"),                # zeros before the point are kept
        (-0.5, "-0.5"),
        (0.0, "0"),
        (-0.00001, "0"),               # never "-0"
        (0.00004, "0"),
    ],
)
def test_format_coordinate(value, expected):
    assert format_coordinate(value) == expected


@given(st.floats(min_value=-180, max_value=180, allow_nan=False))
def test_formatted_coordinate_is_canonical_and_close_to_the_input(value):
    text = format_coordinate(value)
    assert abs(float(text) - value) <= 0.00005 + 1e-9
    whole, _, decimals = text.partition(".")
    assert len(decimals) <= 4
    assert not decimals.endswith("0")
    assert not text.endswith(".")
    assert text != "-0"
    # Already-canonical text stays put: formatting twice changes nothing.
    assert format_coordinate(float(text)) == text


def test_points_lookup_uses_the_short_coordinate_form():
    nws = FakeNws()
    nws.provider(39.7400000001, -104.9900).hourly_forecast()
    assert nws.requests[0].url.path == "/points/39.74,-104.99"


def test_a_redirect_from_the_points_lookup_is_followed():
    nws = FakeNws()
    nws.script(
        "points",
        httpx.Response(301, headers={"Location": "/points/39.7392,-104.9903"}),
        httpx.Response(200, json={"properties": nws.points_props}),
    )
    hours = nws.provider(39.73921, -104.99031).hourly_forecast()

    assert len(hours) == 6
    assert [r.url.path for r in nws.requests[:2]] == [
        "/points/39.7392,-104.9903",
        "/points/39.7392,-104.9903",
    ]


def test_requests_identify_the_app_as_nws_asks():
    nws = FakeNws()
    nws.provider().hourly_forecast()
    for request in nws.requests:
        assert request.headers["User-Agent"].startswith("nightcool/")
        assert "geo+json" in request.headers["Accept"]


# ---- failures --------------------------------------------------------------------


def test_location_outside_the_us_gets_a_friendly_message():
    nws = FakeNws()
    nws.script(
        "points",
        httpx.Response(404, json={"detail": "Unable to provide data for requested point 51.5,-0.12"}),
    )
    with pytest.raises(WeatherError) as excinfo:
        nws.provider(51.5, -0.12).hourly_forecast()

    message = str(excinfo.value)
    assert "only covers the United States" in message
    assert "Unable to provide data for requested point" in message
    assert "http" not in message.lower()
    # A 4xx is an answer, not a hiccup: no retry.
    assert nws.kinds() == ["points"]


def test_404_on_the_forecast_itself_is_not_blamed_on_the_location():
    nws = FakeNws()
    nws.script("hourly", httpx.Response(404, json={"detail": "Not Found"}))
    with pytest.raises(WeatherError) as excinfo:
        nws.provider().hourly_forecast()
    assert "United States" not in str(excinfo.value)
    assert "HTTP 404" in str(excinfo.value)


def test_server_error_is_retried_once_and_then_succeeds():
    nws = FakeNws()
    nws.script(
        "hourly",
        httpx.Response(503),
        httpx.Response(200, json={"properties": {"periods": nws.periods}}),
    )
    hours = nws.provider().hourly_forecast()
    assert len(hours) == 6
    assert nws.kinds() == ["points", "hourly", "hourly"]


def test_server_error_twice_gives_up_after_exactly_one_retry():
    nws = FakeNws()
    nws.script("hourly", httpx.Response(500), httpx.Response(502))
    with pytest.raises(WeatherError, match="HTTP 502"):
        nws.provider().hourly_forecast()
    assert nws.kinds() == ["points", "hourly", "hourly"]


def test_connection_failure_is_retried_once_and_then_succeeds():
    nws = FakeNws()
    nws.script(
        "points",
        httpx.ConnectError("connection refused"),
        httpx.Response(200, json={"properties": nws.points_props}),
    )
    assert len(nws.provider().hourly_forecast()) == 6


def test_unreachable_service_gets_a_friendly_message():
    nws = FakeNws()
    nws.script("points", httpx.ConnectTimeout("timed out"))
    with pytest.raises(WeatherError, match="Could not reach the National Weather Service"):
        nws.provider().hourly_forecast()
    assert nws.kinds() == ["points", "points"]


def test_response_that_is_not_json_is_a_weather_error():
    nws = FakeNws()
    nws.script("hourly", httpx.Response(200, text="<html>maintenance</html>"))
    with pytest.raises(WeatherError, match="isn't JSON"):
        nws.provider().hourly_forecast()


def test_point_without_an_hourly_forecast_is_a_weather_error():
    nws = FakeNws()
    nws.points_props = {"timeZone": "Pacific/Guam"}
    with pytest.raises(WeatherError, match="no hourly forecast"):
        nws.provider(13.44, 144.79).hourly_forecast()


@pytest.mark.parametrize(
    "payload",
    [{}, {"properties": {}}, {"properties": None},
     {"properties": {"periods": [{"startTime": "2024-06-15T22:00:00-06:00"}]}},
     {"properties": {"periods": [{"startTime": "not a time", "temperature": 60}]}},
     {"properties": {"periods": [{"startTime": "2024-06-15T22:00:00-06:00", "temperature": None}]}}],
    ids=["empty", "no periods", "null properties", "period without temperature", "bad timestamp",
         "null temperature"],
)
def test_unexpected_forecast_shape_is_a_weather_error_not_a_crash(payload):
    nws = FakeNws()
    nws.script("hourly", httpx.Response(200, json=payload))
    with pytest.raises(WeatherError):
        nws.provider().hourly_forecast()


# ---- parsing the hourly forecast ---------------------------------------------------


def test_bundled_fixture_parses_end_to_end():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    nws = FakeNws(periods=data["properties"]["periods"])
    hours = nws.provider().hourly_forecast()

    assert len(hours) == 5
    first = hours[0]
    assert first.timestamp == datetime(2024, 6, 15, 22, 0, tzinfo=MDT)
    assert first.temperature_f == 68.0
    assert first.wind_speed_mph == 8.0
    assert first.wind_direction_deg == 315.0  # NW
    assert first.rain_chance_pct == 5.0
    # "5 to 10 mph" → upper bound 10; "S" → 180°.
    assert hours[3].wind_speed_mph == 10.0
    assert hours[3].wind_direction_deg == 180.0
    # null probabilityOfPrecipitation → 0.
    assert hours[4].rain_chance_pct == 0.0
    # The fixture predates the dewpoint field: unknown, not a made-up number.
    assert all(h.dew_point_f is None for h in hours)
    # Without gust data the sustained wind stands in.
    assert all(h.wind_gust_mph == h.wind_speed_mph for h in hours)
    assert all(h.aqi is None for h in hours)


def test_hours_argument_limits_the_result():
    nws = FakeNws(periods=night_periods(10))
    assert len(nws.provider().hourly_forecast(hours=3)) == 3
    assert len(nws.provider().hourly_forecast(hours=48)) == 10


def test_dew_point_is_converted_from_celsius():
    start = datetime(2024, 6, 15, 22, 0, tzinfo=MDT)
    nws = FakeNws(periods=[
        period(start, dewpoint={"unitCode": "wmoUnit:degC", "value": 15.0}),
        period(start + timedelta(hours=1), dewpoint={"unitCode": "wmoUnit:degC", "value": -1.6666666666666667}),
        period(start + timedelta(hours=2), dewpoint={"value": 20.0}),
        period(start + timedelta(hours=3), dewpoint={"unitCode": "wmoUnit:degF", "value": 55.0}),
        period(start + timedelta(hours=4), dewpoint={"unitCode": "wmoUnit:degC", "value": None}),
        period(start + timedelta(hours=5), dewpoint=None),
    ])
    dew_points = [h.dew_point_f for h in nws.provider().hourly_forecast()]

    assert dew_points[0] == pytest.approx(59.0)
    assert dew_points[1] == pytest.approx(29.0)
    assert dew_points[2] == pytest.approx(68.0)   # No unit given: NWS means Celsius.
    assert dew_points[3] == pytest.approx(55.0)   # Already Fahrenheit.
    assert dew_points[4] is None
    assert dew_points[5] is None


def test_celsius_temperatures_are_converted():
    start = datetime(2024, 6, 15, 22, 0, tzinfo=MDT)
    nws = FakeNws(periods=[period(start, temp=20, temperatureUnit="C")])
    assert nws.provider().hourly_forecast()[0].temperature_f == pytest.approx(68.0)


def test_gust_in_the_hourly_period_is_used_when_present():
    start = datetime(2024, 6, 15, 22, 0, tzinfo=MDT)
    nws = FakeNws(periods=[period(start, windSpeed="10 mph", windGust="25 mph")])
    first = nws.provider().hourly_forecast()[0]
    assert (first.wind_speed_mph, first.wind_gust_mph) == (10.0, 25.0)


# ---- periods that are already over ---------------------------------------------------


def test_periods_that_have_ended_are_dropped():
    """NWS sometimes serves a forecast whose first periods are in the past."""
    nws = FakeNws(periods=night_periods(6))  # 22:00, 23:00, 00:00, ...
    half_past_midnight = datetime(2024, 6, 16, 0, 30, tzinfo=MDT)
    hours = nws.provider(clock=Clock(half_past_midnight)).hourly_forecast()

    assert [h.timestamp.hour for h in hours] == [0, 1, 2, 3]
    assert hours[0].temperature_f == 64.0


def test_period_ending_exactly_now_is_over():
    nws = FakeNws(periods=night_periods(3))
    eleven = datetime(2024, 6, 15, 23, 0, tzinfo=MDT)
    hours = nws.provider(clock=Clock(eleven)).hourly_forecast()
    assert [h.timestamp.hour for h in hours] == [23, 0]


def test_clock_in_another_zone_compares_instants_not_wall_time():
    nws = FakeNws(periods=night_periods(3))
    # 05:30 UTC on the 16th is 23:30 MDT on the 15th.
    utc_now = datetime(2024, 6, 16, 5, 30, tzinfo=timezone.utc)
    hours = nws.provider(clock=Clock(utc_now)).hourly_forecast()
    assert [h.timestamp.hour for h in hours] == [23, 0]


def test_hours_limit_counts_from_the_first_live_period():
    nws = FakeNws(periods=night_periods(8))
    half_past_midnight = datetime(2024, 6, 16, 0, 30, tzinfo=MDT)
    hours = nws.provider(clock=Clock(half_past_midnight)).hourly_forecast(hours=2)
    assert [h.timestamp.hour for h in hours] == [0, 1]


def test_stale_forecast_with_nothing_left_is_empty_not_an_error():
    nws = FakeNws(periods=night_periods(3))
    next_day = datetime(2024, 6, 16, 12, 0, tzinfo=MDT)
    assert nws.provider(clock=Clock(next_day)).hourly_forecast() == []


def test_period_without_an_end_time_is_kept():
    periods = night_periods(2)
    del periods[0]["endTime"]
    nws = FakeNws(periods=periods)
    next_day = datetime(2024, 6, 16, 12, 0, tzinfo=MDT)
    hours = nws.provider(clock=Clock(next_day)).hourly_forecast()
    assert [h.timestamp.hour for h in hours] == [22]


# ---- gusts from the grid --------------------------------------------------------------


def test_valid_time_with_hours():
    start = datetime(2024, 6, 15, 22, 0, tzinfo=timezone.utc)
    assert parse_valid_time("2024-06-15T22:00:00+00:00/PT3H") == (start, start + timedelta(hours=3))


@pytest.mark.parametrize(
    ("duration", "expected"),
    [
        ("PT1H", timedelta(hours=1)),
        ("PT30M", timedelta(minutes=30)),
        ("PT1H30M", timedelta(hours=1, minutes=30)),
        ("P1D", timedelta(days=1)),
        ("P1DT6H", timedelta(days=1, hours=6)),
        ("P7DT17H", timedelta(days=7, hours=17)),
    ],
)
def test_valid_time_durations(duration, expected):
    start, end = parse_valid_time(f"2024-06-15T22:00:00-06:00/{duration}")
    assert start == datetime(2024, 6, 15, 22, 0, tzinfo=MDT)
    assert end - start == expected


@pytest.mark.parametrize(
    "text",
    ["", "2024-06-15T22:00:00+00:00", "2024-06-15T22:00:00+00:00/", "2024-06-15T22:00:00+00:00/3H",
     "2024-06-15T22:00:00+00:00/PT3X", "yesterday/PT1H", "2024-06-15T22:00:00+00:00/P1W"],
)
def test_unexpected_valid_time_is_none(text):
    assert parse_valid_time(text) is None


def test_grid_gusts_are_converted_from_kmh():
    spans = parse_grid_gusts(
        gust_grid(
            ("2024-06-16T04:00:00+00:00/PT2H", 32.18688),
            ("2024-06-16T06:00:00+00:00/PT1H", 0),
        )
    )
    assert len(spans) == 2
    start, end, mph = spans[0]
    assert start == datetime(2024, 6, 16, 4, 0, tzinfo=timezone.utc)
    assert end - start == timedelta(hours=2)
    assert mph == pytest.approx(20.0, abs=0.01)
    assert spans[1][2] == 0.0


def test_grid_gusts_in_metres_per_second_and_mph():
    ms = parse_grid_gusts(gust_grid(("2024-06-16T04:00:00+00:00/PT1H", 10), uom="wmoUnit:m_s-1"))
    assert ms[0][2] == pytest.approx(22.37, abs=0.01)
    mph = parse_grid_gusts(gust_grid(("2024-06-16T04:00:00+00:00/PT1H", 10), uom="mph"))
    assert mph[0][2] == 10.0


def test_grid_gusts_skip_gaps_and_garbage():
    spans = parse_grid_gusts(
        gust_grid(
            ("2024-06-16T04:00:00+00:00/PT1H", None),
            ("not a time", 12.0),
            ("2024-06-16T06:00:00+00:00/PT1H", 16.09344),
        )
    )
    assert [round(mph) for _, _, mph in spans] == [10]


@pytest.mark.parametrize("grid", [{}, {"properties": {}}, {"properties": {"windGust": {}}},
                                  {"properties": {"windGust": {"values": None}}}])
def test_grid_without_gusts_is_empty(grid):
    assert parse_grid_gusts(grid) == []


def test_gusts_come_from_the_grid_when_asked_for():
    periods = night_periods(4)  # 22:00, 23:00, 00:00, 01:00 MDT = 04:00..07:00 UTC
    for p in periods:
        p["windSpeed"] = "10 mph"
    grid = gust_grid(
        ("2024-06-16T04:00:00+00:00/PT2H", 48.28032),   # 30 mph for 22:00 and 23:00
        ("2024-06-16T06:00:00+00:00/PT1H", 8.04672),    # 5 mph at 00:00, below the sustained wind
    )
    nws = FakeNws(periods=periods, grid=grid)
    hours = nws.provider(include_gusts=True).hourly_forecast()

    assert nws.kinds() == ["points", "hourly", "grid"]
    assert str(nws.requests[-1].url) == GRID_URL
    assert hours[0].wind_gust_mph == pytest.approx(30.0, abs=0.01)
    assert hours[1].wind_gust_mph == pytest.approx(30.0, abs=0.01)
    # A gust is never reported below the sustained wind.
    assert hours[2].wind_gust_mph == 10.0
    # No grid span covers 01:00: the sustained wind stands in.
    assert hours[3].wind_gust_mph == 10.0
    assert [h.wind_speed_mph for h in hours] == [10.0] * 4


def test_grid_is_not_fetched_unless_gusts_are_wanted():
    nws = FakeNws(grid=gust_grid(("2024-06-16T04:00:00+00:00/PT8H", 80.0)))
    hours = nws.provider().hourly_forecast()
    assert nws.kinds() == ["points", "hourly"]
    assert all(h.wind_gust_mph == h.wind_speed_mph for h in hours)


@pytest.mark.parametrize(
    "grid_response",
    [
        httpx.Response(500),
        httpx.Response(404, json={"detail": "gone"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"properties": {"windGust": {"values": [
            {"validTime": "2024-06-16T04:00:00+00:00/PT8H", "value": "gale"}]}}}),
        httpx.Response(200, json={"properties": {"windGust": {"values": 7}}}),
        httpx.ReadTimeout("slow"),
    ],
    ids=["server error", "not found", "not json", "garbled value", "garbled layer", "timeout"],
)
def test_forecast_survives_an_unreadable_grid(grid_response):
    nws = FakeNws()
    nws.script("grid", grid_response)
    hours = nws.provider(include_gusts=True).hourly_forecast()

    assert len(hours) == 6
    assert all(h.wind_gust_mph == h.wind_speed_mph == 8.0 for h in hours)


def test_no_grid_url_means_no_gust_request():
    nws = FakeNws()
    del nws.points_props["forecastGridData"]
    hours = nws.provider(include_gusts=True).hourly_forecast()
    assert nws.kinds() == ["points", "hourly"]
    assert len(hours) == 6


# ---- time zone + remembered gridpoint ---------------------------------------------------


def test_timezone_comes_from_the_points_lookup():
    nws = FakeNws(time_zone="America/Anchorage")
    provider = nws.provider(61.22, -149.9)
    assert provider.timezone() == "America/Anchorage"
    assert nws.kinds() == ["points"]


def test_gridpoint_is_looked_up_once_per_provider():
    nws = FakeNws()
    provider = nws.provider()
    provider.timezone()
    provider.hourly_forecast()
    provider.hourly_forecast()
    provider.timezone()
    assert nws.kinds() == ["points", "hourly", "hourly"]


def test_metadata_is_unknown_until_resolved_then_json_friendly():
    nws = FakeNws()
    provider = nws.provider()
    assert provider.metadata is None

    provider.timezone()

    assert json.loads(json.dumps(provider.metadata)) == {
        "forecast_hourly": HOURLY_URL,
        "grid_data": GRID_URL,
        "timezone": "America/Denver",
        "resolved_at": EVENING.isoformat(),
    }


def test_remembered_metadata_skips_the_points_lookup():
    first = FakeNws(grid=gust_grid(("2024-06-16T04:00:00+00:00/PT8H", 48.28032)))
    earlier = first.provider()
    earlier.timezone()
    remembered = json.loads(json.dumps(earlier.metadata))  # As it comes back from state.json.

    nws = FakeNws(grid=first.grid)
    nws.script("points", AssertionError("the points lookup should have been skipped"))
    provider = nws.provider(metadata=remembered, include_gusts=True)

    assert provider.timezone() == "America/Denver"
    hours = provider.hourly_forecast()
    assert nws.kinds() == ["hourly", "grid"]
    assert hours[0].wind_gust_mph == pytest.approx(30.0, abs=0.01)


@pytest.mark.parametrize("metadata", [None, {}, {"timezone": "America/Denver"}, {"forecast_hourly": ""}])
def test_incomplete_metadata_is_ignored(metadata):
    nws = FakeNws()
    provider = nws.provider(metadata=metadata)
    assert len(provider.hourly_forecast()) == 6
    assert nws.kinds() == ["points", "hourly"]


def test_metadata_handed_out_cannot_corrupt_the_provider():
    nws = FakeNws()
    provider = nws.provider()
    provider.timezone()
    provider.metadata["forecast_hourly"] = "https://example.invalid/"
    assert len(provider.hourly_forecast()) == 6


# ---- the cache -----------------------------------------------------------------------------


NIGHT = datetime(2024, 6, 15, 20, 0, tzinfo=timezone.utc)


def _cached(inner, *, at: datetime = NIGHT, ttl_s: float = 600.0):
    ticker, clock = Ticker(), Clock(at)
    return CachedWeatherProvider(inner, ttl_s=ttl_s, monotonic=ticker, clock=clock), ticker, clock


def test_cache_serves_repeat_requests_without_refetching():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 12))
    cached, ticker, _ = _cached(inner)

    first = cached.hourly_forecast(hours=12)
    ticker.advance(599)
    second = cached.hourly_forecast(hours=12)

    assert first == second
    assert inner.forecast_calls == 1


def test_cache_refetches_once_the_ttl_has_passed():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 12))
    cached, ticker, _ = _cached(inner)
    cached.hourly_forecast(hours=12)

    ticker.advance(600)
    inner.hours = steady_hours(NIGHT, 55.0, 12)
    fresh = cached.hourly_forecast(hours=12)

    assert inner.forecast_calls == 2
    assert fresh[0].temperature_f == 55.0


def test_cache_default_ttl_is_ten_minutes():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 12))
    ticker = Ticker()
    cached = CachedWeatherProvider(inner, monotonic=ticker, clock=Clock(NIGHT))
    cached.hourly_forecast()
    ticker.advance(9 * 60 + 59)
    cached.hourly_forecast()
    assert inner.forecast_calls == 1
    ticker.advance(1)
    cached.hourly_forecast()
    assert inner.forecast_calls == 2


def test_asking_for_fewer_hours_is_served_from_the_cache():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 24))
    cached, _, _ = _cached(inner)
    cached.hourly_forecast(hours=24)
    assert len(cached.hourly_forecast(hours=6)) == 6
    assert inner.forecast_calls == 1


def test_asking_for_more_hours_than_cached_refetches():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 24))
    cached, _, _ = _cached(inner)
    assert len(cached.hourly_forecast(hours=6)) == 6
    assert len(cached.hourly_forecast(hours=24)) == 24
    assert inner.forecast_calls == 2


def test_cached_hours_that_have_passed_are_trimmed():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 6))  # 20:00 .. 01:00
    cached, _, clock = _cached(inner)
    assert cached.hourly_forecast(hours=6)[0].timestamp == NIGHT

    clock.set(NIGHT + timedelta(minutes=59))
    assert cached.hourly_forecast(hours=6)[0].timestamp == NIGHT          # still in progress

    clock.set(NIGHT + timedelta(hours=1))
    assert cached.hourly_forecast(hours=6)[0].timestamp == NIGHT + timedelta(hours=1)

    clock.set(NIGHT + timedelta(hours=2, minutes=30))
    remaining = cached.hourly_forecast(hours=6)
    assert [h.timestamp - NIGHT for h in remaining] == [timedelta(hours=h) for h in (2, 3, 4, 5)]
    assert inner.forecast_calls == 1


def test_cache_leaves_naive_timestamps_alone():
    naive = [hour(datetime(2024, 6, 15, 20, 0) + timedelta(hours=i), 60.0) for i in range(3)]
    cached, _, clock = _cached(ScriptedWeather(naive))
    clock.set(NIGHT + timedelta(days=2))
    assert cached.hourly_forecast(hours=3) == naive


def test_cache_does_not_remember_a_failure():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 6), error=WeatherError("down"))
    cached, _, _ = _cached(inner)
    with pytest.raises(WeatherError):
        cached.hourly_forecast(hours=6)

    inner.error = None
    assert len(cached.hourly_forecast(hours=6)) == 6


def test_cache_keeps_serving_the_last_good_forecast_inside_the_ttl_even_if_upstream_dies():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 6))
    cached, ticker, _ = _cached(inner)
    cached.hourly_forecast(hours=6)
    inner.error = WeatherError("down")
    ticker.advance(300)
    assert len(cached.hourly_forecast(hours=6)) == 6


def test_callers_cannot_corrupt_the_cache():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 6))
    cached, _, _ = _cached(inner)
    cached.hourly_forecast(hours=6).clear()
    assert len(cached.hourly_forecast(hours=6)) == 6


def test_cache_passes_the_time_zone_through():
    cached, _, _ = _cached(ScriptedWeather([], timezone="America/Chicago"))
    assert cached.timezone() == "America/Chicago"


# ---- the mock + the old import path ------------------------------------------------------------


def test_mock_provider_returns_what_it_was_given():
    hours = steady_hours(NIGHT, 60.0, 5)
    mock = MockWeatherProvider(hours, timezone="America/Denver")
    assert mock.hourly_forecast(hours=3) == hours[:3]
    assert mock.hourly_forecast() == hours
    assert mock.timezone() == "America/Denver"
    assert MockWeatherProvider(hours).timezone() is None


def test_old_import_path_still_works():
    import nightcool.weather as old

    assert old.NWSProvider is NWSProvider
    assert old.MockWeatherProvider is MockWeatherProvider
    assert old.WeatherError is WeatherError
    assert old.CachedWeatherProvider is CachedWeatherProvider
    assert old.parse_wind_speed_mph is parse_wind_speed_mph


# ---- a refresh that fails -----------------------------------------------------------------


def test_one_failed_refresh_leaves_the_last_forecast_in_place():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 24))
    cached, ticker, clock = _cached(inner)
    assert len(cached.hourly_forecast(hours=12)) == 12
    assert cached.stale_reason is None

    inner.error = WeatherError("The weather service is down.")
    ticker.advance(3600)
    clock.advance(hours=1)
    hours = cached.hourly_forecast(hours=12)
    # What has passed is dropped, and the failure isn't hidden.
    assert hours[0].timestamp == NIGHT.replace(minute=0) + timedelta(hours=1)
    assert "The weather service is down." in cached.stale_reason
    assert "last forecast" in cached.stale_reason

    inner.error = None
    cached.hourly_forecast(hours=12)
    assert cached.stale_reason is None


def test_a_forecast_older_than_three_hours_is_not_served():
    inner = ScriptedWeather(steady_hours(NIGHT, 60.0, 24))
    cached, ticker, clock = _cached(inner)
    cached.hourly_forecast(hours=12)
    inner.error = WeatherError("down")
    ticker.advance(3 * 3600 - 1)
    clock.advance(hours=3)
    assert cached.hourly_forecast(hours=12)
    ticker.advance(1)
    with pytest.raises(WeatherError):
        cached.hourly_forecast(hours=12)


def test_a_failure_with_nothing_in_memory_is_a_failure():
    inner = ScriptedWeather()
    inner.error = WeatherError("down")
    cached, _, _ = _cached(inner)
    with pytest.raises(WeatherError):
        cached.hourly_forecast()


# ---- when the weather service redraws its grid ----------------------------------------------

NEW_HOURLY_URL = HOURLY_URL.replace("/gridpoints/", "/gridpoints/NEW-")
GONE = httpx.Response(404, json={"detail": "Not Found"})


def _moved(nws: FakeNws) -> FakeNws:
    """The house's grid cell now has another address; the old one is gone."""
    nws.points_props = {**nws.points_props, "forecastHourly": NEW_HOURLY_URL}
    answer = nws.__call__

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == HOURLY_URL:
            nws.requests.append(request)
            return GONE
        return answer(request)

    nws.answer = handler        # type: ignore[attr-defined]
    return nws


def _saved(**changes: Any) -> dict[str, Any]:
    return {"forecast_hourly": HOURLY_URL, "grid_data": GRID_URL, "timezone": "America/Denver",
            "resolved_at": (EVENING - timedelta(days=1)).isoformat(), **changes}


def test_a_forecast_address_that_is_gone_is_looked_up_again():
    nws = _moved(FakeNws())
    provider = NWSProvider(
        39.74, -104.99, client=mock_client(nws.answer), clock=Clock(EVENING), metadata=_saved()
    )
    assert provider.hourly_forecast(hours=3)
    assert nws.kinds() == ["hourly", "points", "hourly"]
    assert provider.metadata["forecast_hourly"] == NEW_HOURLY_URL
    provider.hourly_forecast(hours=3)
    assert nws.kinds()[3:] == ["hourly"]


def test_a_forecast_that_is_gone_everywhere_is_an_error_and_not_a_loop():
    nws = FakeNws()
    nws.script("hourly", GONE)
    provider = nws.provider(metadata=_saved())
    with pytest.raises(WeatherError, match="HTTP 404"):
        provider.hourly_forecast()
    assert nws.kinds() == ["hourly", "points"]


@pytest.mark.parametrize("status", [500, 503, 429])
def test_other_failures_do_not_cost_a_lookup(status):
    nws = FakeNws()
    nws.script("hourly", httpx.Response(status, json={}))
    with pytest.raises(WeatherError):
        nws.provider(metadata=_saved()).hourly_forecast()
    assert "points" not in nws.kinds()


@pytest.mark.parametrize("saved", [
    _saved(resolved_at=(EVENING - timedelta(days=8)).isoformat()),
    {k: v for k, v in _saved().items() if k != "resolved_at"},      # From an earlier version.
    _saved(resolved_at="last Tuesday"),
], ids=["a week old", "undated", "garbled"])
def test_the_grid_cell_is_looked_up_again_now_and_then(saved):
    nws = FakeNws()
    provider = nws.provider(metadata=saved)
    provider.hourly_forecast()
    provider.hourly_forecast()
    assert nws.kinds() == ["points", "hourly", "hourly"]

    # And if that lookup fails, the old one will do.
    nws = FakeNws()
    nws.script("points", httpx.Response(503, json={}))
    assert nws.provider(metadata=saved).hourly_forecast()


def test_errors_about_the_lookup_leave_out_where_the_house_is():
    nws = FakeNws()
    nws.script("points", httpx.Response(503, json={}))
    with pytest.raises(WeatherError) as excinfo:
        nws.provider().hourly_forecast()
    assert "HTTP 503" in str(excinfo.value) and "39.74" not in str(excinfo.value)
