"""The polling loop: what the user is told, when, and what gets written down."""
from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from nightcool import daemon, history
from nightcool.config import (
    AppConfig,
    Exposure,
    GatingConfig,
    IndoorTempConfig,
    NotificationConfig,
    Prefs,
    WarningPrefs,
    WebServerConfig,
    Window,
    save_config,
)
from nightcool.daemon import POLL_MINUTES, as_runtime, run_daemon, run_once, start_background_daemon
from nightcool.engine import Decision
from nightcool.history import DecisionEvent
from nightcool.providers.weather import WeatherError
from nightcool.runtime import Runtime
from nightcool.state import read_state, set_indoor_temp, update_state, write_state
from nightcool.thermal import Observation, connect, load_observations

from .conftest import (
    DENVER,
    SATURDAY_EVENING,
    Clock,
    RecordingNotifier,
    ScriptedWeather,
    StubAqi,
    commuter_week,
    make_config,
    steady_hours,
)


SUNDAY_MORNING = datetime(2024, 6, 16, 9, 0, tzinfo=DENVER)
MONDAY_EVENING = datetime(2024, 6, 17, 20, 0, tzinfo=DENVER)


def tuesday(hour: int, minute: int = 0) -> datetime:
    return datetime(2024, 6, 18, hour, minute, tzinfo=DENVER)


class House:
    """One install being polled: move the clock, change the weather, poll."""

    def __init__(
        self,
        rt: Runtime,
        weather: ScriptedWeather,
        clock: Clock,
        notifier: RecordingNotifier,
        aqi: StubAqi | None,
    ) -> None:
        self.rt = rt
        self.weather = weather
        self.clock = clock
        self.notifier = notifier
        self.aqi = aqi
        self.outdoor_f = 62.0
        self.conditions: dict[str, Any] = {}

    def poll(
        self,
        *,
        at: datetime | None = None,
        after: float | None = None,
        outdoor_f: float | None = None,
        **conditions: Any,
    ) -> Decision:
        """Poll once. `after` is minutes since the previous poll; the weather
        stays as it was unless `outdoor_f` (and any other forecast fields)
        are given."""
        if at is not None:
            self.clock.set(at)
        if after is not None:
            self.clock.advance(minutes=after)
        if outdoor_f is not None:
            self.outdoor_f, self.conditions = outdoor_f, conditions
        self.weather.hours = steady_hours(self.clock.now, self.outdoor_f, **self.conditions)
        return run_once(self.rt, notifier=self.notifier)

    def indoor_is(self, temp_f: float) -> None:
        update_state(self.rt.state_path, lambda st: set_indoor_temp(st, temp_f, self.clock.now))

    @property
    def state(self) -> dict[str, Any]:
        return read_state(self.rt.state_path)

    @property
    def titles(self) -> list[str]:
        return self.notifier.titles

    def observations(self) -> list[Observation]:
        conn = connect(self.rt.data_log_path)
        try:
            return load_observations(conn)
        finally:
            conn.close()

    def events(self) -> list[DecisionEvent]:
        """Recorded decisions, oldest first."""
        conn = history.connect(self.rt.data_log_path)
        try:
            return list(reversed(history.load_events(conn)))
        finally:
            conn.close()


@pytest.fixture
def make_house(make_runtime, clock) -> Callable[..., House]:
    def build(
        cfg: AppConfig | None = None,
        *,
        start: datetime = SATURDAY_EVENING,
        notifier: RecordingNotifier | None = None,
        aqi: StubAqi | None = None,
        on_disk: bool = False,
    ) -> House:
        clock.set(start)
        weather = ScriptedWeather()
        rt = make_runtime(cfg, weather=weather, aqi=aqi, on_disk=on_disk)
        return House(rt, weather, clock, notifier or RecordingNotifier(), aqi)

    return build


# ---- OPEN ------------------------------------------------------------------------------------


def test_cool_evening_sends_one_open_however_many_polls_follow(make_house):
    house = make_house()

    decisions = [house.poll(), house.poll(after=15), house.poll(after=15)]

    assert [d.action for d in decisions] == ["open", "open", "open"]
    assert house.titles == ["Open the windows"]
    assert "62.0°F" in house.notifier.sent[0][1]
    assert house.notifier.attempts == 1
    state = house.state
    assert state["last_action"] == "open"
    assert state["last_action_time"] == "2024-06-15T20:00:00-06:00"    # When they were told.
    assert state["open_windows"] == ["bedroom"]


