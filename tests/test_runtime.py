"""`Runtime`: where the house is, what time it is there, and one snapshot of
everything the engine needs."""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import ANY
from zoneinfo import ZoneInfo

import httpx
import pytest

from nightcool.config import (
    AppConfig,
    ConfigStore,
    GatingConfig,
    IndoorTempConfig,
    Location,
    NotificationConfig,
    WarningPrefs,
    WebPushConfig,
    WebServerConfig,
    Window,
)
from nightcool.engine import WindowState
from nightcool.notifiers import ConsoleNotifier, WebPushNotifier, generate_vapid_keys
from nightcool.providers.geocode import GeocodeError, GeocodeResult
from nightcool.providers.weather import CachedWeatherProvider, WeatherError
from nightcool.runtime import (
    Problem,
    Runtime,
    SetupRequired,
    window_state_from,
    window_state_into,
)
from nightcool.state import add_subscription, list_subscriptions, read_state, update_state, write_state

from .conftest import (
    DENVER,
    SATURDAY_EVENING,
    UTC,
    Clock,
    ScriptedWeather,
    StubAqi,
    Ticker,
    make_config,
    steady_hours,
    weather_down,
)
from .test_notifiers import Browser, PushService
from .test_weather import GRID_URL, HOURLY_URL, FakeNws, gust_grid, period


ADDRESS = "1 Main St, Denver CO"
POINT = "39.7400,-104.9900"


def remembered_gridpoint(time_zone: str | None, point: str = POINT) -> dict[str, Any]:
    """state.json as left behind by an earlier forecast for `point`."""
    return {
        "nws_cache": {
            "point": point,
            "metadata": {"forecast_hourly": HOURLY_URL, "grid_data": GRID_URL, "timezone": time_zone},
        }
    }


def somewhere(**fields: Any) -> AppConfig:
    """The usual config, at the usual coordinates, but with `location` overridden."""
    location = {"latitude": 39.74, "longitude": -104.99}
    location.update(fields)
    return make_config(location=Location(**location))


class CountingGeocoder:
    def __init__(self, result: GeocodeResult | Exception) -> None:
        self.result = result
        self.addresses: list[str] = []

    def __call__(self, address: str) -> GeocodeResult:
        self.addresses.append(address)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def no_geocoding(address: str) -> GeocodeResult:
    raise AssertionError(f"should not have geocoded {address!r}")


@pytest.fixture
def honolulu_machine():
    """Pretend this computer's own clock is set to Hawaii."""
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "Pacific/Honolulu")
        time.tzset()
        yield
    time.tzset()


# ---- where the house is -----------------------------------------------------------------


def test_explicit_coordinates_are_used_as_given(make_runtime):
    rt = make_runtime(geocoder=no_geocoding)
    assert rt.coordinates() == (39.74, -104.99)
    assert rt.is_set_up


def test_coordinates_win_over_an_address(make_runtime):
    rt = make_runtime(somewhere(address=ADDRESS), geocoder=no_geocoding)
    assert rt.coordinates() == (39.74, -104.99)


def test_address_is_geocoded_once_and_remembered_across_restarts(make_runtime, state_path):
    geocoder = CountingGeocoder(GeocodeResult(39.7392, -104.9903, "1 MAIN ST, DENVER, CO, 80202"))
    cfg = make_config(location=Location(address=ADDRESS, timezone="America/Denver"))

    rt = make_runtime(cfg, geocoder=geocoder)
    assert rt.coordinates() == (39.7392, -104.9903)
    rt.coordinates()
    rt.snapshot()
    restarted = make_runtime(cfg, geocoder=geocoder)
    assert restarted.coordinates() == (39.7392, -104.9903)

    assert geocoder.addresses == [ADDRESS]
    assert read_state(state_path)["location_cache"] == {
        "address": ADDRESS,
        "latitude": 39.7392,
        "longitude": -104.9903,
        "matched_address": "1 MAIN ST, DENVER, CO, 80202",
    }


def test_a_new_address_is_geocoded_again(make_runtime):
    geocoder = CountingGeocoder(GeocodeResult(39.7392, -104.9903, "matched"))
    rt = make_runtime(
        make_config(location=Location(address=ADDRESS, timezone="America/Denver")),
        geocoder=geocoder,
    )
    rt.coordinates()

    geocoder.result = GeocodeResult(47.6062, -122.3321, "matched")
    rt.store.update(
        lambda cfg: setattr(cfg, "location", Location(address="400 Broad St, Seattle WA")),
        persist=False,
    )

    assert rt.coordinates() == (47.6062, -122.3321)
    assert geocoder.addresses == [ADDRESS, "400 Broad St, Seattle WA"]


