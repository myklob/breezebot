"""The `nightcool` command line."""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from click.testing import Result
from typer.testing import CliRunner

from nightcool import __version__, cli
from nightcool.cli import app, render_starter_config
from nightcool.config import (
    AppConfig,
    GatingConfig,
    Location,
    NotificationConfig,
    WebPushConfig,
    WebServerConfig,
    load_config,
    save_config,
)
from nightcool.notifiers import WebPushNotifier, make_notifier
from nightcool.presets import PRESETS, matching_preset
from nightcool.runtime import Runtime
from nightcool.state import read_state, write_state

from .conftest import (
    DENVER,
    UTC,
    Clock,
    ScriptedWeather,
    StubAqi,
    commuter_week,
    make_config,
    steady_hours,
    weather_down,
)


runner = CliRunner()


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    """No stray BREEZEBOT_* settings, an empty working directory, and no
    changes to this process's logging setup."""
    for name in ("BREEZEBOT_CONFIG", "BREEZEBOT_STATE", "BREEZEBOT_HOME", "BREEZEBOT_NO_BROWSER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: None)


def invoke(*args: object) -> Result:
    return runner.invoke(app, [str(a) for a in args])


def flat(output: str) -> str:
    """Output with the boxes typer draws around usage errors removed."""
    return re.sub(r"[│╭╮╰╯─\s]+", " ", output)


def assert_fails_cleanly(result: Result, *fragments: str) -> None:
    """Exit code 1, one `Error:` line that says why, and no traceback."""
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert "Traceback" not in result.output
    errors = [line for line in result.output.splitlines() if line.startswith("Error: ")]
    assert len(errors) == 1, result.output
    for fragment in fragments:
        assert fragment in errors[0]


@pytest.fixture
def existing_config(config_path) -> Path:
    """A valid, set-up config.yaml."""
    save_config(config_path, make_config(schedule=commuter_week()))
    return config_path


class PinnedRuntime:
    """Stands in for `Runtime` inside the CLI: the real thing, but with
    scripted weather and a fixed clock."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.weather = ScriptedWeather(steady_hours(clock.now, 62.0))
        self.aqi: StubAqi | None = None
        self.built: list[Runtime] = []

    def __call__(self, store: Any, state_path: Path) -> Runtime:
        rt = Runtime(store, state_path, provider=self.weather, aqi_provider=self.aqi, clock=self.clock)
        self.built.append(rt)
        return rt


@pytest.fixture
def pinned(monkeypatch, clock) -> PinnedRuntime:
    stand_in = PinnedRuntime(clock)
    monkeypatch.setattr(cli, "Runtime", stand_in)
    return stand_in


# ---- version and help ---------------------------------------------------------------------------


def test_version():
    result = invoke("--version")
    assert result.exit_code == 0
    assert result.output.strip() == f"BreezeBot (nightcool) {__version__}"


def test_help_lists_the_commands():
    result = invoke("--help")
    assert result.exit_code == 0
    for command in ("init", "run", "check", "forecast", "set-target", "set-leave-time",
                    "set-indoor", "web-push-keys", "presets", "geocode", "poll-once"):
        assert command in result.output


# ---- init ---------------------------------------------------------------------------------------


def test_init_with_a_preset_writes_a_config_that_loads(config_path):
    result = invoke("init", "--preset", "cool_sleeper", "--config", config_path)

    assert result.exit_code == 0
    assert "'Cool sleeper' preset" in result.output
    assert "finish setup in the browser" in result.output
    cfg = load_config(config_path)
    assert cfg.preset == "cool_sleeper"
    assert cfg.location is None
    assert {getattr(cfg.schedule, day).target_f for day in ("mon", "wed", "sun")} == {65.0}
    assert cfg.comfort_floor.min_indoor_f == 62.0
    assert cfg.prefs.min_tolerable_outdoor_f == 48.0
    assert cfg.schedule.mon.leave_at.strftime("%H:%M") == "07:30"
    assert cfg.schedule.sat.home_all_day is True
    assert cfg.notifications.services == ["console"]


def test_init_defaults_to_comfort_first_in_the_working_directory(tmp_path):
    result = invoke("init")

    assert result.exit_code == 0
    cfg = load_config(tmp_path / "config.yaml")
    assert cfg.preset == "comfort_first"
    assert cfg.schedule.mon.target_f == 72.0


@pytest.mark.parametrize("preset", list(PRESETS))
def test_every_preset_makes_a_starter_config_whose_numbers_are_that_preset(preset):
    cfg = AppConfig.model_validate(yaml.safe_load(render_starter_config(preset)))

    assert cfg.preset == preset
    assert matching_preset(cfg.schedule, cfg.comfort_floor, cfg.prefs) == preset


def test_init_with_an_address(config_path):
    result = invoke("init", "--address", "1234 Main St, Denver CO", "--config", config_path)

    assert result.exit_code == 0
    assert "nightcool check" in result.output
    assert load_config(config_path).location == Location(address="1234 Main St, Denver CO")


@pytest.mark.parametrize(
    "address",
    ['Flat "B", 12 Main St: Rear #4', "12 Rue de l'Église, Montréal", "C:\\Users\\home", "{not: yaml}"],
)
def test_init_address_with_awkward_characters_survives_the_yaml(config_path, address):
    result = invoke("init", "--address", address, "--config", config_path)

    assert result.exit_code == 0
    assert load_config(config_path).location.address == address


def test_init_does_not_overwrite_an_existing_config(config_path):
    config_path.write_text("# my hand-written config\n", encoding="utf-8")

    result = invoke("init", "--config", config_path)

    assert_fails_cleanly(result, "already exists", "--force")
    assert config_path.read_text(encoding="utf-8") == "# my hand-written config\n"


def test_init_force_overwrites(config_path):
    config_path.write_text("# my hand-written config\n", encoding="utf-8")

    result = invoke("init", "--preset", "energy_saver", "--config", config_path, "--force")

    assert result.exit_code == 0
    assert load_config(config_path).preset == "energy_saver"


def test_init_with_an_unknown_preset_names_the_choices(config_path):
    result = invoke("init", "--preset", "arctic", "--config", config_path)

    assert_fails_cleanly(
        result, "unknown preset 'arctic'", "comfort_first, energy_saver, cool_sleeper, custom"
    )
    assert not config_path.exists()


def test_init_creates_missing_folders(tmp_path):
    target = tmp_path / "new" / "folder" / "config.yaml"
    assert invoke("init", "--config", target).exit_code == 0
    assert load_config(target).preset == "comfort_first"


def test_init_uses_breezebot_home_when_it_is_set(tmp_path, monkeypatch):
    monkeypatch.setenv("BREEZEBOT_HOME", str(tmp_path / "home"))

    assert invoke("init").exit_code == 0

    assert (tmp_path / "home" / "config.yaml").exists()
    assert not (tmp_path / "config.yaml").exists()


def test_config_path_can_come_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("BREEZEBOT_CONFIG", str(tmp_path / "elsewhere.yaml"))
    assert invoke("init").exit_code == 0
    assert (tmp_path / "elsewhere.yaml").exists()


# ---- presets ------------------------------------------------------------------------------------


def test_presets_lists_every_preset_with_its_description():
    result = invoke("presets")

    assert result.exit_code == 0
    for preset in PRESETS.values():
        assert preset.key in result.output
        assert preset.name in result.output
        assert preset.tagline in result.output
        assert preset.description in result.output


# ---- set-target ---------------------------------------------------------------------------------


def test_set_target_for_one_day(existing_config):
    invoke("init", "--preset", "cool_sleeper", "--config", existing_config, "--force")

    result = invoke("set-target", "mon", "68", "--config", existing_config)

    assert result.exit_code == 0
    assert "Set target_f=68 for mon." in result.output
    cfg = load_config(existing_config)
    assert (cfg.schedule.mon.target_f, cfg.schedule.tue.target_f) == (68.0, 65.0)
    assert cfg.schedule.mon.leave_at.strftime("%H:%M") == "07:30"
    assert cfg.preset == "custom"       # No longer the preset's numbers.


def test_set_target_for_every_day(existing_config):
    result = invoke("set-target", "all", "70.5", "--config", existing_config)

    assert result.exit_code == 0
    schedule = load_config(existing_config).schedule
    assert {getattr(schedule, day).target_f for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")} == {70.5}


def test_set_target_for_the_weekdays(existing_config):
    """As the README shows it."""
    result = invoke("set-target", "weekdays", "68", "--config", existing_config)
    assert result.exit_code == 0
    schedule = load_config(existing_config).schedule
    assert [getattr(schedule, d).target_f for d in ("mon", "tue", "wed", "thu", "fri")] == [68.0] * 5
    assert schedule.sat.target_f == schedule.sun.target_f == 65.0


def test_set_target_uses_config_yaml_in_the_working_directory(tmp_path):
    save_config(tmp_path / "config.yaml", make_config())
    assert invoke("set-target", "sun", "66").exit_code == 0
    assert load_config(tmp_path / "config.yaml").schedule.sun.target_f == 66.0


def test_set_target_rejects_an_unknown_day(existing_config):
    before = existing_config.read_bytes()

    result = invoke("set-target", "funday", "68", "--config", existing_config)

    assert result.exit_code == 2
    assert "unknown day 'funday'" in flat(result.output)
    assert existing_config.read_bytes() == before


def test_set_target_out_of_range_is_refused_and_nothing_is_written(existing_config):
    before = existing_config.read_bytes()

    result = invoke("set-target", "mon", "150", "--config", existing_config)

    assert_fails_cleanly(result, "config: schedule.mon.target_f", "less than or equal to 100")
    assert existing_config.read_bytes() == before


def test_set_target_without_a_config_says_how_to_make_one(tmp_path):
    result = invoke("set-target", "mon", "68", "--config", tmp_path / "missing.yaml")
    assert_fails_cleanly(result, "Config file not found", "missing.yaml", "nightcool init")


# ---- set-leave-time -----------------------------------------------------------------------------


def test_set_leave_time_for_one_day(existing_config):
    result = invoke("set-leave-time", "mon", "08:15", "--config", existing_config)

    assert result.exit_code == 0
    assert "Updated leave time for mon." in result.output
    schedule = load_config(existing_config).schedule
    assert schedule.mon.leave_at.strftime("%H:%M") == "08:15"
    assert schedule.tue.leave_at.strftime("%H:%M") == "07:30"


def test_set_leave_time_for_the_working_week(existing_config):
    result = invoke("set-leave-time", "weekdays", "06:45", "--config", existing_config)

    assert "mon, tue, wed, thu, fri" in result.output
    schedule = load_config(existing_config).schedule
    assert {getattr(schedule, d).leave_at.strftime("%H:%M") for d in ("mon", "tue", "wed", "thu", "fri")} == {"06:45"}
    assert schedule.sat.home_all_day is True and schedule.sat.leave_at is None


def test_set_leave_time_home_means_home_all_day(existing_config):
    assert invoke("set-leave-time", "fri", "home", "--config", existing_config).exit_code == 0

    friday = load_config(existing_config).schedule.fri
    assert (friday.home_all_day, friday.leave_at) == (True, None)


def test_set_leave_time_on_a_home_day_makes_it_a_leaving_day(existing_config):
    assert invoke("set-leave-time", "sat", "09:00", "--config", existing_config).exit_code == 0

    saturday = load_config(existing_config).schedule.sat
    assert (saturday.home_all_day, saturday.leave_at.strftime("%H:%M")) == (False, "09:00")


def test_set_leave_time_for_all_days(existing_config):
    assert invoke("set-leave-time", "all", "HOME", "--config", existing_config).exit_code == 0
    schedule = load_config(existing_config).schedule
    assert all(getattr(schedule, d).home_all_day for d in ("mon", "wed", "sun"))


@pytest.mark.parametrize(
    "day, when, complaint",
    [("mon", "half past seven", "invalid time"), ("mon", "25:00", "invalid time"), ("funday", "07:30", "unknown day")],
)
def test_set_leave_time_rejects_bad_input(existing_config, day, when, complaint):
    before = existing_config.read_bytes()

    result = invoke("set-leave-time", day, when, "--config", existing_config)

    assert result.exit_code == 2
    assert complaint in flat(result.output)
    assert existing_config.read_bytes() == before


# ---- set-indoor ---------------------------------------------------------------------------------


def test_set_indoor_records_the_reading_and_when(state_path):
    result = invoke("set-indoor", "74.5", "--state", state_path)

    assert result.exit_code == 0
    assert "Indoor temp set to 74.5°F" in result.output
    state = read_state(state_path)
    assert state["indoor_temp_f"] == 74.5
    assert datetime.fromisoformat(state["indoor_temp_time"]).tzinfo is not None


def test_set_indoor_keeps_everything_else_in_the_state_file(state_path):
    write_state(state_path, {"last_action": "open", "open_windows": ["bedroom"]})

    invoke("set-indoor", "70", "--state", state_path)

    state = read_state(state_path)
    assert (state["last_action"], state["open_windows"], state["indoor_temp_f"]) == ("open", ["bedroom"], 70.0)


def test_set_indoor_defaults_to_state_json_in_the_working_directory(tmp_path):
    assert invoke("set-indoor", "71").exit_code == 0
    assert read_state(tmp_path / "state.json")["indoor_temp_f"] == 71.0


def test_set_indoor_state_path_can_come_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("BREEZEBOT_STATE", str(tmp_path / "elsewhere.json"))
    assert invoke("set-indoor", "71").exit_code == 0
    assert read_state(tmp_path / "elsewhere.json")["indoor_temp_f"] == 71.0


@pytest.mark.parametrize("reading", ["150", "451"])
def test_set_indoor_refuses_an_implausible_reading(state_path, reading):
    result = invoke("set-indoor", reading, "--state", state_path)

    assert_fails_cleanly(result, "not a plausible indoor temperature")
    assert not state_path.exists()


def test_set_indoor_needs_a_number(state_path):
    result = invoke("set-indoor", "warm", "--state", state_path)
    assert result.exit_code == 2
    assert not state_path.exists()


# ---- web-push-keys ------------------------------------------------------------------------------


def test_web_push_keys_prints_a_snippet_that_works_as_config(tmp_path):
    from py_vapid import Vapid

    result = invoke("web-push-keys")

    assert result.exit_code == 0
    snippet = result.output.split("Paste into config.yaml:", 1)[1]
    notifications = NotificationConfig.model_validate(yaml.safe_load(snippet)["notifications"])
    assert notifications.services == ["web_push"]
    assert Vapid.from_string(notifications.web_push.vapid_private_key).public_key is not None
    assert isinstance(make_notifier(notifications, state_path=tmp_path / "state.json"), WebPushNotifier)


def test_web_push_keys_are_new_every_time():
    assert invoke("web-push-keys").output != invoke("web-push-keys").output


def test_web_push_keys_config_saves_the_keys_and_turns_the_channel_on(existing_config):
    from py_vapid import Vapid

    result = invoke("web-push-keys", "--config", existing_config)

    assert result.exit_code == 0
    assert "enabled web_push" in result.output
    notifications = load_config(existing_config).notifications
    assert notifications.services == ["web_push"]       # The console placeholder is replaced.
    keys = notifications.web_push
    assert keys.vapid_public_key and keys.vapid_private_key
    assert Vapid.from_string(keys.vapid_private_key).public_key is not None
    assert keys.vapid_private_key not in result.output  # Saved, not shown.


def test_web_push_keys_config_keeps_other_channels_and_the_contact(config_path):
    save_config(config_path, make_config(notifications=NotificationConfig(
        services=["ntfy"], ntfy_topic="my-windows",
        web_push=WebPushConfig(
            vapid_public_key="old-public", vapid_private_key="old-private",
            vapid_subject="mailto:owner@example.com",
        ),
    )))

    assert invoke("web-push-keys", "--config", config_path).exit_code == 0

    notifications = load_config(config_path).notifications
    assert notifications.services == ["ntfy", "web_push"]
    assert notifications.web_push.vapid_subject == "mailto:owner@example.com"
    assert notifications.web_push.vapid_public_key != "old-public"
    assert notifications.web_push.vapid_private_key != "old-private"


def test_web_push_keys_config_that_does_not_exist(tmp_path):
    result = invoke("web-push-keys", "--config", tmp_path / "missing.yaml")
    assert_fails_cleanly(result, "Config file not found")


# ---- check --------------------------------------------------------------------------------------


def test_check_prints_tonights_plan(existing_config, state_path, pinned):
    save_config(existing_config, make_config())

    result = invoke("check", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert "Indoor: 71.0°F (source: ManualSource)" in lines
    assert "Outdoor: 62.0°F" in lines
    assert "Today's target: 65°F, home all day" in lines
    assert "Action: open" in lines
    assert "Title:  Open the windows" in lines
    assert "Windows: bedroom" in lines
    assert "Open at:  2024-06-15 20:00:00-06:00" in lines
    assert "Close at: 2024-06-16 06:00:00-06:00" in lines
    assert any(line.startswith("Reason: Outdoor 62.0°F at 20:00") for line in lines)
    assert "Problem" not in result.output


def test_check_only_looks(existing_config, state_path, pinned, tmp_path):
    result = invoke("check", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 0
    assert not state_path.exists()              # Nobody was told anything.
    assert not (tmp_path / "data_log.sqlite").exists()


def test_check_on_a_working_day_shows_the_leave_time(existing_config, state_path, pinned, clock):
    clock.set(datetime(2024, 6, 17, 20, 0, tzinfo=DENVER))      # A Monday.
    pinned.weather.hours = steady_hours(clock.now, 62.0)

    result = invoke("check", "--config", existing_config, "--state", state_path)

    assert "Today's target: 65°F, leave at 07:30" in result.output.splitlines()


def test_check_shows_dew_point_and_air_quality_when_known(config_path, state_path, pinned, clock):
    save_config(config_path, make_config(gating=GatingConfig(max_aqi=100)))
    pinned.weather.hours = steady_hours(clock.now, 62.0, dew_point_f=50.0)
    pinned.aqi = StubAqi(42)

    result = invoke("check", "--config", config_path, "--state", state_path)

    assert "Outdoor: 62.0°F (dew point 50°F, AQI 42)" in result.output.splitlines()


def test_check_uses_the_indoor_reading_from_set_indoor(existing_config, state_path, pinned):
    invoke("set-indoor", "60", "--state", state_path)

    result = invoke("check", "--config", existing_config, "--state", state_path)

    assert "Indoor: 60.0°F (source: ManualSource)" in result.output.splitlines()
    assert "Action: close" in result.output.splitlines()


def test_check_with_the_weather_down_exits_1_and_says_why(existing_config, state_path, pinned):
    pinned.weather.error = weather_down("Could not reach the National Weather Service: timed out").error

    result = invoke("check", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output
    assert "Problem (weather): Could not reach the National Weather Service: timed out" in result.output
    assert "Action: wait_until" in result.output


def test_check_with_only_air_quality_unavailable_still_succeeds(config_path, state_path, pinned):
    save_config(config_path, make_config(gating=GatingConfig(max_aqi=100)))
    pinned.aqi = StubAqi(error="AirNow did not respond")

    result = invoke("check", "--config", config_path, "--state", state_path)

    assert result.exit_code == 0
    assert "Problem (air_quality): AirNow did not respond" in result.output
    assert "Action: open" in result.output


def test_check_before_setup_says_to_finish_setup(config_path, state_path, pinned):
    invoke("init", "--config", config_path)

    result = invoke("check", "--config", config_path, "--state", state_path)

    assert_fails_cleanly(result, "No location is set yet")


def test_check_without_a_config_file(tmp_path):
    result = invoke("check", "--config", tmp_path / "missing.yaml")
    assert_fails_cleanly(result, "Config file not found", "nightcool init")


@pytest.mark.parametrize("command", ["check", "forecast", "poll-once", "test-notify", "daemon"])
def test_commands_that_need_a_config_fail_cleanly_without_one(command):
    result = invoke(command)
    assert_fails_cleanly(result, "Config file not found: config.yaml")


@pytest.mark.parametrize(
    "text, complaint",
    [
        ("schedule: [mon\n", "is not valid YAML"),
        ("windows:\n  - id: a\n\tname: tabbed\n", "is not valid YAML"),
        ("", "is empty or is not a YAML mapping"),
        ("comfort_floor: {min_indoor_f: 500}\n", "config: comfort_floor.min_indoor_f"),
        ("location: {latitude: 39.74, longitude: -104.99, timezone: Mars/Olympus}\n", "Mars/Olympus"),
        ("windows: [{id: a, name: A}, {id: a, name: B}]\n", "window ids must be unique"),
    ],
    ids=["unclosed bracket", "tab indent", "empty file", "out of range", "bad time zone", "duplicate ids"],
)
@pytest.mark.parametrize("command", ["check", "forecast"])
def test_a_config_file_with_a_mistake_is_one_error_line_not_a_traceback(
    config_path, command, text, complaint
):
    config_path.write_text(text, encoding="utf-8")

    result = invoke(command, "--config", config_path)

    assert_fails_cleanly(result, complaint)


def test_config_path_that_is_a_folder_fails_cleanly(tmp_path):
    result = invoke("check", "--config", tmp_path)
    assert_fails_cleanly(result)


# check and forecast against the real weather and geocoding clients


def test_check_when_the_weather_service_is_failing(existing_config, state_path, fake_http):
    fake_http.handler = lambda request: httpx.Response(503)

    result = invoke("check", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output
    assert "Problem (weather): NWS returned HTTP 503" in result.output
    assert {r.url.host for r in fake_http.requests} == {"api.weather.gov"}


def test_check_when_the_address_cannot_be_found(config_path, state_path, fake_http):
    fake_http.handler = lambda request: httpx.Response(200, json={"result": {"addressMatches": []}})
    save_config(config_path, make_config(location=Location(address="nowhere in particular")))

    result = invoke("check", "--config", config_path, "--state", state_path)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output
    assert "Problem (location): No match for address: 'nowhere in particular'" in result.output


def test_forecast_when_the_weather_service_is_failing(existing_config, state_path, fake_http):
    fake_http.handler = lambda request: httpx.Response(503)

    result = invoke("forecast", "--config", existing_config, "--state", state_path)

    assert_fails_cleanly(result, "NWS returned HTTP 503")


def test_forecast_for_a_house_outside_the_united_states(config_path, state_path, fake_http):
    fake_http.handler = lambda request: httpx.Response(404, json={"detail": "Unable to provide data"})
    save_config(config_path, make_config(location=Location(latitude=51.5, longitude=-0.12, timezone="Europe/London")))

    result = invoke("forecast", "--config", config_path, "--state", state_path)

    assert_fails_cleanly(result, "only covers the United States")


def test_forecast_when_the_address_cannot_be_found(config_path, state_path, fake_http):
    fake_http.handler = lambda request: httpx.Response(200, json={"result": {"addressMatches": []}})
    save_config(config_path, make_config(location=Location(address="nowhere in particular")))

    result = invoke("forecast", "--config", config_path, "--state", state_path)

    assert_fails_cleanly(result, "No match for address: 'nowhere in particular'")


def test_forecast_when_the_network_is_down(existing_config, state_path, fake_http):
    def unplugged(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network is unreachable")

    fake_http.handler = unplugged

    result = invoke("forecast", "--config", existing_config, "--state", state_path)

    assert_fails_cleanly(result, "Could not reach the National Weather Service")


# ---- forecast -----------------------------------------------------------------------------------


def test_forecast_prints_a_table_with_twelve_hours(existing_config, state_path, pinned):
    result = invoke("forecast", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 0
    header, *rows = result.output.splitlines()
    assert header.split() == ["Time", "Temp°F", "Dew°F", "Wind", "Gust", "Dir°", "Rain%", "AQI"]
    assert len(rows) == 12
    assert rows[0].split() == ["2024-06-15", "20:00", "MDT", "62.0", "-", "5.0", "8.0", "270", "0", "-"]
    assert rows[-1].startswith("2024-06-16 07:00 MDT")


def test_forecast_shows_no_direction_for_a_calm_hour(existing_config, state_path, pinned):
    pinned.weather = ScriptedWeather(
        [replace(h, wind_speed_mph=0.0, wind_direction_deg=None) for h in steady_hours(pinned.clock.now, 62.0)]
    )
    result = invoke("forecast", "--config", existing_config, "--state", state_path)
    assert result.output.splitlines()[1].split()[5:8] == ["0.0", "8.0", "-"]


def test_forecast_hours_option(existing_config, state_path, pinned):
    result = invoke("forecast", "--hours", "3", "--config", existing_config, "--state", state_path)
    assert len(result.output.splitlines()) == 1 + 3


@pytest.mark.parametrize("hours", ["0", "49", "many"])
def test_forecast_hours_must_be_between_1_and_48(existing_config, state_path, pinned, hours):
    result = invoke("forecast", "--hours", hours, "--config", existing_config, "--state", state_path)
    assert result.exit_code == 2


def test_forecast_times_are_on_the_house_clock(existing_config, state_path, pinned, clock):
    pinned.weather.hours = steady_hours(clock.now.astimezone(UTC), 62.0)

    result = invoke("forecast", "--hours", "1", "--config", existing_config, "--state", state_path)

    assert result.output.splitlines()[1].startswith("2024-06-15 20:00 MDT")


def test_forecast_shows_dew_point_and_air_quality(config_path, state_path, pinned, clock):
    save_config(config_path, make_config(gating=GatingConfig(max_aqi=100)))
    pinned.weather.hours = steady_hours(clock.now, 62.0, dew_point_f=50.4)
    pinned.aqi = StubAqi(42)

    result = invoke("forecast", "--hours", "1", "--config", config_path, "--state", state_path)

    assert result.output.splitlines()[1].split() == [
        "2024-06-15", "20:00", "MDT", "62.0", "50", "5.0", "8.0", "270", "0", "42",
    ]


def test_forecast_mentions_air_quality_being_unavailable(config_path, state_path, pinned):
    save_config(config_path, make_config(gating=GatingConfig(max_aqi=100)))
    pinned.aqi = StubAqi(error="AirNow did not respond")

    result = invoke("forecast", "--config", config_path, "--state", state_path)

    assert result.exit_code == 0
    assert "Problem (air_quality): AirNow did not respond" in result.output


def test_forecast_with_the_weather_down(existing_config, state_path, pinned):
    pinned.weather.error = weather_down("Could not reach the National Weather Service").error

    result = invoke("forecast", "--config", existing_config, "--state", state_path)

    assert_fails_cleanly(result, "Could not reach the National Weather Service")


def test_forecast_before_setup(config_path, state_path, pinned):
    invoke("init", "--config", config_path)

    result = invoke("forecast", "--config", config_path, "--state", state_path)

    assert_fails_cleanly(result, "No location is set yet", "nightcool geocode")


# ---- poll-once, daemon, test-notify --------------------------------------------------------------


def test_poll_once_notifies_and_remembers(existing_config, state_path, pinned):
    save_config(existing_config, make_config())

    result = invoke("poll-once", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 0
    assert "[Open the windows]" in result.output        # The console channel.
    assert "Action: open" in result.output.splitlines()
    assert read_state(state_path)["last_action"] == "open"

    again = invoke("poll-once", "--config", existing_config, "--state", state_path)
    assert "[Open the windows]" not in again.output


def test_poll_once_before_setup_is_not_an_error(config_path, state_path, pinned):
    invoke("init", "--config", config_path)

    result = invoke("poll-once", "--config", config_path, "--state", state_path)

    assert result.exit_code == 0
    assert "Action: wait_until" in result.output


def test_daemon_runs_the_loop_on_this_config_and_state(existing_config, state_path, monkeypatch):
    started: list[Runtime] = []
    monkeypatch.setattr(cli, "run_daemon", started.append)

    result = invoke("daemon", "--config", existing_config, "--state", state_path, "--verbose")

    assert result.exit_code == 0
    (rt,) = started
    assert (rt.store.path, rt.state_path) == (existing_config, state_path)


def test_test_notify_sends_through_the_configured_channel(existing_config, state_path):
    result = invoke("test-notify", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 0
    assert "[BreezeBot test]" in result.output
    assert "Sent via console." in result.output


def test_test_notify_reports_a_channel_that_is_down(config_path, state_path, fake_http):
    fake_http.handler = lambda request: httpx.Response(500)
    save_config(config_path, make_config(notifications=NotificationConfig(services=["ntfy"], ntfy_topic="my-windows")))

    result = invoke("test-notify", "--config", config_path, "--state", state_path)

    assert_fails_cleanly(result, "Could not send", "500")


def test_test_notify_names_the_channel_that_failed_next_to_one_that_worked(
    config_path, state_path, fake_http
):
    save_config(config_path, make_config(notifications=NotificationConfig(
        services=["ntfy", "pushover"], ntfy_topic="my-windows",
        pushover_user_key="u", pushover_app_token="a",
    )))
    fake_http.handler = lambda request: httpx.Response(200 if request.url.host == "ntfy.sh" else 400)

    result = invoke("test-notify", "--config", config_path, "--state", state_path)

    assert "Sent via ntfy." in result.output
    assert_fails_cleanly(result, "pushover", "400")


# ---- geocode ------------------------------------------------------------------------------------


def census(*matches: dict[str, Any]) -> Any:
    return lambda request: httpx.Response(200, json={"result": {"addressMatches": list(matches)}})


DENVER_MATCH = {
    "matchedAddress": "1 MAIN ST, DENVER, CO, 80202",
    "coordinates": {"x": -104.99, "y": 39.74},
}


def test_geocode_prints_the_match(fake_http):
    fake_http.handler = census(DENVER_MATCH)

    result = invoke("geocode", "1 Main St, Denver CO")

    assert result.exit_code == 0
    assert result.output.splitlines() == [
        "Matched: 1 MAIN ST, DENVER, CO, 80202",
        "Latitude:  39.74",
        "Longitude: -104.99",
    ]
    assert fake_http.requests[0].url.params["address"] == "1 Main St, Denver CO"


def test_geocode_config_saves_the_new_place(fake_http, config_path):
    fake_http.handler = census(DENVER_MATCH)
    save_config(config_path, make_config(location=Location(
        address="400 Broad St, Seattle WA", latitude=47.62, longitude=-122.35,
        timezone="America/Los_Angeles",
    )))

    result = invoke("geocode", "1 Main St, Denver CO", "--config", config_path)

    assert result.exit_code == 0
    assert f"Wrote the location into {config_path}." in result.output
    # The old place's time zone goes with it.
    assert load_config(config_path).location == Location(
        address="1 MAIN ST, DENVER, CO, 80202", latitude=39.74, longitude=-104.99,
    )


def test_geocode_without_a_match(fake_http, config_path):
    fake_http.handler = census()
    save_config(config_path, make_config())
    before = config_path.read_bytes()

    result = invoke("geocode", "nowhere in particular", "--config", config_path)

    assert_fails_cleanly(result, "No match for address: 'nowhere in particular'")
    assert config_path.read_bytes() == before


def test_geocode_when_the_geocoder_is_down(fake_http):
    fake_http.handler = lambda request: httpx.Response(502)
    result = invoke("geocode", "1 Main St, Denver CO")
    assert_fails_cleanly(result, "Census Geocoder request failed")


def test_geocode_into_a_config_that_does_not_exist(fake_http, tmp_path):
    fake_http.handler = census(DENVER_MATCH)
    result = invoke("geocode", "1 Main St, Denver CO", "--config", tmp_path / "missing.yaml")
    assert_fails_cleanly(result, "Config file not found")


# ---- serve and run ------------------------------------------------------------------------------


class FakeScheduler:
    def __init__(self) -> None:
        self.shutdowns: list[bool] = []

    def shutdown(self, wait: bool = True) -> None:
        self.shutdowns.append(wait)


class Launch:
    """Records what `run` / `serve` start instead of starting it."""

    def __init__(self) -> None:
        self.served: list[Runtime] = []
        self.polling: list[Runtime] = []
        self.scheduler = FakeScheduler()
        self.browser: list[str] = []
        self.server_error: BaseException | None = None

    def run_server(self, rt: Runtime) -> None:
        # The poller is still alive while the server runs.
        assert self.scheduler.shutdowns == []
        self.served.append(rt)
        if self.server_error is not None:
            raise self.server_error

    def start_background_daemon(self, rt: Runtime) -> FakeScheduler:
        self.polling.append(rt)
        return self.scheduler


@pytest.fixture
def launch(monkeypatch) -> Launch:
    import nightcool.web

    recorder = Launch()
    monkeypatch.setattr(nightcool.web, "run_server", recorder.run_server)
    monkeypatch.setattr(cli, "start_background_daemon", recorder.start_background_daemon)
    monkeypatch.setattr(cli, "_open_browser_later", recorder.browser.append)
    return recorder


def test_serve_starts_only_the_web_app(existing_config, state_path, launch):
    result = invoke("serve", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 0
    (rt,) = launch.served
    assert (rt.store.path, rt.state_path) == (existing_config, state_path)
    assert launch.polling == []
    assert launch.browser == []


def test_run_starts_the_poller_and_the_web_app_on_one_runtime(existing_config, state_path, launch):
    result = invoke("run", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 0
    assert launch.polling == launch.served
    assert launch.served[0].store.path == existing_config
    assert launch.scheduler.shutdowns == [False]        # Stopped once the server returns.
    assert launch.browser == []


def test_run_stops_the_poller_even_if_the_server_dies(existing_config, state_path, launch):
    launch.server_error = RuntimeError("address already in use")

    result = invoke("run", "--config", existing_config, "--state", state_path)

    assert result.exit_code == 1
    assert launch.scheduler.shutdowns == [False]


@pytest.mark.parametrize("command", ["run", "serve"])
def test_first_start_without_a_config_writes_a_starter_one(tmp_path, launch, command):
    target = tmp_path / "fresh" / "config.yaml"

    result = invoke(command, "--config", target, "--state", tmp_path / "fresh" / "state.json")

    assert result.exit_code == 0
    assert "a starter one was written to" in result.output
    assert "Finish setting up in the browser." in result.output
    cfg = load_config(target)
    assert (cfg.location, cfg.preset) == (None, "comfort_first")
    (rt,) = launch.served
    assert rt.store.path == target
    assert not rt.is_set_up


def test_starting_again_keeps_the_existing_config(existing_config, state_path, launch):
    before = existing_config.read_bytes()

    result = invoke("run", "--config", existing_config, "--state", state_path)

    assert "starter" not in result.output
    assert existing_config.read_bytes() == before


@pytest.mark.parametrize(
    "web, url",
    [
        (WebServerConfig(), "http://127.0.0.1:8765"),
        (WebServerConfig(host="0.0.0.0", port=9000), "http://127.0.0.1:9000"),
        (WebServerConfig(host="::", port=9000), "http://127.0.0.1:9000"),
        (WebServerConfig(host="192.168.1.20"), "http://192.168.1.20:8765"),
    ],
    ids=["default", "all interfaces", "all ipv6 interfaces", "one address"],
)
@pytest.mark.parametrize("command", ["run", "serve"])
def test_open_browser_points_at_somewhere_a_browser_can_reach(config_path, state_path, launch, command, web, url):
    save_config(config_path, make_config(web=web))

    result = invoke(command, "--open-browser", "--config", config_path, "--state", state_path)

    assert result.exit_code == 0
    assert launch.browser == [url]


def test_browser_opens_shortly_after_start_without_blocking(monkeypatch):
    import time
    import webbrowser

    naps: list[float] = []
    opened = threading.Event()
    urls: list[str] = []

    def open_url(url: str) -> bool:
        urls.append(url)
        opened.set()
        return True

    monkeypatch.setattr(time, "sleep", naps.append)
    monkeypatch.setattr(webbrowser, "open", open_url)

    cli._open_browser_later("http://127.0.0.1:8765")

    assert opened.wait(timeout=30)
    assert urls == ["http://127.0.0.1:8765"]
    assert naps == [1.0]        # Gives the server a moment to come up first.


def test_starter_config_is_commented_and_names_its_preset():
    text = render_starter_config("energy_saver")

    assert "preset: energy_saver" in text
    assert "Energy saver" in text
    assert "# No location yet" in text
    assert yaml.safe_load(text)["windows"][0]["id"] == "all"