def test_warm_evening_sends_nothing(make_house, state_path):
    house = make_house()

    decision = house.poll(outdoor_f=80.0)

    assert decision.action == "close"       # Nothing to close: nobody was told to open.
    assert house.notifier.attempts == 0
    assert not state_path.exists()


def test_open_during_quiet_hours_waits_until_morning(make_house):
    house = make_house(start=SATURDAY_EVENING.replace(hour=23))

    assert house.poll().action == "open"
    assert house.poll(after=15).action == "open"
    assert house.titles == []
    assert "last_action" not in house.state     # Not told, so not "open".

    house.poll(at=SUNDAY_MORNING.replace(hour=6, minute=15))

    assert house.titles == ["Open the windows"]
    assert house.state["last_action_time"] == "2024-06-16T06:15:00-06:00"


def test_quiet_hours_follow_the_users_settings(make_house):
    late_riser = Prefs.model_validate({"quiet_hours_start": "21:00", "quiet_hours_end": "09:30"})
    house = make_house(make_config(prefs=late_riser), start=SATURDAY_EVENING.replace(hour=21, minute=15))

    house.poll()
    house.poll(at=SUNDAY_MORNING)       # 09:00: still quiet for this household.
    assert house.titles == []

    house.poll(at=SUNDAY_MORNING.replace(minute=30))
    assert house.titles == ["Open the windows"]


# ---- CLOSE -----------------------------------------------------------------------------------


def test_close_is_sent_once_when_it_warms_up_on_a_day_at_home(make_house):
    house = make_house()
    house.poll()

    decision = house.poll(at=SUNDAY_MORNING, outdoor_f=80.0)
    house.poll(after=15)
    house.poll(after=15)

    assert (decision.action, decision.cause) == ("close", "warmup")
    assert house.titles == ["Open the windows", "Close the windows"]
    assert "80.0°F" in house.notifier.sent[1][1]
    state = house.state
    assert (state["last_action"], state["open_windows"]) == ("close", [])
    assert state["last_action_time"] == "2024-06-16T09:00:00-06:00"


def test_close_is_sent_even_in_the_middle_of_the_night(make_house):
    house = make_house()
    house.poll()

    house.indoor_is(70.0)
    decision = house.poll(at=SUNDAY_MORNING.replace(hour=2), outdoor_f=45.0)

    assert (decision.action, decision.cause) == ("close", "too_cold")
    assert house.titles == ["Open the windows", "Close the windows"]


def test_only_the_window_that_is_in_trouble_is_asked_closed(make_house):
    cfg = make_config(
        windows=[
            Window(id="bedroom", name="Bedroom"),
            Window(id="bath", name="Bathroom", exposure=Exposure.TILED),
        ],
        warnings=WarningPrefs(warn_on_rain=True),
    )
    house = make_house(cfg)

    house.poll()
    assert house.state["open_windows"] == ["bedroom", "bath"]

    rain = house.poll(after=15, outdoor_f=62.0, rain_chance_pct=80.0)
    assert rain.eligible_windows == ["bedroom"]
    assert house.notifier.sent[-1] == ("Close: Bedroom", "Close Bedroom: rain chance 80%.")
    state = house.state
    assert (state["last_action"], state["open_windows"]) == ("open", ["bath"])
    assert state["last_action_time"] == "2024-06-15T20:00:00-06:00"

    house.poll(after=15)        # Still raining: they've already been told.
    assert house.notifier.attempts == 2

    house.poll(at=SUNDAY_MORNING, outdoor_f=80.0)
    assert house.titles == ["Open the windows", "Close: Bedroom", "Close the windows"]
    assert house.state["open_windows"] == []


def test_state_written_by_the_previous_version_still_gets_its_close(make_house, state_path):
    write_state(state_path, {"last_action": "open", "last_action_time": "2024-06-15T19:00:00-06:00"})
    house = make_house()

    house.poll(outdoor_f=80.0)

    assert house.titles == ["Close the windows"]


# ---- a channel that is down ----------------------------------------------------------------------