def test_geocoding_does_not_disturb_the_rest_of_the_state(make_runtime, state_path):
    write_state(state_path, {"indoor_temp_f": 70.0, "last_action": "open"})
    rt = make_runtime(
        make_config(location=Location(address=ADDRESS, timezone="America/Denver")),
        geocoder=CountingGeocoder(GeocodeResult(39.7392, -104.9903, "matched")),
    )
    rt.coordinates()
    state = read_state(state_path)
    assert (state["indoor_temp_f"], state["last_action"]) == (70.0, "open")


def test_without_a_location_setup_is_required(make_runtime):
    rt = make_runtime(make_config(location=None))
    assert not rt.is_set_up
    with pytest.raises(SetupRequired, match="No location is set yet"):
        rt.coordinates()
    with pytest.raises(SetupRequired):
        rt.snapshot()
    assert rt.timezone_name() is None


def test_address_that_cannot_be_found_is_a_location_problem(state_path, clock):
    rt = Runtime(
        make_config(location=Location(address="nowhere in particular")),
        state_path,
        clock=clock,
        geocoder=CountingGeocoder(GeocodeError("No match for address: 'nowhere in particular'")),
    )

    snap = rt.snapshot()

    assert snap.problems == [Problem("location", "No match for address: 'nowhere in particular'")]
    assert (snap.decision.action, snap.decision.cause) == ("wait_until", "no_forecast")
    assert snap.timezone is None
    assert "location_cache" not in read_state(state_path)


# ---- what time it is there -----------------------------------------------------------------


def test_time_zone_in_the_config_wins(make_runtime, state_path):
    write_state(state_path, remembered_gridpoint("America/Chicago"))
    weather = ScriptedWeather(timezone="America/Los_Angeles")
    rt = make_runtime(somewhere(timezone="America/New_York"), weather=weather)

    assert rt.timezone_name() == "America/New_York"
    assert rt.tzinfo() == ZoneInfo("America/New_York")
    assert weather.timezone_calls == 0


def test_remembered_weather_service_zone_is_used_when_config_has_none(make_runtime, state_path):
    write_state(state_path, remembered_gridpoint("America/Chicago"))
    weather = ScriptedWeather(timezone="America/Los_Angeles")
    rt = make_runtime(somewhere(), weather=weather)

    assert rt.timezone_name() == "America/Chicago"
    assert rt.tzinfo() == ZoneInfo("America/Chicago")
    assert weather.timezone_calls == 0


def test_zone_remembered_for_a_different_place_is_not_used(make_runtime, state_path):
    write_state(state_path, remembered_gridpoint("America/Chicago", point="41.8800,-87.6300"))
    rt = make_runtime(somewhere(), weather=ScriptedWeather(timezone="America/Los_Angeles"))

    assert rt.timezone_name() == "America/Los_Angeles"


def test_remembered_gridpoint_without_a_zone_asks_the_weather_service(make_runtime, state_path):
    write_state(state_path, remembered_gridpoint(None))
    rt = make_runtime(somewhere(), weather=ScriptedWeather(timezone="America/Los_Angeles"))

    assert rt.timezone_name() == "America/Los_Angeles"


def test_weather_service_zone_is_used_when_nothing_is_remembered(make_runtime):
    rt = make_runtime(somewhere(), weather=ScriptedWeather(timezone="America/Phoenix"))
    assert rt.tzinfo() == ZoneInfo("America/Phoenix")


def test_unknown_zone_falls_back_to_this_machines_clock(make_runtime, honolulu_machine):
    rt = make_runtime(somewhere(), weather=ScriptedWeather(timezone=None))

    assert rt.timezone_name() is None
    assert rt.tzinfo().utcoffset(None) == timedelta(hours=-10)


def test_weather_down_and_no_zone_falls_back_to_this_machines_clock(make_runtime, honolulu_machine):
    rt = make_runtime(somewhere(), weather=weather_down())

    assert rt.timezone_name() is None
    assert rt.tzinfo().utcoffset(None) == timedelta(hours=-10)


def test_zone_the_system_does_not_know_falls_back_instead_of_crashing(
    make_runtime, honolulu_machine
):
    rt = make_runtime(somewhere(), weather=ScriptedWeather(timezone="Mars/Olympus_Mons"))

    assert rt.tzinfo().utcoffset(None) == timedelta(hours=-10)


def test_now_is_on_the_house_clock(state_path):
    rt = Runtime(somewhere(timezone="Asia/Tokyo"), state_path, provider=ScriptedWeather())
    assert rt.now().utcoffset() == timedelta(hours=9)


def test_forecast_times_are_put_on_the_house_clock(make_runtime):
    """The weather service answered in UTC; the user reads Denver time."""
    in_utc = steady_hours(SATURDAY_EVENING.astimezone(UTC), 62.0)
    rt = make_runtime(weather=ScriptedWeather(in_utc))

    snap = rt.snapshot()

    assert snap.forecast[0].timestamp == SATURDAY_EVENING
    assert {h.timestamp.utcoffset() for h in snap.forecast} == {timedelta(hours=-6)}
    assert snap.decision.action == "open"
    assert "at 20:00" in snap.decision.reason
    assert "02:00" not in snap.decision.reason