def test_open_that_could_not_be_sent_is_retried_on_the_next_poll(make_house, caplog):
    house = make_house(notifier=RecordingNotifier(failures=1))

    house.poll()
    assert house.titles == []
    assert "last_action" not in house.state
    assert "Could not send notification (Open the windows): push service is down" in caplog.text

    house.poll(after=15)
    assert house.titles == ["Open the windows"]
    assert house.state["last_action_time"] == "2024-06-15T20:15:00-06:00"

    house.poll(after=15)
    assert house.notifier.attempts == 2     # Delivered: no third try.


def test_close_that_could_not_be_sent_is_retried_on_the_next_poll(make_house):
    house = make_house()
    house.poll()
    house.notifier.failures = 2

    house.poll(at=SUNDAY_MORNING, outdoor_f=80.0)
    house.poll(after=15)
    assert house.titles == ["Open the windows"]
    assert house.state["last_action"] == "open"

    house.poll(after=15)
    assert house.titles == ["Open the windows", "Close the windows"]
    assert house.state["last_action"] == "close"


def test_without_an_explicit_notifier_the_configured_channel_is_used(make_runtime, fake_http):
    fake_http.handler = lambda request: httpx.Response(200, json={"id": "abc"})
    cfg = make_config(notifications=NotificationConfig(services=["ntfy"], ntfy_topic="my-windows"))
    rt = make_runtime(cfg)

    run_once(rt)

    (request,) = fake_http.requests
    assert str(request.url) == "https://ntfy.sh/my-windows"
    assert request.headers["Title"] == "Open the windows"
    assert "62.0°F" in request.content.decode()
    assert rt.state()["last_action"] == "open"


def test_configured_channel_failing_leaves_the_state_alone(make_runtime, fake_http):
    fake_http.handler = lambda request: httpx.Response(503)
    cfg = make_config(notifications=NotificationConfig(services=["ntfy"], ntfy_topic="my-windows"))
    rt = make_runtime(cfg)

    assert run_once(rt).action == "open"

    assert "last_action" not in rt.state()


# ---- leaving for work ------------------------------------------------------------------------------


def test_routine_close_just_before_leaving_for_work_is_not_sent(make_house):
    house = make_house(make_config(schedule=commuter_week()), start=MONDAY_EVENING)
    house.poll()

    decision = house.poll(at=tuesday(6, 30), outdoor_f=80.0)

    assert (decision.action, decision.cause) == ("close", "warmup")
    assert house.titles == ["Open the windows"]
    assert house.state["last_action"] == "open"     # They close up on the way out.


def test_the_same_close_is_sent_on_a_day_at_home(make_house):
    house = make_house(make_config(schedule=commuter_week()), start=SATURDAY_EVENING)
    house.poll()

    house.poll(at=SUNDAY_MORNING.replace(hour=6, minute=30), outdoor_f=80.0)

    assert house.titles == ["Open the windows", "Close the windows"]


def test_smoke_before_leaving_for_work_is_still_worth_a_close(make_house):
    cfg = make_config(schedule=commuter_week(), gating=GatingConfig(max_aqi=100))
    house = make_house(cfg, start=MONDAY_EVENING, aqi=StubAqi(40))
    house.poll()

    house.aqi.aqi = 180
    decision = house.poll(at=tuesday(6, 30))

    assert (decision.action, decision.cause) == ("close", "air_quality")
    assert house.titles == ["Open the windows", "Close the windows"]
    assert "180" in house.notifier.sent[-1][1]


def test_house_at_its_comfort_floor_before_leaving_is_still_worth_a_close(make_house):
    house = make_house(make_config(schedule=commuter_week()), start=MONDAY_EVENING)
    house.poll()

    house.indoor_is(60.0)
    decision = house.poll(at=tuesday(5, 0), outdoor_f=52.0)

    assert (decision.action, decision.cause) == ("close", "comfort_floor")
    assert house.titles == ["Open the windows", "Close the windows"]


def test_leaving_with_the_windows_open_gets_no_close_and_no_fresh_open(make_house):
    """It's still cool when they leave at 07:30. They shut the windows on the
    way out; telling an empty house to open them again helps nobody."""
    house = make_house(make_config(schedule=commuter_week()), start=MONDAY_EVENING)
    house.poll()

    for at in (tuesday(7, 15), tuesday(7, 45), tuesday(8, 0), tuesday(12, 0), tuesday(15, 15)):
        house.indoor_is(74.0)
        assert house.poll(at=at).action == "open"

    assert house.titles == ["Open the windows"]
    state = house.state
    assert (state["last_action"], state["open_windows"]) == ("close", [])
    assert state["last_action_time"] == "2024-06-18T07:30:00-06:00"
    assert state["away_since"] == "2024-06-18T07:30:00-06:00"


def test_leaving_after_it_has_warmed_up_gets_no_close_either(make_house):
    house = make_house(make_config(schedule=commuter_week()), start=MONDAY_EVENING)
    house.poll()

    house.poll(at=tuesday(7, 15), outdoor_f=80.0)
    house.poll(at=tuesday(7, 45))
    house.poll(at=tuesday(12, 0))

    assert house.titles == ["Open the windows"]
    assert house.state["last_action"] == "close"


def test_open_is_offered_again_that_evening(make_house):
    house = make_house(make_config(schedule=commuter_week()), start=MONDAY_EVENING)
    house.poll()
    house.poll(at=tuesday(7, 45), outdoor_f=75.0)
    house.poll(at=tuesday(14, 0), outdoor_f=90.0)

    house.poll(at=tuesday(20, 30), outdoor_f=62.0)

    assert house.titles == ["Open the windows", "Open the windows"]
    assert house.state["last_action_time"] == "2024-06-18T20:30:00-06:00"
    assert house.state["away_since"] is None


def test_a_cool_day_is_offered_again_once_they_are_likely_home(make_house):
    house = make_house(make_config(schedule=commuter_week()), start=MONDAY_EVENING)
    house.poll()
    house.poll(at=tuesday(7, 45))
    house.indoor_is(74.0)
    house.poll(at=tuesday(15, 15))
    assert house.titles == ["Open the windows"]

    house.poll(at=tuesday(15, 45))      # Eight hours after they left.

    assert house.titles == ["Open the windows", "Open the windows"]


def test_a_working_week_night_by_night(make_house):
    house = make_house(make_config(schedule=commuter_week()), start=MONDAY_EVENING.replace(hour=18))

    house.poll(outdoor_f=84.0)                                  # Still hot out.
    house.poll(at=MONDAY_EVENING.replace(hour=21), outdoor_f=62.0)      # -> OPEN
    house.poll(at=MONDAY_EVENING.replace(hour=23), outdoor_f=58.0)      # Asleep; already open.
    house.indoor_is(64.0)
    house.poll(at=tuesday(6, 30), outdoor_f=70.0)               # Warming, but they leave at 07:30.
    house.poll(at=tuesday(7, 45), outdoor_f=74.0)               # Gone.
    house.indoor_is(73.0)
    house.poll(at=tuesday(13, 0), outdoor_f=88.0)
    house.poll(at=tuesday(21, 0), outdoor_f=63.0)               # -> OPEN
    house.poll(at=tuesday(21, 15), outdoor_f=63.0)

    assert house.titles == ["Open the windows", "Open the windows"]
    assert [(e.action, e.notified) for e in house.events() if e.notified] == [
        ("open", True), ("open", True),
    ]


# ---- when things go wrong ---------------------------------------------------------------------------


def test_weather_outage_sends_nothing_and_forgets_nothing(make_house, caplog):
    house = make_house()
    house.poll()

    house.weather.error = WeatherError("Could not reach the National Weather Service: timed out")
    decision = house.poll(after=15)

    assert (decision.action, decision.cause) == ("wait_until", "no_forecast")
    assert house.titles == ["Open the windows"]
    assert house.state["last_action"] == "open"
    assert "weather: Could not reach the National Weather Service: timed out" in caplog.text

    house.weather.error = None
    house.poll(at=SUNDAY_MORNING, outdoor_f=80.0)
    assert house.titles == ["Open the windows", "Close the windows"]


def test_air_quality_lookup_failing_does_not_hold_back_the_open(make_house, caplog):
    cfg = make_config(gating=GatingConfig(max_aqi=100))
    house = make_house(cfg, aqi=StubAqi(error="AirNow did not respond"))

    house.poll()

    assert house.titles == ["Open the windows"]
    assert "air_quality: AirNow did not respond" in caplog.text