def test_forecast_times_follow_the_zone_learned_from_the_weather_service(make_runtime):
    in_utc = steady_hours(SATURDAY_EVENING.astimezone(UTC), 62.0)
    rt = make_runtime(somewhere(), weather=ScriptedWeather(in_utc, timezone="America/Chicago"))

    snap = rt.snapshot()

    assert snap.timezone == "America/Chicago"
    assert {h.timestamp.utcoffset() for h in snap.forecast} == {timedelta(hours=-5)}


# ---- one snapshot ------------------------------------------------------------------------------


def test_snapshot_of_a_cool_evening(make_runtime, state_path, clock):
    update_state(state_path, lambda st: st.update(indoor_temp_f=74.0, indoor_temp_time="2024-06-15T19:40:00-06:00"))
    rt = make_runtime()

    snap = rt.snapshot()

    assert snap.now == clock.now
    assert snap.timezone == "America/Denver"
    assert (snap.indoor_f, snap.indoor_source) == (74.0, "ManualSource")
    assert snap.indoor_updated_at == "2024-06-15T19:40:00-06:00"
    assert len(snap.forecast) == 24
    assert snap.aqi is None
    assert snap.problems == []
    assert snap.window_state == WindowState()
    assert (snap.decision.action, snap.decision.cause) == ("open", "cooling")
    assert snap.decision.eligible_windows == ["bedroom"]


def test_snapshot_asks_for_as_many_hours_as_requested(make_runtime):
    rt = make_runtime()
    assert len(rt.snapshot(hours=6).forecast) == 6


def test_indoor_temperature_defaults_until_the_user_enters_one(make_runtime):
    cfg = make_config(indoor_temp=IndoorTempConfig(manual_default_f=73.0))
    snap = make_runtime(cfg).snapshot()
    assert (snap.indoor_f, snap.indoor_source, snap.indoor_updated_at) == (73.0, "ManualSource", None)


def test_indoor_temperature_from_a_sensor_file(make_runtime, tmp_path):
    sensor = tmp_path / "bedroom.txt"
    sensor.write_text("69.4\n", encoding="utf-8")
    cfg = make_config(indoor_temp=IndoorTempConfig(source="sensor_file", sensor_file_path=sensor))

    snap = make_runtime(cfg).snapshot()

    assert (snap.indoor_f, snap.indoor_source) == (69.4, "SensorFileSource")


def test_missing_sensor_file_falls_back_to_the_default(make_runtime, tmp_path):
    cfg = make_config(
        indoor_temp=IndoorTempConfig(
            source="sensor_file", sensor_file_path=tmp_path / "missing.txt", manual_default_f=72.0
        )
    )
    snap = make_runtime(cfg).snapshot()
    assert (snap.indoor_f, snap.indoor_source) == (72.0, "fallback")


def test_weather_down_is_a_problem_and_a_wait_not_an_exception(make_runtime):
    aqi = StubAqi(40)
    rt = make_runtime(
        make_config(gating=GatingConfig(max_aqi=100)),
        weather=weather_down("Could not reach the National Weather Service: timed out"),
        aqi=aqi,
    )

    snap = rt.snapshot()

    assert (snap.decision.action, snap.decision.cause) == ("wait_until", "no_forecast")
    assert snap.decision.reason == "No forecast available."
    assert snap.problems == [
        Problem("weather", "Could not reach the National Weather Service: timed out")
    ]
    assert snap.forecast == []
    assert snap.aqi is None
    assert aqi.calls == []          # No point asking about air nobody can let in.
    assert snap.indoor_f == 71.0    # The rest of the picture is still there.
    assert snap.timezone == "America/Denver"


def test_air_quality_is_looked_up_for_the_house_and_stamped_on_the_forecast(make_runtime):
    aqi = StubAqi(42)
    rt = make_runtime(make_config(gating=GatingConfig(max_aqi=100)), aqi=aqi)

    snap = rt.snapshot()

    assert aqi.calls == [(39.74, -104.99)]
    assert snap.aqi is not None and snap.aqi.aqi == 42
    assert {h.aqi for h in snap.forecast} == {42}
    assert snap.decision.action == "open"


def test_air_quality_lookup_failing_is_a_problem_but_does_not_block_opening(make_runtime):
    rt = make_runtime(
        make_config(gating=GatingConfig(max_aqi=100)),
        aqi=StubAqi(error="AirNow did not respond"),
    )

    snap = rt.snapshot()

    assert snap.problems == [Problem("air_quality", "AirNow did not respond")]
    assert snap.aqi is None
    assert {h.aqi for h in snap.forecast} == {None}
    assert snap.decision.action == "open"