def test_install_that_has_not_been_set_up_polls_quietly(make_house, state_path):
    house = make_house(make_config(location=None))

    decision = house.poll()

    assert (decision.action, decision.cause) == ("wait_until", "setup_required")
    assert house.notifier.attempts == 0
    assert house.weather.forecast_calls == 0
    assert not state_path.exists()
    assert not house.rt.data_log_path.exists()


def test_unwritable_data_log_does_not_stop_the_notification(make_house, tmp_path, caplog):
    in_the_way = tmp_path / "data_log.sqlite"
    in_the_way.mkdir()      # A directory where the database file should be.
    house = make_house(make_config(web=WebServerConfig(data_log_path=in_the_way)))

    house.poll()

    assert house.titles == ["Open the windows"]
    assert house.state["last_action"] == "open"
    assert "data log write failed" in caplog.text


def test_settings_edited_while_running_apply_to_the_next_poll(make_house, config_path):
    strict = make_config(prefs=Prefs(min_tolerable_outdoor_f=64.0))
    house = make_house(strict, on_disk=True)
    assert house.poll().cause == "too_cold"
    assert house.titles == []

    save_config(config_path, make_config(prefs=Prefs(min_tolerable_outdoor_f=50.0)))
    stamp = config_path.stat().st_mtime_ns + 5_000_000_000
    os.utime(config_path, ns=(stamp, stamp))

    assert house.poll(after=15).action == "open"
    assert house.titles == ["Open the windows"]


# ---- what gets written down ------------------------------------------------------------------------


def test_every_poll_is_logged_with_whether_the_windows_are_open(make_house):
    house = make_house(notifier=RecordingNotifier(failures=1))

    house.poll()                                        # OPEN could not be sent.
    house.poll(after=15)                                # OPEN sent.
    house.poll(after=15)                                # Nothing new.
    house.poll(at=SUNDAY_MORNING, outdoor_f=80.0)       # CLOSE sent.

    rows = house.observations()
    assert [(r.action, r.windows_open) for r in rows] == [
        ("open", False), ("open", True), ("open", True), ("close", False),
    ]
    first = rows[0]
    assert first.ts == SATURDAY_EVENING
    assert (first.indoor_f, first.outdoor_f, first.wind_mph, first.rain_pct) == (71.0, 62.0, 5.0, 0.0)
    assert first.indoor_source == "ManualSource"
    assert rows[-1].outdoor_f == 80.0


def test_windows_stay_logged_as_open_after_only_one_is_closed(make_house):
    cfg = make_config(
        windows=[
            Window(id="bedroom", name="Bedroom"),
            Window(id="bath", name="Bathroom", exposure=Exposure.TILED),
        ],
        warnings=WarningPrefs(warn_on_rain=True),
    )
    house = make_house(cfg)
    house.poll()
    house.poll(after=15, outdoor_f=62.0, rain_chance_pct=80.0)

    assert [(r.action, r.windows_open) for r in house.observations()] == [
        ("open", True), ("close", True),
    ]


def test_weather_outage_is_logged_without_an_outdoor_reading(make_house):
    house = make_house()
    house.poll()
    house.weather.error = WeatherError("down")
    house.poll(after=15)

    outage = house.observations()[-1]
    assert (outage.action, outage.outdoor_f, outage.wind_mph, outage.rain_pct) == (
        "wait_until", None, None, None,
    )
    assert outage.windows_open is True      # As far as anyone knows, they still are.
    assert outage.indoor_f == 71.0
    assert len(house.events()) == 1         # An outage is not a recommendation.


def test_history_gets_a_row_per_change_not_per_poll(make_house):
    house = make_house()

    house.poll()
    house.poll(after=15)
    house.poll(after=15)
    house.poll(at=SUNDAY_MORNING, outdoor_f=80.0)
    house.poll(after=15)
    house.poll(at=SUNDAY_MORNING.replace(hour=20), outdoor_f=62.0)

    events = house.events()
    assert [(e.action, e.cause, e.notified) for e in events] == [
        ("open", "cooling", True),
        ("close", "warmup", True),
        ("open", "cooling", True),
    ]
    assert len(house.observations()) == 6
    opened = events[0]
    assert opened.ts == SATURDAY_EVENING
    assert opened.title == "Open the windows"
    assert opened.windows == ("bedroom",)
    assert (opened.indoor_f, opened.outdoor_f) == (71.0, 62.0)