def test_no_air_quality_source_is_built_while_the_gate_is_off(state_path, clock, fake_http):
    rt = Runtime(make_config(), state_path, provider=ScriptedWeather(steady_hours(clock.now, 62.0)), clock=clock)

    assert rt.aqi_provider() is None
    assert rt.snapshot().aqi is None
    assert fake_http.requests == []     # Nobody was told where the house is.


def test_air_quality_source_follows_the_settings(state_path, clock):
    rt = Runtime(make_config(gating=GatingConfig(max_aqi=100)), state_path, clock=clock)

    first = rt.aqi_provider()
    assert first is not None
    assert rt.aqi_provider() is first

    rt.store.update(lambda cfg: setattr(cfg.gating, "airnow_api_key", "key-one"), persist=False)
    with_key = rt.aqi_provider()
    assert with_key is not first

    rt.store.update(lambda cfg: setattr(cfg.gating, "max_aqi", 150.0), persist=False)
    assert rt.aqi_provider() is with_key        # A different limit needs no new source.

    rt.store.update(lambda cfg: setattr(cfg.gating, "max_aqi", None), persist=False)
    assert rt.aqi_provider() is None


def test_built_air_quality_source_is_used_for_the_snapshot(state_path, clock, fake_http):
    def open_meteo(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "air-quality-api.open-meteo.com"
        return httpx.Response(200, json={"current": {"us_aqi": 155}})

    fake_http.handler = open_meteo
    rt = Runtime(
        make_config(gating=GatingConfig(max_aqi=100, aqi_provider="open_meteo")),
        state_path,
        provider=ScriptedWeather(steady_hours(clock.now, 62.0)),
        clock=clock,
    )

    first, second = rt.snapshot(), rt.snapshot()

    assert first.aqi is not None and first.aqi.aqi == 155
    assert (first.decision.action, first.decision.cause) == ("close", "air_quality")
    assert second.aqi == first.aqi
    assert len(fake_http.requests) == 1     # The second look came from the cache.


@pytest.mark.parametrize("status, body, aqi", [(200, {"current": {"us_aqi": 42}}, 42), (500, {}, None)])
def test_air_quality_is_not_asked_for_again_by_a_new_process(state_path, clock, fake_http, status, body, aqi):
    """`nightcool poll-once` under cron is a new process every time."""
    fake_http.handler = lambda request: httpx.Response(status, json=body)

    def poll_once(latitude: float = 39.74) -> float | None:
        rt = Runtime(
            make_config(
                gating=GatingConfig(max_aqi=100, aqi_provider="open_meteo"),
                location=Location(latitude=latitude, longitude=-104.99),
            ),
            state_path, provider=ScriptedWeather(steady_hours(clock.now, 62.0)), clock=clock,
        )
        reading = rt.snapshot().aqi
        return reading.aqi if reading else None

    assert [poll_once(), poll_once(), poll_once()] == [aqi] * 3
    assert len(fake_http.requests) == 1

    # Somewhere else is a different question, and only the latest place is kept.
    assert poll_once(47.61) == aqi
    assert len(fake_http.requests) == 2
    assert list(read_state(state_path)["aqi_cache"]) == ["47.61,-104.99"]


@pytest.mark.parametrize("junk", ["junk", {"39.74,-104.99": "junk"}, {"39.74,-104.99": {"fetched_at": "noon"}}])
def test_a_damaged_air_quality_cache_is_ignored(state_path, clock, fake_http, junk):
    write_state(state_path, {"aqi_cache": junk})
    fake_http.handler = lambda request: httpx.Response(200, json={"current": {"us_aqi": 42}})
    rt = Runtime(
        make_config(gating=GatingConfig(max_aqi=100, aqi_provider="open_meteo")),
        state_path, provider=ScriptedWeather(steady_hours(clock.now, 62.0)), clock=clock,
    )

    reading = rt.snapshot().aqi

    assert reading is not None and reading.aqi == 42


def test_broken_config_edit_is_reported_while_the_last_good_one_stays_in_use(
    make_runtime, config_path
):
    rt = make_runtime(on_disk=True)
    config_path.write_text("schedule: [this is not a schedule\n", encoding="utf-8")
    stamp = config_path.stat().st_mtime_ns + 5_000_000_000
    os.utime(config_path, ns=(stamp, stamp))

    snap = rt.snapshot()

    assert [p.source for p in snap.problems] == ["config"]
    assert str(config_path) in snap.problems[0].message
    assert snap.decision.action == "open"       # Still running on the last good config.


def test_data_log_sits_next_to_the_state_file(make_runtime, state_path, tmp_path):
    assert make_runtime().data_log_path == state_path.parent / "data_log.sqlite"

    elsewhere = tmp_path / "logs" / "breezebot.sqlite"
    rt = make_runtime(make_config(web=WebServerConfig(data_log_path=elsewhere)))
    assert rt.data_log_path == elsewhere


# ---- what the user was last told ------------------------------------------------------------------


TWO_WINDOWS = [Window(id="bedroom", name="Bedroom"), Window(id="office", name="Office")]


def test_state_from_before_per_window_tracking_means_every_window_is_open(make_runtime, state_path):
    write_state(state_path, {"last_action": "open", "last_action_time": "2024-06-15T19:00:00-06:00"})
    rt = make_runtime(make_config(windows=TWO_WINDOWS))

    assert rt.window_state() == WindowState(
        last_action="open",
        last_action_at=datetime(2024, 6, 15, 19, 0, tzinfo=DENVER),
        open_windows=("bedroom", "office"),
    )
    assert rt.snapshot().window_state.open_windows == ("bedroom", "office")


def test_old_state_that_said_close_means_no_window_is_open(make_runtime, state_path):
    write_state(state_path, {"last_action": "close", "last_action_time": "2024-06-15T07:00:00-06:00"})
    rt = make_runtime(make_config(windows=TWO_WINDOWS))

    assert rt.window_state().open_windows == ()
    assert rt.window_state().last_action == "close"


def test_recorded_open_windows_are_believed_over_the_window_list(make_runtime, state_path):
    write_state(state_path, {"last_action": "open", "open_windows": ["office"]})
    rt = make_runtime(make_config(windows=TWO_WINDOWS))
    assert rt.window_state().open_windows == ("office",)


@pytest.mark.parametrize("stale", ["no_change", "wait_until", "", 3])
def test_last_action_values_the_engine_no_longer_uses_are_forgotten(stale):
    ws = window_state_from({"last_action": stale}, make_config())
    assert ws == WindowState()


@pytest.mark.parametrize("garbled", ["yesterday", "", 12345])
def test_unreadable_timestamps_in_state_are_ignored(garbled):
    ws = window_state_from(
        {"last_action": "open", "last_action_time": garbled, "away_since": garbled, "open_windows": []},
        make_config(),
    )
    assert (ws.last_action, ws.last_action_at, ws.away_since) == ("open", None, None)


@pytest.mark.parametrize(
    "ws",
    [
        WindowState(),
        WindowState("open", SATURDAY_EVENING, ("bedroom", "office"), None),
        WindowState("close", SATURDAY_EVENING + timedelta(hours=11), (), SATURDAY_EVENING + timedelta(hours=11)),
    ],
    ids=["nothing yet", "open", "left for the day"],
)
def test_window_state_survives_a_restart(make_runtime, ws):
    make_runtime(make_config(windows=TWO_WINDOWS)).save_window_state(ws)
    assert make_runtime(make_config(windows=TWO_WINDOWS)).window_state() == ws


def test_saving_window_state_keeps_everything_else_in_the_file(make_runtime, state_path):
    write_state(state_path, {"indoor_temp_f": 70.0, "push_subscriptions": [{"endpoint": "https://push.example.com/a"}]})
    make_runtime().save_window_state(WindowState("open", SATURDAY_EVENING, ("bedroom",), None))

    state = read_state(state_path)
    assert state["indoor_temp_f"] == 70.0
    assert state["push_subscriptions"] == [{"endpoint": "https://push.example.com/a"}]
    assert state["open_windows"] == ["bedroom"]


def test_window_state_into_writes_plain_json_values():
    state: dict[str, Any] = {}
    window_state_into(state, WindowState("open", SATURDAY_EVENING, ("bedroom",), None))
    assert state == {
        "last_action": "open",
        "last_action_time": "2024-06-15T20:00:00-06:00",
        "open_windows": ["bedroom"],
        "away_since": None,
        "opens_at": None,
        "last_close_cause": None,
        "last_close_time": None,
    }


# ---- notifications ----------------------------------------------------------------------------------


def test_default_notifier_is_the_console(make_runtime):
    assert isinstance(make_runtime().notifier(), ConsoleNotifier)


def test_web_push_notifier_reads_and_prunes_subscriptions_in_this_state_file(
    make_runtime, state_path, monkeypatch
):
    import requests

    service = PushService()
    monkeypatch.setattr(requests, "post", service.post)
    public, private = generate_vapid_keys()
    cfg = make_config(
        notifications=NotificationConfig(
            services=["web_push"],
            web_push=WebPushConfig(vapid_public_key=public, vapid_private_key=private),
        )
    )
    rt = make_runtime(cfg)
    notifier = rt.notifier()
    assert isinstance(notifier, WebPushNotifier)

    # Subscribed after the notifier was built: it must still be found.
    phone, old_laptop = Browser("phone"), Browser("old-laptop")
    update_state(state_path, lambda st: add_subscription(st, phone.subscription))
    update_state(state_path, lambda st: add_subscription(st, old_laptop.subscription))
    service.status_for[old_laptop.endpoint] = 410

    notifier.send("Open the windows", "Cool air.")

    assert sorted(service.endpoints) == sorted([phone.endpoint, old_laptop.endpoint])
    assert list_subscriptions(read_state(state_path)) == [phone.subscription]


# ---- the real weather client, with only the wire faked ------------------------------------------------

# The runtime's own NWS client drops forecast periods that have already ended
# by the real clock, so these tests live safely in the future.
FAR_EVENING = datetime(2099, 6, 13, 20, 0, tzinfo=DENVER)


def night_from(first: datetime, temp: float = 62, count: int = 24) -> list[dict[str, Any]]:
    return [period(first + timedelta(hours=i), temp=temp) for i in range(count)]


@pytest.fixture
def nws(fake_http) -> FakeNws:
    service = FakeNws(night_from(FAR_EVENING))
    fake_http.handler = service
    return service


@pytest.fixture
def far_clock() -> Clock:
    return Clock(FAR_EVENING)


def live_runtime(cfg: AppConfig, state_path: Path, clock: Clock, **kwargs: Any) -> Runtime:
    """A runtime that builds its own weather client, as it does in production."""
    return Runtime(ConfigStore(cfg), state_path, clock=clock, **kwargs)


def test_first_snapshot_resolves_the_gridpoint_and_remembers_it(nws, state_path, far_clock):
    rt = live_runtime(make_config(), state_path, far_clock)

    snap = rt.snapshot()

    assert nws.kinds() == ["points", "hourly"]
    assert nws.requests[0].url.path == "/points/39.74,-104.99"
    assert (snap.decision.action, snap.problems) == ("open", [])
    assert snap.forecast[0].timestamp == FAR_EVENING
    assert read_state(state_path)["nws_cache"] == {
        "point": POINT,
        "metadata": {
            "forecast_hourly": HOURLY_URL,
            "grid_data": GRID_URL,
            "timezone": "America/Denver",
            "resolved_at": ANY,
        },
    }


def test_a_restart_goes_straight_to_the_forecast(nws, state_path, far_clock):
    live_runtime(make_config(), state_path, far_clock).snapshot()
    nws.requests.clear()

    live_runtime(make_config(), state_path, far_clock).snapshot()

    assert nws.kinds() == ["hourly"]


def test_forecast_is_not_refetched_for_every_snapshot(nws, state_path, far_clock):
    rt = live_runtime(make_config(), state_path, far_clock)
    for _ in range(3):
        rt.snapshot()
    assert nws.kinds() == ["points", "hourly"]


def test_time_zone_is_learned_from_the_weather_service(fake_http, state_path, far_clock):
    chicago = ZoneInfo("America/Chicago")
    service = FakeNws(night_from(FAR_EVENING.astimezone(chicago)), time_zone="America/Chicago")
    fake_http.handler = service
    rt = live_runtime(somewhere(), state_path, far_clock)

    snap = rt.snapshot()

    assert snap.timezone == "America/Chicago"
    assert {h.timestamp.utcoffset() for h in snap.forecast} == {timedelta(hours=-5)}
    assert service.kinds() == ["points", "hourly"]      # The zone cost no extra request.
    # A later process knows the zone before it has fetched anything.
    service.requests.clear()
    assert live_runtime(somewhere(), state_path, far_clock).timezone_name() == "America/Chicago"
    assert service.requests == []


def test_time_zone_can_be_looked_up_before_any_forecast(nws, state_path, far_clock):
    rt = live_runtime(somewhere(), state_path, far_clock)

    assert rt.timezone_name() == "America/Denver"
    assert nws.kinds() == ["points"]
    assert read_state(state_path)["nws_cache"]["metadata"]["timezone"] == "America/Denver"


def test_turning_on_the_gust_warning_starts_reading_gusts(nws, state_path, far_clock):
    nws.grid = gust_grid(("2099-06-14T02:00:00+00:00/PT6H", 40.0))     # km/h, from 20:00 MDT.
    rt = live_runtime(make_config(), state_path, far_clock)
    assert rt.snapshot().forecast[0].wind_gust_mph == 8.0       # Sustained wind as a stand-in.
    nws.requests.clear()

    rt.store.update(lambda cfg: setattr(cfg, "warnings", WarningPrefs(warn_on_gusts=True)), persist=False)
    snap = rt.snapshot()

    assert nws.kinds() == ["hourly", "grid"]        # No second gridpoint lookup.
    assert snap.forecast[0].wind_gust_mph == pytest.approx(24.85, abs=0.01)
    assert snap.forecast[7].wind_gust_mph == 8.0    # Past the end of the gust span.


def test_moving_house_looks_up_the_new_gridpoint(nws, state_path, far_clock):
    rt = live_runtime(make_config(), state_path, far_clock)
    rt.snapshot()
    nws.requests.clear()

    rt.store.update(
        lambda cfg: setattr(cfg, "location", Location(latitude=47.61, longitude=-122.33)),
        persist=False,
    )
    rt.snapshot()

    assert nws.kinds() == ["points", "hourly"]
    assert nws.requests[0].url.path == "/points/47.61,-122.33"
    assert read_state(state_path)["nws_cache"]["point"] == "47.6100,-122.3300"


def test_address_only_setup_geocodes_then_fetches_the_forecast(fake_http, state_path, far_clock):
    service = FakeNws(night_from(FAR_EVENING))

    def internet(request: httpx.Request) -> httpx.Response:
        if request.url.host == "geocoding.geo.census.gov":
            assert request.url.params["address"] == ADDRESS
            return httpx.Response(200, json={"result": {"addressMatches": [{
                "matchedAddress": "1 MAIN ST, DENVER, CO, 80202",
                "coordinates": {"x": -104.99, "y": 39.74},
            }]}})
        return service(request)

    fake_http.handler = internet
    rt = live_runtime(make_config(location=Location(address=ADDRESS)), state_path, far_clock)

    first, second = rt.snapshot(), rt.snapshot()

    hosts = [r.url.host for r in fake_http.requests]
    assert hosts == ["geocoding.geo.census.gov", "api.weather.gov", "api.weather.gov"]
    assert service.requests[0].url.path == "/points/39.74,-104.99"
    assert (first.decision.action, first.timezone) == ("open", "America/Denver")
    assert second.problems == []


def test_weather_service_outage_is_a_problem_not_a_crash(nws, state_path, far_clock):
    nws.script("points", httpx.Response(503))
    rt = live_runtime(make_config(), state_path, far_clock)

    snap = rt.snapshot()

    assert (snap.decision.action, snap.decision.cause) == ("wait_until", "no_forecast")
    assert [p.source for p in snap.problems] == ["weather"]
    assert "503" in snap.problems[0].message
    assert "nws_cache" not in read_state(state_path)


def test_outage_with_no_known_time_zone_still_gives_a_snapshot(nws, state_path, far_clock):
    nws.script("points", httpx.ConnectError("network is unreachable"))
    rt = live_runtime(somewhere(), state_path, far_clock)

    snap = rt.snapshot()

    assert snap.timezone is None
    assert [p.source for p in snap.problems] == ["weather"]
    assert "Could not reach the National Weather Service" in snap.problems[0].message


def test_house_outside_the_united_states_gets_a_readable_problem(nws, state_path, far_clock):
    nws.script("points", httpx.Response(404, json={"detail": "Unable to provide data for requested point"}))
    rt = live_runtime(make_config(location=Location(latitude=51.5, longitude=-0.12, timezone="Europe/London")), state_path, far_clock)

    snap = rt.snapshot()

    assert [p.source for p in snap.problems] == ["weather"]
    assert "only covers the United States" in snap.problems[0].message


def test_forecast_recovers_once_the_weather_service_is_back(nws, state_path, far_clock):
    nws.script("hourly", httpx.Response(502))
    rt = live_runtime(make_config(), state_path, far_clock)
    assert rt.snapshot().decision.cause == "no_forecast"

    nws.script("hourly")        # Back to normal answers.
    snap = rt.snapshot()

    assert (snap.decision.action, snap.problems) == ("open", [])


def test_serving_an_older_forecast_is_reported(make_runtime, clock):
    inner = ScriptedWeather(steady_hours(clock.now, 62.0, 24))
    ticker = Ticker()
    rt = make_runtime(weather=CachedWeatherProvider(inner, monotonic=ticker, clock=clock))
    assert rt.snapshot().problems == []
    inner.error = WeatherError("The weather service is down.")
    ticker.advance(3600)
    snap = rt.snapshot()
    assert snap.forecast and snap.decision.action == "open"
    assert [p.source for p in snap.problems] == ["weather"]
    assert "Using the last forecast" in snap.problems[0].message


# ---- a sensor that stops working ------------------------------------------------------------


@pytest.fixture
def sensor(tmp_path, make_runtime, clock):
    path = tmp_path / "indoor.txt"
    rt = make_runtime(make_config(indoor_temp=IndoorTempConfig(
        source="sensor_file", sensor_file_path=path, manual_default_f=68.0
    )))
    return rt, path


def test_a_sensor_reading_comes_with_its_own_time(sensor, state_path):
    rt, path = sensor
    write_state(state_path, {"indoor_temp_f": 77.0, "indoor_temp_time": "2024-06-01T08:00:00-06:00"})
    path.write_text("78", encoding="utf-8")
    snap = rt.snapshot()
    assert (snap.indoor_f, snap.indoor_source, snap.problems) == (78.0, "SensorFileSource", [])
    assert datetime.fromisoformat(snap.indoor_updated_at).timestamp() == pytest.approx(
        path.stat().st_mtime, abs=0.001
    )


def test_one_missed_reading_does_not_look_like_a_change_of_temperature(sensor, clock):
    rt, path = sensor
    path.write_text("78", encoding="utf-8")
    rt.snapshot()
    path.unlink()

    clock.advance(minutes=15)
    snap = rt.snapshot()
    assert (snap.indoor_f, snap.indoor_source) == (78.0, "SensorFileSource")
    assert [p.source for p in snap.problems] == ["indoor"]
    assert "Using the last reading, 78.0°F" in snap.problems[0].message

    clock.advance(hours=1)      # Now it's more than a hiccup.
    assert rt.snapshot().indoor_f == 68.0


def test_without_its_sensor_the_house_goes_by_the_last_reading_typed_in(sensor, state_path):
    rt, _ = sensor
    snap = rt.snapshot()
    assert (snap.indoor_f, snap.indoor_source, snap.indoor_updated_at) == (68.0, "fallback", None)
    assert "Using the default, 68.0°F" in snap.problems[0].message

    typed_at = "2024-06-15T18:00:00-06:00"
    write_state(state_path, {"indoor_temp_f": 77.0, "indoor_temp_time": typed_at})
    snap = rt.snapshot()
    assert (snap.indoor_f, snap.indoor_source, snap.indoor_updated_at) == (77.0, "fallback", typed_at)
    assert "entered by hand, 77.0°F" in snap.problems[0].message


def test_a_sensor_with_a_setting_missing_is_a_problem_and_not_a_crash(make_runtime):
    rt = make_runtime(make_config(indoor_temp=IndoorTempConfig(source="nest")))
    snap = rt.snapshot()
    assert snap.indoor_source == "fallback"
    assert "nest section required" in snap.problems[0].message


def test_an_old_reading_is_still_used_but_mentioned(sensor):
    rt, path = sensor
    path.write_text("78", encoding="utf-8")
    three_hours_ago = time.time() - 3 * 3600
    os.utime(path, (three_hours_ago, three_hours_ago))
    snap = rt.snapshot()
    assert snap.indoor_f == 78.0
    assert "last written 3 hours ago" in snap.problems[0].message


# ---- a disk that is full or read-only ----------------------------------------------------------


@pytest.fixture
def disk(monkeypatch):
    """`disk.full = True` makes every write to state.json fail."""
    import nightcool.state as state_module

    real = state_module.write_atomically

    class Disk:
        full = False

    def write(path, text):
        if Disk.full:
            raise OSError(28, "No space left on device")
        real(path, text)

    monkeypatch.setattr(state_module, "write_atomically", write)
    return Disk


def test_what_cannot_be_written_is_remembered_until_it_can(make_runtime, state_path, clock, disk):
    rt = make_runtime()
    write_state(state_path, {"indoor_temp_f": 76.0})
    told = WindowState("open", clock.now, ("bedroom",))
    disk.full = True
    rt.save_window_state(told)

    assert rt.window_state() == told
    problems = rt.snapshot().problems
    assert [p.source for p in problems] == ["storage"]
    assert "No space left on device" in problems[0].message
    assert read_state(state_path) == {"indoor_temp_f": 76.0}

    disk.full = False
    update_state(state_path, lambda st: st.__setitem__("indoor_temp_f", 74.0))
    rt.save_unsaved()
    assert rt.snapshot().problems == []
    assert window_state_from(read_state(state_path), rt.cfg) == told
    assert read_state(state_path)["indoor_temp_f"] == 74.0       # Nobody else's change is lost.


def test_lookups_work_without_a_disk_to_remember_them_on(nws, state_path, far_clock, disk):
    disk.full = True
    geocoder = CountingGeocoder(GeocodeResult(39.74, -104.99, "1 MAIN ST"))
    rt = live_runtime(
        make_config(location=Location(address=ADDRESS)), state_path, far_clock, geocoder=geocoder
    )
    assert rt.snapshot().decision.action == "open"
    assert rt.snapshot().timezone == "America/Denver"
    assert geocoder.addresses == [ADDRESS]       # Not once per use.


def test_one_unfinished_channel_does_not_silence_the_others(make_runtime, fake_http):
    fake_http.handler = lambda request: httpx.Response(200)
    rt = make_runtime(make_config(
        notifications=NotificationConfig(services=["email", "ntfy"], ntfy_topic="t")
    ))
    rt.notifier().send("Open the windows", "Cool air.")
    assert [r.url.path for r in fake_http.requests] == ["/t"]


def test_the_address_stays_out_of_the_log(make_runtime):
    rt = make_runtime(make_config(location=Location(address=ADDRESS)))
    assert rt.for_log(f"No match for address: {ADDRESS!r}") == "No match for address: '(your address)'"