def test_history_shows_a_recommendation_that_was_held_back_then_sent(make_house):
    house = make_house(start=SATURDAY_EVENING.replace(hour=23))

    house.poll()
    house.poll(after=15)
    house.poll(at=SUNDAY_MORNING.replace(hour=6, minute=15))

    assert [(e.action, e.notified, e.ts.hour) for e in house.events()] == [
        ("open", False, 23),
        ("open", True, 6),
    ]


def test_history_records_what_was_recommended_even_when_nobody_was_told(make_house):
    house = make_house()

    house.poll(outdoor_f=80.0)
    house.poll(after=15)

    assert [(e.action, e.cause, e.notified) for e in house.events()] == [("close", "warmup", False)]


# ---- running on a schedule ---------------------------------------------------------------------------


class FakeScheduler:
    """Collects jobs; `start()` runs each once, then the user presses Ctrl-C."""

    def __init__(self, **kwargs: Any) -> None:
        self.jobs: list[tuple[Callable[..., Any], str, dict[str, Any]]] = []

    def add_job(self, func: Callable[..., Any], trigger: str, **kwargs: Any) -> None:
        self.jobs.append((func, trigger, kwargs))

    def start(self) -> None:
        for func, _, kwargs in self.jobs:
            func(*kwargs["args"])
        raise KeyboardInterrupt


@pytest.fixture
def fake_scheduler(monkeypatch) -> list[FakeScheduler]:
    created: list[FakeScheduler] = []

    def build(**kwargs: Any) -> FakeScheduler:
        created.append(FakeScheduler(**kwargs))
        return created[-1]

    monkeypatch.setattr(daemon, "BlockingScheduler", build)
    return created


def test_daemon_polls_straight_away_then_every_fifteen_minutes(make_runtime, fake_scheduler, capsys):
    rt = make_runtime()

    run_daemon(rt)      # Returns when interrupted, without a traceback.

    (scheduler,) = fake_scheduler
    ((_, trigger, options),) = scheduler.jobs
    assert POLL_MINUTES == 15
    assert (trigger, options["minutes"]) == ("interval", 15)
    assert options["next_run_time"].tzinfo is not None      # First poll now, not in 15 minutes.
    assert options["max_instances"] == 1
    assert "[Open the windows]" in capsys.readouterr().out
    assert rt.state()["last_action"] == "open"


def test_daemon_can_be_started_from_a_config_and_a_state_path(state_path, fake_scheduler, fake_http):
    run_daemon(make_config(location=None), state_path)

    assert len(fake_scheduler[0].jobs) == 1
    assert fake_http.requests == []         # Not set up: nothing to fetch.


def test_a_poll_that_blows_up_does_not_take_the_daemon_down(make_runtime, fake_scheduler, caplog):
    rt = make_runtime(weather=ScriptedWeather(error=RuntimeError("something nobody planned for")))

    run_daemon(rt)

    assert "Poll failed" in caplog.text
    assert "something nobody planned for" in caplog.text


def test_background_daemon_polls_on_its_own_thread(make_runtime, clock, capsys):
    polled = threading.Event()

    class Watched(ScriptedWeather):
        def hourly_forecast(self, hours: int = 12):
            polled.set()
            return super().hourly_forecast(hours)

    rt = make_runtime(weather=Watched(steady_hours(clock.now, 62.0)))

    scheduler = start_background_daemon(rt)
    try:
        (job,) = scheduler.get_jobs()
        assert job.trigger.interval == timedelta(minutes=15)
        assert polled.wait(timeout=30), "the first poll never ran"
    finally:
        scheduler.shutdown(wait=True)

    assert rt.state()["last_action"] == "open"
    assert "[Open the windows]" in capsys.readouterr().out


def test_as_runtime_accepts_a_runtime_a_store_or_a_config(make_runtime, state_path):
    rt = make_runtime()
    assert as_runtime(rt) is rt

    built = as_runtime(make_config(), state_path)
    assert isinstance(built, Runtime)
    assert built.state_path == state_path
    assert built.cfg.windows[0].id == "bedroom"

    assert as_runtime(rt.store, Path(state_path)).store is rt.store


def test_as_runtime_needs_a_state_path_for_a_bare_config():
    with pytest.raises(ValueError, match="state_path is required"):
        as_runtime(make_config())


# ---- one typed-in reading, a whole night -----------------------------------------------


def _through_the_night(house: House, hours: float, outdoor_f: float) -> list[tuple[str, str]]:
    """Poll every 15 minutes and return (clock time, title) for what was sent."""
    heard = []
    for _ in range(int(hours * 4)):
        before = len(house.titles)
        house.poll(after=15, outdoor_f=outdoor_f)
        heard += [(f"{house.clock.now:%H:%M}", title) for title in house.titles[before:]]
    return heard


def test_a_reading_typed_once_still_gets_its_close_at_the_comfort_floor(make_house):
    house = make_house(make_config(comfort_floor={"min_indoor_f": 66.0}))
    house.indoor_is(76.0)
    house.poll(outdoor_f=58.0)
    assert house.titles == ["Open the windows"]

    heard = _through_the_night(house, 10, 58.0)
    # 76 cools to 66 in just under an hour and a half of 58-degree air.
    assert heard == [("21:30", "Close the windows")]
    body = house.notifier.sent[-1][1]
    assert "Going by the last temperature you entered, it's probably about 65°F" in body
    # What was typed is still what was typed.
    assert house.state["indoor_temp_f"] == 76.0
    # History has the number the decision was made with; the thermal log,
    # which learns how the house behaves, only ever gets real readings.
    assert house.events()[-1].indoor_f == 65.3
    assert {o.indoor_f for o in house.observations()} == {76.0}


def test_the_next_evening_is_offered_without_typing_anything(make_house):
    house = make_house(make_config(comfort_floor={"min_indoor_f": 66.0}))
    house.indoor_is(76.0)
    house.poll(outdoor_f=58.0)
    _through_the_night(house, 10, 58.0)
    assert _through_the_night(house, 12, 88.0) == []        # 06:00 to 18:00
    assert _through_the_night(house, 3, 60.0)[0][1] == "Open the windows"


def test_the_estimate_survives_a_restart(make_house, make_runtime, clock):
    house = make_house(make_config(comfort_floor={"min_indoor_f": 60.0}))
    house.indoor_is(76.0)
    house.poll(outdoor_f=58.0)
    _through_the_night(house, 1, 58.0)
    before = house.rt.snapshot().decision_indoor_f
    assert before < 72

    again = make_runtime(house.rt.cfg, weather=house.weather)
    assert again.snapshot().decision_indoor_f == pytest.approx(before, abs=0.01)


def test_looking_at_the_dashboard_does_not_move_the_estimate(make_house):
    house = make_house()
    house.poll()
    house.poll(after=15)
    saved = house.state["indoor_estimate"]
    house.clock.advance(minutes=10)
    assert house.rt.snapshot().decision_indoor_f < saved["temperature_f"]
    assert house.state["indoor_estimate"] == saved


@pytest.mark.parametrize("saved", ["soup", {}, {"temperature_f": "warm", "typed_f": 76, "time": "x"}])
def test_a_damaged_estimate_falls_back_to_the_reading(make_house, saved):
    house = make_house()
    house.indoor_is(76.0)
    update_state(house.rt.state_path, lambda st: st.update(indoor_estimate=saved))
    assert house.rt.snapshot().decision_indoor_f == 76.0


# ---- announced openings, and windows added later -----------------------------------------


def test_nothing_else_is_sent_before_the_announced_hour(make_house):
    house = make_house()
    house.weather.hours = [
        *steady_hours(house.clock.now, 80.0, 2),
        *steady_hours(house.clock.now + timedelta(hours=2), 62.0, 10),
    ]
    run_once(house.rt, notifier=house.notifier)
    assert house.titles == ["Open the windows at 22:00"]
    assert house.state["opens_at"] == "2024-06-15T22:00:00-06:00"

    # It's 80 out and 72 in, which used to mean "close the windows" 15
    # minutes after being told to open them at ten.
    for _ in range(7):
        house.clock.advance(minutes=15)
        run_once(house.rt, notifier=house.notifier)
    assert house.titles == ["Open the windows at 22:00"]
    # The windows were shut all that while.
    assert {o.windows_open for o in house.observations()} == {False}
    assert house.events()[0].open_at == datetime(2024, 6, 15, 22, 0, tzinfo=DENVER)


def test_a_window_the_rain_ruled_out_is_offered_when_it_stops(make_house):
    house = make_house(make_config(
        warnings=WarningPrefs(warn_on_rain=True),
        windows=[Window(id="bath", name="Bathroom", exposure=Exposure.TILED),
                 Window(id="bed", name="Bedroom", exposure=Exposure.EXPOSED)],
    ))
    house.poll(outdoor_f=62.0, rain_chance_pct=80.0)
    house.poll(after=60, outdoor_f=62.0)
    house.poll(after=15)
    assert house.titles == ["Open: Bathroom", "Open: Bedroom"]
    assert house.state["open_windows"] == ["bath", "bed"]
    # One history row for each, and none for the polls that repeat them.
    assert [e.title for e in house.events()] == ["Open: Bathroom", "Open: Bedroom"]


# ---- when the weather can't be reached ---------------------------------------------------


def test_the_floor_is_watched_through_an_outage(make_house):
    house = make_house(make_config(comfort_floor={"min_indoor_f": 66.0}))
    house.indoor_is(76.0)
    house.poll(outdoor_f=58.0)
    house.weather.error = WeatherError("the weather service is down")
    house.indoor_is(65.5)
    house.clock.advance(minutes=15)
    run_once(house.rt, notifier=house.notifier)
    assert house.titles == ["Open the windows", "Close the windows"]
    # It was sent, so it is history, forecast or no forecast.
    last = house.events()[-1]
    assert (last.action, last.cause, last.outdoor_f, last.notified) == ("close", "comfort_floor", None, True)


def test_an_outage_at_noon_does_not_bring_an_open_to_an_empty_house(make_house):
    house = make_house(make_config(schedule=commuter_week()), start=MONDAY_EVENING)
    house.poll()
    house.indoor_is(74.0)
    house.poll(at=tuesday(7, 45))
    house.weather.error = WeatherError("the weather service is down")
    house.clock.set(tuesday(10))
    run_once(house.rt, notifier=house.notifier)
    house.weather.error = None
    house.poll(at=tuesday(10, 15))
    assert house.titles == ["Open the windows"]


# ---- things around the house that break -----------------------------------------------------


def test_a_full_disk_does_not_repeat_the_message(make_house, monkeypatch, tmp_path):
    import nightcool.state as state_module

    # With a sensor there is nothing else to save that would bring this along.
    sensor = tmp_path / "indoor.txt"
    sensor.write_text("76", encoding="utf-8")
    at_home = make_house(make_config(
        indoor_temp=IndoorTempConfig(source="sensor_file", sensor_file_path=sensor)
    ))
    real = state_module.write_atomically

    def full(path, text):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(state_module, "write_atomically", full)
    for _ in range(4):
        at_home.poll(after=15)
    assert at_home.titles == ["Open the windows"]

    monkeypatch.setattr(state_module, "write_atomically", real)
    at_home.poll(after=15)
    assert at_home.state["last_action"] == "open"       # Caught up, so a restart is safe again.
    assert at_home.titles == ["Open the windows"]


def test_one_missed_sensor_reading_sends_nothing(make_runtime, clock, tmp_path):
    path = tmp_path / "indoor.txt"
    path.write_text("78", encoding="utf-8")
    cfg = make_config(indoor_temp=IndoorTempConfig(
        source="sensor_file", sensor_file_path=path, manual_default_f=68.0
    ))
    weather = ScriptedWeather(steady_hours(clock.now, 70.0))
    rt, notifier = make_runtime(cfg, weather=weather), RecordingNotifier()
    run_once(rt, notifier=notifier)
    path.unlink()
    clock.advance(minutes=15)
    run_once(rt, notifier=notifier)
    path.write_text("78", encoding="utf-8")
    clock.advance(minutes=15)
    run_once(rt, notifier=notifier)
    assert notifier.titles == ["Open the windows"]


def test_a_data_log_made_by_root_goes_to_the_owner_of_the_folder(make_house, monkeypatch):
    handed_over = []
    monkeypatch.setattr(daemon, "hand_over", handed_over.append)
    at_home = make_house()
    at_home.poll()
    at_home.poll(after=15)
    assert handed_over == [at_home.rt.data_log_path]        # Once, when it was new.
