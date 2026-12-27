"""The self-hosted HTTP API (docs/API.md) and the files served around it."""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from nightcool import __version__, history
from nightcool.config import (
    WEEKDAY_KEYS,
    AppConfig,
    ConfigStore,
    DaySchedule,
    EmailConfig,
    Exposure,
    GatingConfig,
    Location,
    NotificationConfig,
    Prefs,
    WarningPrefs,
    WebPushConfig,
    WebServerConfig,
    Window,
    load_config,
    save_config,
)
from nightcool.daemon import run_once
from nightcool.notifiers import generate_vapid_keys
from nightcool.runtime import Runtime
from nightcool.state import read_state, write_state
from nightcool.thermal import Observation, connect, log_observation
from nightcool.web import app as web_app
from nightcool.web.app import count_open_events, create_app, run_server

from .conftest import (
    DENVER,
    SATURDAY_EVENING,
    Clock,
    RecordingNotifier,
    ScriptedWeather,
    StubAqi,
    commuter_week,
    home_all_week,
    make_config,
    steady_hours,
    weather_down,
)
from .test_runtime import FAR_EVENING, night_from
from .test_weather import GRID_URL, HOURLY_URL, FakeNws


SUNDAY_MORNING = datetime(2024, 6, 16, 9, 0, tzinfo=DENVER)
MONDAY_EVENING = datetime(2024, 6, 17, 20, 0, tzinfo=DENVER)

BROWSER = {
    "endpoint": "https://push.example.com/send/phone",
    "keys": {"p256dh": "browser-public-key", "auth": "browser-auth"},
}

CENSUS_MATCH = {
    "matchedAddress": "1 MAIN ST, DENVER, CO, 80202",
    "coordinates": {"x": -104.99, "y": 39.74},
}


@pytest.fixture
def make_app(make_runtime) -> Callable[..., tuple[TestClient, Runtime]]:
    """Build the app on a config that is saved to disk (so it can be edited)."""

    def build(cfg: AppConfig | None = None, **kwargs: Any) -> tuple[TestClient, Runtime]:
        kwargs.setdefault("on_disk", True)
        rt = make_runtime(cfg, **kwargs)
        return TestClient(create_app(rt)), rt

    return build


def put(client: TestClient, body: dict[str, Any]) -> httpx.Response:
    return client.put("/api/preferences", json=body)


def internet(
    *,
    matches: list[dict[str, Any]] | None = None,
    time_zone: str = "America/Denver",
    points_status: int = 200,
) -> Callable[[httpx.Request], httpx.Response]:
    """The Census geocoder and the NWS gridpoint lookup, as one handler."""
    found = [CENSUS_MATCH] if matches is None else matches

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "geocoding.geo.census.gov":
            return httpx.Response(200, json={"result": {"addressMatches": found}})
        if request.url.host == "api.weather.gov" and request.url.path.startswith("/points/"):
            if points_status != 200:
                return httpx.Response(
                    points_status, json={"detail": "Unable to provide data for requested point"}
                )
            return httpx.Response(200, json={"properties": {
                "forecastHourly": HOURLY_URL, "forecastGridData": GRID_URL, "timeZone": time_zone,
            }})
        raise AssertionError(f"unexpected request to {request.url}")

    return handler


# ---- session ------------------------------------------------------------------------------------


def test_session_on_a_working_install(make_app):
    client, _ = make_app()
    assert client.get("/api/session").json() == {
        "mode": "self_hosted",
        "authenticated": True,
        "user": None,
        "needs_onboarding": False,
        "version": __version__,
        "auth": {"methods": []},
        "can_quit": False,
    }


def test_session_before_setup_asks_for_onboarding(make_app):
    client, _ = make_app(make_config(location=None))
    session = client.get("/api/session")
    assert session.status_code == 200
    assert session.json()["needs_onboarding"] is True


def test_onboarding_from_nothing_to_a_first_recommendation(make_app):
    client, _ = make_app(make_config(location=None))
    assert client.get("/api/status").json() == {"needs_onboarding": True, "version": __version__}
    assert client.get("/api/preferences").json()["location"] is None
    assert client.get("/api/preferences").json()["onboarded"] is False

    saved = put(client, {
        "location": {"latitude": 39.74, "longitude": -104.99, "timezone": "America/Denver"},
        "preset": "cool_sleeper",
        "onboarded": True,
    })

    assert saved.status_code == 200
    assert client.get("/api/session").json()["needs_onboarding"] is False
    status = client.get("/api/status").json()
    assert status["needs_onboarding"] is False
    assert status["decision"]["action"] == "open"


# ---- status ---------------------------------------------------------------------------------------


def test_status_before_setup_fetches_nothing(make_app):
    weather = ScriptedWeather()
    client, _ = make_app(make_config(location=None), weather=weather)

    assert client.get("/api/status").json() == {"needs_onboarding": True, "version": __version__}
    assert weather.forecast_calls == 0


def test_status_on_a_cool_evening(make_app):
    client, _ = make_app()

    response = client.get("/api/status")
    status = response.json()

    assert response.status_code == 200
    assert set(status) == {
        "needs_onboarding", "version", "now", "timezone", "indoor", "outdoor", "today",
        "target_f", "decision", "windows_state", "timeline", "forecast", "problems", "location",
    }
    assert status["needs_onboarding"] is False
    assert status["version"] == __version__
    assert status["now"] == "2024-06-15T20:00:00-06:00"
    assert status["timezone"] == "America/Denver"
    assert status["indoor"] == {
        "temperature_f": 71.0, "estimate_f": 71.0, "source": "ManualSource", "updated_at": None,
    }
    assert status["target_f"] == 65.0
    assert status["outdoor"] == {
        "ts": "2024-06-15T20:00:00-06:00", "temp_f": 62.0, "dew_point_f": None,
        "wind_mph": 5.0, "gust_mph": 8.0, "wind_dir_deg": 270.0, "rain_pct": 0.0,
        "aqi": None, "aqi_source": None, "aqi_category": None,
    }
    assert status["today"] == {
        "weekday": "sat", "target_f": 65.0, "leave_at": None, "home_all_day": True,
    }
    assert status["windows_state"] == {
        "last_action": None, "since": None, "opens_at": None, "open_windows": [],
    }
    assert status["problems"] == []
    assert status["location"] == {"address": None, "latitude": 39.74, "longitude": -104.99}


def test_status_decision_carries_everything_the_dashboard_shows(make_app):
    client, _ = make_app()

    decision = client.get("/api/status").json()["decision"]

    assert set(decision) == {
        "action", "cause", "title", "reason", "body", "windows",
        "open_at", "close_at", "warnings", "expected_indoor_f",
    }
    assert (decision["action"], decision["cause"]) == ("open", "cooling")
    assert decision["title"] == "Open the windows"
    assert decision["windows"] == [{"id": "bedroom", "name": "Bedroom"}]
    assert decision["open_at"] == "2024-06-15T20:00:00-06:00"
    assert decision["close_at"] == "2024-06-16T06:00:00-06:00"
    assert decision["warnings"] == []
    assert decision["body"] == decision["reason"]
    assert "62.0°F" in decision["reason"]
    # Ten hours of 62°F air through the windows.
    assert decision["expected_indoor_f"] == pytest.approx(62.0, abs=0.1)


def test_status_forecast_and_timeline_cover_the_next_day(make_app):
    client, _ = make_app()

    status = client.get("/api/status").json()

    assert len(status["forecast"]) == len(status["timeline"]) == 24
    assert set(status["forecast"][0]) == {
        "ts", "temp_f", "dew_point_f", "wind_mph", "gust_mph", "wind_dir_deg", "rain_pct", "aqi",
    }
    assert status["forecast"][1]["ts"] == "2024-06-15T21:00:00-06:00"
    assert status["timeline"][0] == {
        "ts": "2024-06-15T20:00:00-06:00", "outdoor_f": 62.0, "indoor_f": 71.0, "windows_open": True,
    }
    # With the windows open the house heads for the outdoor temperature.
    indoor = [point["indoor_f"] for point in status["timeline"]]
    assert indoor == sorted(indoor, reverse=True)
    assert indoor[-1] == pytest.approx(62.0, abs=0.1)


def test_status_today_shows_a_working_day_with_its_leave_time(make_app, clock):
    clock.set(MONDAY_EVENING)
    client, _ = make_app(make_config(schedule=commuter_week(target_f=68.0, leave_at="07:30")))

    assert client.get("/api/status").json()["today"] == {
        "weekday": "mon", "target_f": 68.0, "leave_at": "07:30", "home_all_day": False,
    }


def test_status_shows_the_manually_entered_indoor_temperature(make_app):
    client, _ = make_app()
    client.post("/api/indoor-temp", json={"temperature_f": 76.5})

    assert client.get("/api/status").json()["indoor"] == {
        "temperature_f": 76.5, "estimate_f": 76.5, "source": "ManualSource",
        "updated_at": "2024-06-15T20:00:00-06:00",
    }


def test_status_shows_what_the_user_was_last_told(make_app):
    client, rt = make_app()
    run_once(rt, notifier=RecordingNotifier())

    status = client.get("/api/status").json()

    assert status["windows_state"] == {
        "last_action": "open", "since": "2024-06-15T20:00:00-06:00", "opens_at": None,
        "open_windows": ["bedroom"],
    }


def test_status_close_for_one_window_names_it(make_app, state_path, clock):
    cfg = make_config(
        windows=[
            Window(id="bedroom", name="Bedroom"),
            Window(id="bath", name="Bathroom", exposure=Exposure.TILED),
        ],
        warnings=WarningPrefs(warn_on_rain=True),
    )
    write_state(state_path, {"last_action": "open", "open_windows": ["bedroom", "bath"]})
    rainy = ScriptedWeather(steady_hours(clock.now, 62.0, rain_chance_pct=80.0))
    client, _ = make_app(cfg, weather=rainy)

    decision = client.get("/api/status").json()["decision"]

    assert (decision["action"], decision["cause"]) == ("close", "rain")
    assert decision["title"] == "Close: Bedroom"
    assert decision["windows"] == [{"id": "bedroom", "name": "Bedroom"}]


def test_status_with_the_weather_service_down(make_app):
    client, _ = make_app(
        weather=weather_down("Could not reach the National Weather Service: timed out")
    )

    response = client.get("/api/status")
    status = response.json()

    assert response.status_code == 200
    assert status["outdoor"] is None
    assert status["forecast"] == []
    assert status["timeline"] == []
    assert status["problems"] == [{
        "source": "weather",
        "message": "Could not reach the National Weather Service: timed out",
    }]
    assert (status["decision"]["action"], status["decision"]["cause"]) == ("wait_until", "no_forecast")
    assert status["decision"]["title"] == "Keep the windows closed"
    assert status["indoor"]["temperature_f"] == 71.0
    assert status["timezone"] == "America/Denver"


def test_status_shows_air_quality_and_where_it_came_from(make_app):
    client, _ = make_app(make_config(gating=GatingConfig(max_aqi=100)), aqi=StubAqi(42))

    status = client.get("/api/status").json()

    outdoor = status["outdoor"]
    assert (outdoor["aqi"], outdoor["aqi_source"], outdoor["aqi_category"]) == (42, "stub", "good")
    assert {hour["aqi"] for hour in status["forecast"]} == {42}
    assert status["decision"]["action"] == "open"


def test_status_in_wildfire_smoke_says_close(make_app):
    client, _ = make_app(make_config(gating=GatingConfig(max_aqi=100)), aqi=StubAqi(180))

    status = client.get("/api/status").json()

    assert status["outdoor"]["aqi_category"] == "unhealthy"
    assert (status["decision"]["action"], status["decision"]["cause"]) == ("close", "air_quality")
    assert "180" in status["decision"]["reason"]


def test_status_with_air_quality_unavailable_still_recommends(make_app):
    client, _ = make_app(
        make_config(gating=GatingConfig(max_aqi=100)),
        aqi=StubAqi(error="AirNow did not respond"),
    )

    status = client.get("/api/status").json()

    assert status["problems"] == [{"source": "air_quality", "message": "AirNow did not respond"}]
    outdoor = status["outdoor"]
    assert (outdoor["aqi"], outdoor["aqi_source"], outdoor["aqi_category"]) == (None, None, None)
    assert status["decision"]["action"] == "open"


def test_looking_at_the_app_changes_nothing_on_disk(make_app, state_path, config_path):
    client, rt = make_app()
    before = config_path.read_bytes()

    for path in ("/api/session", "/api/status", "/api/preferences", "/api/presets",
                 "/api/history", "/api/savings", "/api/state", "/api/forecast", "/api/schedule"):
        assert client.get(path).status_code == 200, path

    assert not state_path.exists()
    assert not rt.data_log_path.exists()
    assert config_path.read_bytes() == before


# ---- preferences: reading ---------------------------------------------------------------------------


def test_preferences_document(make_app):
    client, _ = make_app()

    assert client.get("/api/preferences").json() == {
        "location": {
            "address": None, "latitude": 39.74, "longitude": -104.99, "timezone": "America/Denver",
        },
        "preset": "custom",
        "schedule": {
            day: {"target_f": 65.0, "leave_at": None, "home_all_day": True} for day in WEEKDAY_KEYS
        },
        "comfort_floor": {"min_indoor_f": 60.0},
        "prefs": {
            "hysteresis_f": 2.5, "min_tolerable_outdoor_f": 50.0,
            "quiet_hours_start": "22:30", "quiet_hours_end": "06:00",
        },
        "warnings": {
            "warn_on_rain": False, "max_rain_chance_pct": 20.0,
            "warn_on_gusts": False, "max_gust_mph": 18.0, "bad_wind_sector_deg": None,
        },
        "gating": {
            "max_dew_point_f": None, "max_aqi": None, "aqi_provider": "auto",
            "airnow_key_set": False, "purpleair_key_set": False,
        },
        "windows": [{
            "id": "bedroom", "name": "Bedroom", "exposure": "exposed",
            "security": "secure", "on_bad_wind_sector": False,
        }],
        "indoor": {"source": "manual", "temperature_f": None, "updated_at": None, "default_f": 71.0},
        "notifications": {
            "services": ["console"],
            "available": ["web_push", "ntfy", "pushover", "email", "console"],
            "ntfy_topic": None,
            "ntfy_server": "https://ntfy.sh",
            "pushover_configured": False,
            "email": {
                "to_addr": None, "from_addr": None, "smtp_host": None, "smtp_port": 587,
                "username": None, "starttls": True, "password_set": False,
            },
            "web_push": {"public_key": None, "subscriptions": 0},
        },
        "onboarded": True,
        "can_save": True,
    }


def test_preferences_show_a_commuter_schedule_and_a_wind_sector(make_app):
    cfg = make_config(
        schedule=commuter_week(target_f=68.0, leave_at="07:45"),
        warnings=WarningPrefs(bad_wind_sector_deg=(350.0, 10.0)),
    )
    client, _ = make_app(cfg)

    doc = client.get("/api/preferences").json()

    assert doc["schedule"]["wed"] == {"target_f": 68.0, "leave_at": "07:45", "home_all_day": False}
    assert doc["schedule"]["sun"] == {"target_f": 68.0, "leave_at": None, "home_all_day": True}
    assert doc["warnings"]["bad_wind_sector_deg"] == [350.0, 10.0]


def test_preferences_name_the_preset_the_numbers_match(make_app):
    client, _ = make_app()
    put(client, {"preset": "energy_saver"})
    assert client.get("/api/preferences").json()["preset"] == "energy_saver"


def test_preferences_show_the_indoor_reading_and_subscription_count(make_app):
    client, _ = make_app()
    client.post("/api/indoor-temp", json={"temperature_f": 74.5})
    client.post("/api/push/subscribe", json=BROWSER)

    doc = client.get("/api/preferences").json()

    assert doc["indoor"] == {
        "source": "manual", "temperature_f": 74.5,
        "updated_at": "2024-06-15T20:00:00-06:00", "default_f": 71.0,
    }
    assert doc["notifications"]["web_push"]["subscriptions"] == 1


def test_preferences_show_the_time_zone_the_weather_service_reported(make_app, state_path):
    write_state(state_path, {"nws_cache": {
        "point": "39.7400,-104.9900",
        "metadata": {"forecast_hourly": HOURLY_URL, "grid_data": GRID_URL, "timezone": "America/Denver"},
    }})
    client, _ = make_app(make_config(location=Location(latitude=39.74, longitude=-104.99)))

    assert client.get("/api/preferences").json()["location"]["timezone"] == "America/Denver"


def test_preferences_without_a_config_file_say_they_cannot_be_saved(make_app):
    client, _ = make_app(on_disk=False)
    assert client.get("/api/preferences").json()["can_save"] is False


SECRETS = {
    "airnow": "airnow-key-do-not-show",
    "purpleair": "purpleair-key-do-not-show",
    "pushover_user": "pushover-user-do-not-show",
    "pushover_token": "pushover-token-do-not-show",
    "smtp": "smtp-password-do-not-show",
}


def config_with_secrets() -> tuple[AppConfig, str]:
    public, private = generate_vapid_keys()
    cfg = make_config(
        gating=GatingConfig(
            max_aqi=100, airnow_api_key=SECRETS["airnow"], purpleair_api_key=SECRETS["purpleair"]
        ),
        notifications=NotificationConfig(
            services=["ntfy", "pushover", "email", "web_push"],
            ntfy_topic="my-windows",
            pushover_user_key=SECRETS["pushover_user"],
            pushover_app_token=SECRETS["pushover_token"],
            email=EmailConfig(
                smtp_host="smtp.example.com", username="breezebot", password=SECRETS["smtp"],
                from_addr="breezebot@example.com", to_addr="owner@example.com",
            ),
            web_push=WebPushConfig(vapid_public_key=public, vapid_private_key=private),
        ),
    )
    return cfg, private


def test_secrets_are_never_sent_to_the_browser(make_app):
    cfg, vapid_private = config_with_secrets()
    client, _ = make_app(cfg)
    hidden = [*SECRETS.values(), vapid_private]

    responses = [
        client.get("/api/preferences"),
        client.get("/api/status"),
        client.get("/api/session"),
        client.get("/api/state"),
        client.get("/api/push/public-key"),
        put(client, {}),
        put(client, {"prefs": {"hysteresis_f": 3.0}}),
    ]

    for response in responses:
        assert response.status_code == 200
        for secret in hidden:
            assert secret not in response.text


def test_preferences_only_say_whether_each_secret_is_set(make_app):
    cfg, _ = config_with_secrets()
    client, _ = make_app(cfg)

    doc = client.get("/api/preferences").json()

    assert doc["gating"]["airnow_key_set"] is True
    assert doc["gating"]["purpleair_key_set"] is True
    assert doc["notifications"]["pushover_configured"] is True
    assert doc["notifications"]["email"]["password_set"] is True
    assert doc["notifications"]["email"]["username"] == "breezebot"
    assert doc["notifications"]["web_push"]["public_key"] == cfg.notifications.web_push.vapid_public_key


def test_sending_the_whole_document_back_keeps_every_setting_and_secret(make_app, config_path):
    cfg, _ = config_with_secrets()
    client, _ = make_app(cfg)
    before = load_config(config_path)
    doc = client.get("/api/preferences").json()

    response = put(client, doc)

    assert response.status_code == 200
    assert response.json() == doc
    # The only thing written is the preset name the document already showed.
    assert load_config(config_path) == before.model_copy(update={"preset": "custom"})


def test_config_edited_on_disk_shows_up_without_a_restart(make_app, config_path):
    client, _ = make_app()

    save_config(config_path, make_config(prefs=Prefs(hysteresis_f=4.0)))
    stamp = config_path.stat().st_mtime_ns + 5_000_000_000
    os.utime(config_path, ns=(stamp, stamp))

    assert client.get("/api/preferences").json()["prefs"]["hysteresis_f"] == 4.0


# ---- preferences: writing ---------------------------------------------------------------------------


def test_put_changes_only_the_keys_that_were_sent(make_app, config_path):
    client, _ = make_app()
    before = client.get("/api/preferences").json()

    response = put(client, {"prefs": {"hysteresis_f": 3.5}})

    expected = {**before, "prefs": {**before["prefs"], "hysteresis_f": 3.5}}
    assert response.status_code == 200
    assert response.json() == expected
    assert client.get("/api/preferences").json() == expected
    on_disk = load_config(config_path)
    assert on_disk.prefs.hysteresis_f == 3.5
    assert on_disk.prefs.min_tolerable_outdoor_f == 50.0


def test_put_is_seen_by_another_process_reading_the_same_config(make_app, config_path):
    client, _ = make_app()
    daemon_side = ConfigStore.from_path(config_path)

    put(client, {"comfort_floor": {"min_indoor_f": 63.0}})
    stamp = config_path.stat().st_mtime_ns + 5_000_000_000
    os.utime(config_path, ns=(stamp, stamp))

    assert daemon_side.get().comfort_floor.min_indoor_f == 63.0


def test_put_one_day_of_the_schedule_leaves_the_rest_alone(make_app):
    client, _ = make_app(make_config(schedule=commuter_week(target_f=65.0, leave_at="07:30")))

    schedule = put(client, {"schedule": {"mon": {"target_f": 68.0}}}).json()["schedule"]

    assert schedule["mon"] == {"target_f": 68.0, "leave_at": "07:30", "home_all_day": False}
    assert schedule["tue"] == {"target_f": 65.0, "leave_at": "07:30", "home_all_day": False}


def test_put_a_new_leave_time(make_app, config_path):
    client, _ = make_app(make_config(schedule=commuter_week()))

    schedule = put(client, {"schedule": {"fri": {"leave_at": "09:15"}}}).json()["schedule"]

    assert schedule["fri"]["leave_at"] == "09:15"
    assert load_config(config_path).schedule.fri.leave_at.strftime("%H:%M") == "09:15"


def test_put_home_all_day_drops_the_leave_time(make_app):
    client, _ = make_app(make_config(schedule=commuter_week()))

    schedule = put(client, {"schedule": {"wed": {"home_all_day": True}}}).json()["schedule"]

    assert schedule["wed"] == {"target_f": 65.0, "leave_at": None, "home_all_day": True}


def test_put_quiet_hours_and_warnings(make_app):
    client, _ = make_app()

    doc = put(client, {
        "prefs": {"quiet_hours_start": "21:00", "quiet_hours_end": "07:30"},
        "warnings": {"warn_on_rain": True, "bad_wind_sector_deg": [350, 10]},
    }).json()

    assert (doc["prefs"]["quiet_hours_start"], doc["prefs"]["quiet_hours_end"]) == ("21:00", "07:30")
    assert doc["prefs"]["hysteresis_f"] == 2.5
    assert doc["warnings"] == {
        "warn_on_rain": True, "max_rain_chance_pct": 20.0,
        "warn_on_gusts": False, "max_gust_mph": 18.0, "bad_wind_sector_deg": [350.0, 10.0],
    }


def test_put_windows_replaces_the_list(make_app, config_path):
    client, _ = make_app()

    doc = put(client, {"windows": [
        {"id": "office", "name": "Office", "security": "unsecure"},
        {"id": "bath", "name": "Bathroom", "exposure": "tiled"},
    ]}).json()

    assert doc["windows"] == [
        {"id": "office", "name": "Office", "exposure": "exposed",
         "security": "unsecure", "on_bad_wind_sector": False},
        {"id": "bath", "name": "Bathroom", "exposure": "tiled",
         "security": "secure", "on_bad_wind_sector": False},
    ]
    assert [w.id for w in load_config(config_path).windows] == ["office", "bath"]


def test_put_takes_effect_on_the_very_next_status(make_app):
    client, _ = make_app()
    assert client.get("/api/status").json()["decision"]["action"] == "open"

    put(client, {"prefs": {"min_tolerable_outdoor_f": 64.0}})

    assert client.get("/api/status").json()["decision"]["cause"] == "too_cold"


# presets


def test_put_a_preset_sets_its_numbers_and_keeps_the_routine(make_app, config_path):
    client, _ = make_app(make_config(schedule=commuter_week(target_f=70.0, leave_at="07:30")))

    doc = put(client, {"preset": "cool_sleeper"}).json()

    assert doc["preset"] == "cool_sleeper"
    assert {day["target_f"] for day in doc["schedule"].values()} == {65.0}
    assert doc["schedule"]["mon"]["leave_at"] == "07:30"
    assert doc["comfort_floor"] == {"min_indoor_f": 62.0}
    assert doc["prefs"]["min_tolerable_outdoor_f"] == 48.0
    assert doc["prefs"]["quiet_hours_start"] == "22:30"
    assert load_config(config_path).preset == "cool_sleeper"


def test_editing_a_preset_number_by_hand_makes_it_custom(make_app, config_path):
    client, _ = make_app()
    put(client, {"preset": "cool_sleeper"})

    doc = put(client, {"schedule": {"sat": {"target_f": 67.0}}}).json()

    assert doc["preset"] == "custom"
    assert load_config(config_path).preset == "custom"


def test_editing_the_numbers_to_another_presets_values_names_that_preset(make_app):
    client, _ = make_app()
    put(client, {"preset": "cool_sleeper"})

    doc = put(client, {
        "schedule": {day: {"target_f": 68.0} for day in WEEKDAY_KEYS},
        "comfort_floor": {"min_indoor_f": 64.0},
        "prefs": {"min_tolerable_outdoor_f": 50.0},
    }).json()

    assert doc["preset"] == "energy_saver"


def test_editing_something_a_preset_does_not_cover_keeps_the_preset(make_app):
    client, _ = make_app()
    put(client, {"preset": "comfort_first"})

    doc = put(client, {
        "warnings": {"warn_on_rain": True},
        "schedule": {"mon": {"leave_at": "08:00"}},
        "prefs": {"quiet_hours_end": "07:00"},
    }).json()

    assert doc["preset"] == "comfort_first"


def test_put_the_custom_preset_changes_no_numbers(make_app):
    client, _ = make_app()
    before = client.get("/api/preferences").json()

    doc = put(client, {"preset": "custom"}).json()

    assert doc == before


# location


def test_put_a_new_address_replaces_the_old_place_outright(make_app, config_path):
    cfg = make_config(location=Location(
        address="1 Main St, Denver CO", latitude=39.74, longitude=-104.99, timezone="America/Denver",
    ))
    client, _ = make_app(cfg)

    doc = put(client, {"location": {"address": "400 Broad St, Seattle WA"}}).json()

    assert doc["location"] == {
        "address": "400 Broad St, Seattle WA", "latitude": None, "longitude": None, "timezone": None,
    }
    assert load_config(config_path).location == Location(address="400 Broad St, Seattle WA")


def test_put_new_coordinates_drops_the_old_address_and_time_zone(make_app, config_path):
    cfg = make_config(location=Location(
        address="1 Main St, Denver CO", latitude=39.74, longitude=-104.99, timezone="America/Denver",
    ))
    client, _ = make_app(cfg)

    doc = put(client, {"location": {"latitude": 47.61, "longitude": -122.33}}).json()

    assert doc["location"] == {
        "address": None, "latitude": 47.61, "longitude": -122.33, "timezone": None,
    }
    assert load_config(config_path).location == Location(latitude=47.61, longitude=-122.33)


def test_put_a_new_place_forgets_what_was_remembered_about_the_old_one(make_app, state_path):
    """The old address's coordinates and the old gridpoint's time zone were
    cached in state; neither may be shown for, or used at, the new place."""
    write_state(state_path, {
        "location_cache": {"address": "1 Main St, Denver CO", "latitude": 39.74, "longitude": -104.99},
        "nws_cache": {
            "point": "39.7400,-104.9900",
            "metadata": {"forecast_hourly": HOURLY_URL, "grid_data": GRID_URL, "timezone": "America/Denver"},
        },
        "aqi_cache": {"39.74,-104.99": {"fetched_at": 0, "error": "old"}},
        "indoor_temp_f": 70.0,
    })
    client, _ = make_app(make_config(location=Location(address="1 Main St, Denver CO")))
    assert client.get("/api/preferences").json()["location"]["timezone"] == "America/Denver"

    doc = put(client, {"location": {"latitude": 47.61, "longitude": -122.33}}).json()

    assert doc["location"]["timezone"] is None
    assert client.get("/api/preferences").json()["location"]["timezone"] is None
    state = read_state(state_path)
    assert "location_cache" not in state
    assert "nws_cache" not in state
    assert "aqi_cache" not in state
    assert state["indoor_temp_f"] == 70.0


def test_moving_house_ends_up_on_the_new_places_forecast_and_clock(
    fake_http, state_path, config_path
):
    """The same move, with the real weather client behind the API."""
    nws = FakeNws(night_from(FAR_EVENING), time_zone="America/Denver")
    fake_http.handler = nws
    save_config(config_path, make_config(location=Location(latitude=39.74, longitude=-104.99)))
    rt = Runtime(ConfigStore.from_path(config_path), state_path, clock=Clock(FAR_EVENING))
    client = TestClient(create_app(rt))
    assert client.get("/api/status").json()["timezone"] == "America/Denver"
    assert client.get("/api/preferences").json()["location"]["timezone"] == "America/Denver"

    nws.points_props["timeZone"] = "America/Los_Angeles"
    moved = put(client, {"location": {"latitude": 47.61, "longitude": -122.33}}).json()
    status = client.get("/api/status").json()

    assert moved["location"]["timezone"] is None        # Not known yet, and not Denver's.
    assert nws.requests[-2].url.path == "/points/47.61,-122.33"
    assert status["timezone"] == "America/Los_Angeles"
    assert status["forecast"][0]["ts"].endswith("-07:00")
    assert client.get("/api/preferences").json()["location"]["timezone"] == "America/Los_Angeles"


def test_put_a_place_with_its_time_zone_as_the_setup_screen_does(make_app, config_path):
    client, _ = make_app(make_config(location=None))

    doc = put(client, {"location": {
        "address": "1 MAIN ST, DENVER, CO, 80202", "latitude": 39.74, "longitude": -104.99,
        "timezone": "America/Denver",
    }}).json()

    assert doc["location"] == {
        "address": "1 MAIN ST, DENVER, CO, 80202", "latitude": 39.74, "longitude": -104.99,
        "timezone": "America/Denver",
    }
    assert doc["onboarded"] is True
    assert load_config(config_path).location.timezone == "America/Denver"


def test_put_only_a_time_zone_keeps_the_place(make_app):
    client, _ = make_app()

    doc = put(client, {"location": {"timezone": "America/Phoenix"}}).json()

    assert doc["location"] == {
        "address": None, "latitude": 39.74, "longitude": -104.99, "timezone": "America/Phoenix",
    }


# air quality


def test_put_an_air_quality_limit_and_key(make_app, config_path):
    client, _ = make_app()

    response = put(client, {"gating": {
        "max_aqi": 100, "aqi_provider": "airnow", "airnow_api_key": "a-freshly-typed-key",
    }})

    assert response.json()["gating"] == {
        "max_dew_point_f": None, "max_aqi": 100.0, "aqi_provider": "airnow",
        "airnow_key_set": True, "purpleair_key_set": False,
    }
    assert "a-freshly-typed-key" not in response.text
    assert load_config(config_path).gating.airnow_api_key == "a-freshly-typed-key"


def test_put_can_switch_a_gate_off_again(make_app, config_path):
    client, _ = make_app(make_config(gating=GatingConfig(max_aqi=100, max_dew_point_f=62)))

    doc = put(client, {"gating": {"max_aqi": None}}).json()

    assert (doc["gating"]["max_aqi"], doc["gating"]["max_dew_point_f"]) == (None, 62.0)
    assert load_config(config_path).gating.max_aqi is None


# notifications


def test_choosing_web_push_creates_the_keys_it_needs(make_app, config_path):
    from py_vapid import Vapid

    client, _ = make_app()
    assert client.get("/api/push/public-key").status_code == 404

    response = put(client, {"notifications": {"services": ["web_push"]}})

    doc = response.json()
    public_key = doc["notifications"]["web_push"]["public_key"]
    saved = load_config(config_path).notifications
    assert doc["notifications"]["services"] == ["web_push"]
    assert public_key and public_key == saved.web_push.vapid_public_key
    assert saved.web_push.vapid_private_key not in response.text
    assert client.get("/api/push/public-key").json() == {"public_key": public_key}
    # A pair that really signs: the private key loads, and matches the public one.
    assert Vapid.from_string(saved.web_push.vapid_private_key).public_key is not None


def test_existing_web_push_keys_are_kept_so_subscriptions_stay_valid(make_app, config_path):
    client, _ = make_app()
    put(client, {"notifications": {"services": ["web_push"]}})
    first = load_config(config_path).notifications.web_push

    put(client, {"notifications": {"services": ["console"]}})
    put(client, {"notifications": {"services": ["web_push", "console"]}})

    assert load_config(config_path).notifications.web_push == first


def test_put_an_ntfy_topic_and_switch_to_it(make_app, config_path):
    client, _ = make_app()

    doc = put(client, {"notifications": {"services": ["ntfy"], "ntfy_topic": "my-windows"}}).json()

    assert doc["notifications"]["services"] == ["ntfy"]
    assert doc["notifications"]["ntfy_topic"] == "my-windows"
    assert doc["notifications"]["ntfy_server"] == "https://ntfy.sh"
    assert load_config(config_path).notifications.ntfy_topic == "my-windows"


def test_put_email_settings_with_a_password(make_app, config_path):
    client, _ = make_app()

    response = put(client, {"notifications": {
        "services": ["email"],
        "email": {
            "smtp_host": "smtp.example.com", "username": "breezebot", "password": "typed-once",
            "from_addr": "breezebot@example.com", "to_addr": "owner@example.com",
        },
    }})

    assert response.json()["notifications"]["email"] == {
        "to_addr": "owner@example.com", "from_addr": "breezebot@example.com",
        "smtp_host": "smtp.example.com", "smtp_port": 587, "username": "breezebot",
        "starttls": True, "password_set": True,
    }
    assert "typed-once" not in response.text
    assert load_config(config_path).notifications.email.password == "typed-once"


@pytest.mark.parametrize("blank", ["", None])
def test_saving_the_email_form_with_the_password_left_blank_keeps_it(make_app, config_path, blank):
    cfg, _ = config_with_secrets()
    client, _ = make_app(cfg)

    doc = put(client, {"notifications": {"email": {"to_addr": "someone@example.com", "password": blank}}}).json()

    assert doc["notifications"]["email"]["to_addr"] == "someone@example.com"
    assert doc["notifications"]["email"]["password_set"] is True
    assert load_config(config_path).notifications.email.password == SECRETS["smtp"]


def test_put_pushover_keys(make_app, config_path):
    client, _ = make_app()

    response = put(client, {"notifications": {
        "services": ["pushover"], "pushover_user_key": "user-key", "pushover_app_token": "app-token",
    }})

    assert response.json()["notifications"]["pushover_configured"] is True
    assert "app-token" not in response.text
    assert load_config(config_path).notifications.pushover_app_token == "app-token"


# onboarding flag


def test_onboarded_flag_is_remembered(make_app, state_path):
    client, _ = make_app(make_config(location=None))
    assert client.get("/api/preferences").json()["onboarded"] is False

    assert put(client, {"onboarded": True}).json()["onboarded"] is True

    assert read_state(state_path)["onboarded"] is True
    assert client.get("/api/preferences").json()["onboarded"] is True


def test_onboarded_flag_needs_no_config_file(make_app):
    client, _ = make_app(make_config(location=None), on_disk=False)
    response = put(client, {"onboarded": True})
    assert response.status_code == 200
    assert response.json()["onboarded"] is True


# rejected changes


@pytest.mark.parametrize(
    "body, mentions",
    [
        ({"comfort_floor": {"min_indoor_f": 500}}, "min_indoor_f"),
        ({"schedule": {"mon": {"target_f": 12}}}, "target_f"),
        ({"schedule": {"funday": {"target_f": 70}}}, "unknown day 'funday'"),
        ({"schedule": {"mon": {"leave_at": "half past seven"}}}, "leave_at"),
        ({"preset": "arctic"}, "unknown preset 'arctic'"),
        ({"prefs": {"hysteresis_f": -1}}, "hysteresis_f"),
        ({"prefs": {"quiet_hours_start": "25:99"}}, "quiet_hours_start"),
        ({"warnings": {"bad_wind_sector_deg": [10, 400]}}, "bad_wind_sector_deg"),
        ({"gating": {"max_aqi": 900}}, "max_aqi"),
        ({"gating": {"aqi_provider": "a-guess"}}, "aqi_provider"),
        ({"location": {"timezone": "Mars/Olympus_Mons"}}, "Mars/Olympus_Mons"),
        ({"location": {"latitude": 39.74}}, "location requires"),
        ({"location": {"latitude": 139.74, "longitude": -104.99}}, "latitude"),
        ({"windows": [{"id": "a", "name": "A"}, {"id": "a", "name": "Also A"}]}, "window ids must be unique"),
        ({"windows": [{"name": "No id"}]}, "id"),
        ({"notifications": {"services": ["ntfy"]}}, "ntfy_topic"),
        ({"notifications": {"ntfy_topic": "my windows"}}, "ntfy_topic"),
        ({"notifications": {"ntfy_topic": "w" * 65}}, "ntfy_topic"),
        ({"notifications": {"ntfy_topic": 5}}, "ntfy_topic"),
        ({"notifications": {"services": ["pushover"]}}, "pushover"),
        ({"notifications": {"services": ["email"], "email": {"smtp_host": "smtp.example.com"}}}, "email"),
        ({"notifications": {"services": ["carrier_pigeon"]}}, "services"),
        # One bad section spoils the whole request, good sections included.
        ({"prefs": {"hysteresis_f": 3.0}, "comfort_floor": {"min_indoor_f": 500}}, "min_indoor_f"),
    ],
    ids=lambda value: None if isinstance(value, str) else "+".join(value),
)
def test_invalid_change_is_refused_with_a_readable_reason_and_nothing_is_saved(
    make_app, config_path, state_path, body, mentions
):
    client, rt = make_app()
    document = client.get("/api/preferences").json()
    on_disk = config_path.read_bytes()

    response = put(client, body)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, str), detail
    assert mentions in detail
    assert "\n" not in detail
    assert config_path.read_bytes() == on_disk
    assert client.get("/api/preferences").json() == document
    assert not state_path.exists()


def test_a_refused_change_does_not_mark_setup_as_done(make_app, state_path):
    client, _ = make_app(make_config(location=None))

    response = put(client, {"location": {"latitude": 39.74}, "onboarded": True})

    assert response.status_code == 422
    assert not read_state(state_path).get("onboarded")


@pytest.mark.parametrize("method, path, body, mentions", [
    ("POST", "/api/indoor-temp", {"temperature_f": 500}, "temperature_f"),
    ("POST", "/api/indoor-temp", {}, "temperature_f"),
    ("GET", "/api/history?days=0", None, "days"),
])
def test_every_refused_input_is_explained_in_one_sentence(make_app, method, path, body, mentions):
    client, _ = make_app()
    response = client.request(method, path, json=body)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, str) and detail.startswith(f"{mentions}: "), detail


@pytest.mark.parametrize("body", [{"schedule": ["mon"]}, {"windows": "all of them"}, {"prefs": 3}])
def test_a_body_of_the_wrong_shape_is_refused_and_nothing_is_saved(make_app, config_path, body):
    client, _ = make_app()
    on_disk = config_path.read_bytes()

    assert put(client, body).status_code == 422
    assert config_path.read_bytes() == on_disk


def test_without_a_config_file_settings_cannot_be_changed(make_app):
    client, rt = make_app(on_disk=False)

    response = put(client, {"prefs": {"hysteresis_f": 3.5}})

    assert response.status_code == 409
    assert response.json() == {"detail": "Server started without a config path; cannot persist."}
    assert rt.cfg.prefs.hysteresis_f == 2.5


# ---- presets ----------------------------------------------------------------------------------------


def test_presets_endpoint_lists_the_four_presets(make_app):
    client, _ = make_app()

    presets = client.get("/api/presets").json()["presets"]

    assert [p["key"] for p in presets] == ["comfort_first", "energy_saver", "cool_sleeper", "custom"]
    assert all(set(p) == {
        "key", "name", "tagline", "description",
        "target_f", "min_indoor_f", "min_tolerable_outdoor_f", "band_f",
    } for p in presets)
    comfort = presets[0]
    assert (comfort["target_f"], comfort["min_indoor_f"], comfort["min_tolerable_outdoor_f"]) == (
        72.0, 70.0, 55.0,
    )
    assert comfort["band_f"] == [70.0, 74.0]
    custom = presets[-1]
    assert [custom[k] for k in ("target_f", "min_indoor_f", "min_tolerable_outdoor_f", "band_f")] == [
        None, None, None, None,
    ]


def test_every_listed_preset_can_be_applied(make_app):
    client, _ = make_app()
    for preset in client.get("/api/presets").json()["presets"]:
        if preset["key"] == "custom":
            continue
        doc = put(client, {"preset": preset["key"]}).json()
        assert doc["preset"] == preset["key"]
        assert doc["schedule"]["mon"]["target_f"] == preset["target_f"]
        assert doc["comfort_floor"]["min_indoor_f"] == preset["min_indoor_f"]
        assert doc["prefs"]["min_tolerable_outdoor_f"] == preset["min_tolerable_outdoor_f"]


# ---- location lookup ----------------------------------------------------------------------------------


def test_location_lookup_finds_the_place_and_saves_nothing(make_app, fake_http, config_path, state_path):
    fake_http.handler = internet()
    client, _ = make_app(make_config(location=None))
    on_disk = config_path.read_bytes()

    response = client.post("/api/location/lookup", json={"address": "1 Main St, Denver CO"})

    assert response.status_code == 200
    assert response.json() == {
        "matched_address": "1 MAIN ST, DENVER, CO, 80202",
        "latitude": 39.74,
        "longitude": -104.99,
        "timezone": "America/Denver",
        "forecast_available": True,
        "detail": None,
    }
    assert fake_http.requests[0].url.params["address"] == "1 Main St, Denver CO"
    assert fake_http.requests[1].url.path == "/points/39.74,-104.99"
    assert config_path.read_bytes() == on_disk
    assert not state_path.exists()
    assert client.get("/api/session").json()["needs_onboarding"] is True


def test_location_lookup_for_an_address_nobody_knows(make_app, fake_http):
    fake_http.handler = internet(matches=[])
    client, _ = make_app()

    response = client.post("/api/location/lookup", json={"address": "nowhere in particular"})

    assert response.status_code == 422
    assert response.json() == {"detail": "No match for address: 'nowhere in particular'"}


def test_location_lookup_outside_the_forecast_area_still_answers(make_app, fake_http):
    fake_http.handler = internet(points_status=404)
    client, _ = make_app()

    response = client.post("/api/location/lookup", json={"address": "10 Downing St, London"})

    body = response.json()
    assert response.status_code == 200
    assert (body["forecast_available"], body["timezone"]) == (False, None)
    assert "only covers the United States" in body["detail"]
    assert body["latitude"] == 39.74


def test_location_lookup_when_the_geocoder_is_down(make_app, fake_http):
    fake_http.handler = lambda request: httpx.Response(503)
    client, _ = make_app()

    response = client.post("/api/location/lookup", json={"address": "1 Main St, Denver CO"})

    assert response.status_code == 422
    assert "Census Geocoder request failed" in response.json()["detail"]


def test_location_lookup_needs_an_address(make_app, fake_http):
    client, _ = make_app()
    assert client.post("/api/location/lookup", json={"address": "x"}).status_code == 422
    assert client.post("/api/location/lookup", json={}).status_code == 422
    assert fake_http.requests == []


def test_location_lookup_with_a_pinned_weather_provider_skips_the_coverage_check(
    state_path, clock, fake_http
):
    fake_http.handler = internet()
    app = create_app(make_config(), state_path, provider=ScriptedWeather(steady_hours(clock.now, 62.0)))

    body = TestClient(app).post("/api/location/lookup", json={"address": "1 Main St, Denver CO"}).json()

    assert (body["timezone"], body["forecast_available"], body["detail"]) == (None, True, None)
    assert [r.url.host for r in fake_http.requests] == ["geocoding.geo.census.gov"]


# ---- indoor temperature ---------------------------------------------------------------------------------


def test_indoor_temp_is_saved_with_the_time_it_was_entered(make_app, state_path):
    client, _ = make_app()

    response = client.post("/api/indoor-temp", json={"temperature_f": 74.5})

    assert response.json() == {"ok": True, "indoor_f": 74.5}
    state = read_state(state_path)
    assert state["indoor_temp_f"] == 74.5
    assert state["indoor_temp_time"] == "2024-06-15T20:00:00-06:00"


def test_indoor_temp_changes_the_recommendation(make_app):
    client, _ = make_app()
    assert client.get("/api/status").json()["decision"]["action"] == "open"

    client.post("/api/indoor-temp", json={"temperature_f": 60.0})

    decision = client.get("/api/status").json()["decision"]
    assert (decision["action"], decision["cause"]) == ("close", "comfort_floor")


@pytest.mark.parametrize("body", [{"temperature_f": 200}, {"temperature_f": -80}, {"temperature_f": "warm"}, {}])
def test_indoor_temp_that_makes_no_sense_is_refused(make_app, state_path, body):
    client, _ = make_app()
    assert client.post("/api/indoor-temp", json=body).status_code == 422
    assert not state_path.exists()


def test_indoor_temp_keeps_the_rest_of_the_state(make_app, state_path):
    client, _ = make_app()
    client.post("/api/push/subscribe", json=BROWSER)

    client.post("/api/indoor-temp", json={"temperature_f": 70.0})

    assert read_state(state_path)["push_subscriptions"] == [BROWSER]


# ---- history ----------------------------------------------------------------------------------------------


def a_night_of_polls(rt: Runtime, clock, weather: ScriptedWeather) -> None:
    """Saturday evening OPEN, three quiet polls, Sunday morning CLOSE."""
    notifier = RecordingNotifier()
    for at, outdoor_f in [
        (SATURDAY_EVENING, 62.0),
        (SATURDAY_EVENING + timedelta(minutes=15), 62.0),
        (SATURDAY_EVENING + timedelta(minutes=30), 61.0),
        (SUNDAY_MORNING, 80.0),
        (SUNDAY_MORNING + timedelta(minutes=15), 81.0),
    ]:
        clock.set(at)
        weather.hours = steady_hours(at, outdoor_f)
        run_once(rt, notifier=notifier)
    assert notifier.titles == ["Open the windows", "Close the windows"]


def test_history_is_empty_before_anything_has_happened(make_app):
    client, _ = make_app()
    assert client.get("/api/history").json() == {
        "days": 30,
        "events": [],
        "summary": {
            "days": 30, "open_notifications": 0, "close_notifications": 0,
            "nights_with_cooling": 0, "open_hours": 0.0,
        },
    }


def test_history_lists_each_change_newest_first_with_a_summary(make_app, clock):
    weather = ScriptedWeather()
    client, rt = make_app(weather=weather)
    a_night_of_polls(rt, clock, weather)

    history = client.get("/api/history").json()

    assert [(e["action"], e["cause"], e["notified"]) for e in history["events"]] == [
        ("close", "warmup", True),
        ("open", "cooling", True),
    ]
    assert history["events"][1] == {
        "ts": "2024-06-15T20:00:00-06:00",
        "action": "open",
        "cause": "cooling",
        "title": "Open the windows",
        "reason": history["events"][1]["reason"],
        "windows": ["bedroom"],
        "indoor_f": 71.0,
        "outdoor_f": 62.0,
        "notified": True,
    }
    assert "62.0°F" in history["events"][1]["reason"]
    assert history["summary"] == {
        "days": 30, "open_notifications": 1, "close_notifications": 1,
        "nights_with_cooling": 1, "open_hours": 13.0,
    }


def test_history_days_limits_how_far_back_it_looks(make_app, clock):
    weather = ScriptedWeather()
    client, rt = make_app(weather=weather)
    a_night_of_polls(rt, clock, weather)
    clock.set(SUNDAY_MORNING + timedelta(days=3))

    recent = client.get("/api/history", params={"days": 2}).json()
    wider = client.get("/api/history", params={"days": 7}).json()

    assert (recent["days"], recent["events"]) == (2, [])
    assert recent["summary"]["open_notifications"] == 0
    assert (wider["days"], len(wider["events"])) == (7, 2)
    assert wider["summary"]["days"] == 7


@pytest.mark.parametrize("days", [0, -5, 366, "all"])
def test_history_days_must_be_between_one_and_a_year(make_app, days):
    client, _ = make_app()
    assert client.get("/api/history", params={"days": days}).status_code == 422


@pytest.mark.parametrize("days", [1, 365])
def test_history_accepts_the_ends_of_the_range(make_app, days):
    client, _ = make_app()
    assert client.get("/api/history", params={"days": days}).json()["days"] == days


# ---- savings ------------------------------------------------------------------------------------------------


def observation(ts: datetime, action: str, *, indoor_f: float = 72.0, outdoor_f: float = 60.0) -> Observation:
    return Observation(
        ts=ts, indoor_f=indoor_f, outdoor_f=outdoor_f, wind_mph=5.0, rain_pct=0.0,
        action=action, windows_open=action == "open", hvac_active=False,
    )


def polls(*actions: str | None) -> list[Observation]:
    start = datetime(2024, 6, 10, 0, 0, tzinfo=DENVER)
    return [observation(start + timedelta(minutes=15 * i), a) for i, a in enumerate(actions)]  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "actions, expected",
    [
        ([], 0),
        (["close", "wait_until", "close"], 0),
        (["open"], 1),
        (["open"] * 36, 1),
        (["wait_until", "open", "open", "close", "close"], 1),
        (["open", "open", "close", "open", "wait_until", "open"], 3),
        (["open", None, "open"], 2),
    ],
    ids=["no polls", "never open", "one poll", "one long night", "one night", "three openings", "gap in the log"],
)
def test_open_events_are_counted_once_however_many_polls_they_span(actions, expected):
    assert count_open_events(polls(*actions)) == expected


def test_savings_with_no_data_log_yet(make_app):
    client, _ = make_app()
    assert client.get("/api/savings").json() == {"model": None, "reason": "no data yet"}


def test_savings_with_a_few_polls_says_how_far_along_it_is(make_app, clock):
    weather = ScriptedWeather()
    client, rt = make_app(weather=weather)
    a_night_of_polls(rt, clock, weather)

    assert client.get("/api/savings").json() == {
        "model": None, "samples": 5, "open_events_counted": 1, "reason": "insufficient data",
    }


def test_savings_count_nights_not_polls(make_app):
    """Three nights with the windows open is 108 "open" rows in the log, but
    three nights' worth of air conditioning avoided, not 108."""
    client, rt = make_app()
    conn = connect(rt.data_log_path)
    start = datetime(2024, 6, 10, 12, 0, tzinfo=DENVER)     # Noon, so three whole nights follow.
    indoor = 74.0
    for i in range(3 * 96):
        ts = start + timedelta(minutes=15 * i)
        night = ts.hour >= 21 or ts.hour < 6
        outdoor = 58.0 if night else 82.0
        indoor += (0.15 if night else 0.02) * (outdoor - indoor)
        log_observation(conn, observation(ts, "open" if night else "close", indoor_f=indoor, outdoor_f=outdoor))
    conn.close()

    savings = client.get("/api/savings").json()

    assert savings["open_events_counted"] == 3
    assert savings["kwh_saved"] == pytest.approx(3 * 6.0 * 3.5)
    assert savings["dollars_saved"] == pytest.approx(3 * 6.0 * 3.5 * 0.17)
    assert set(savings["model"]) == {
        "alpha_ventilation", "beta_solar", "gamma_hvac", "r_squared", "sample_count", "duration_hours",
    }
    assert savings["model"]["sample_count"] == 3 * 96 - 1
    assert savings["model"]["duration_hours"] == pytest.approx(71.75)


# ---- push subscriptions ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "subscribe, unsubscribe, public_key",
    [
        ("/api/push/subscribe", "/api/push/unsubscribe", "/api/push/public-key"),
        ("/api/subscribe", "/api/unsubscribe", "/api/vapid-public"),
    ],
    ids=["current paths", "paths from the first app"],
)
def test_browser_subscription_round_trip(make_app, state_path, subscribe, unsubscribe, public_key):
    cfg, _ = config_with_secrets()
    client, _ = make_app(cfg)
    laptop = {"endpoint": "https://push.example.com/send/laptop", "keys": {"p256dh": "k", "auth": "a"}}

    assert client.get(public_key).json() == {
        "public_key": cfg.notifications.web_push.vapid_public_key
    }
    assert client.post(subscribe, json=BROWSER).json() == {"ok": True, "added": True, "total": 1}
    assert client.post(subscribe, json=BROWSER).json() == {"ok": True, "added": False, "total": 1}
    assert client.post(subscribe, json=laptop).json() == {"ok": True, "added": True, "total": 2}
    assert read_state(state_path)["push_subscriptions"] == [BROWSER, laptop]

    assert client.post(unsubscribe, json={"endpoint": BROWSER["endpoint"]}).json() == {
        "ok": True, "removed": True,
    }
    assert client.post(unsubscribe, json={"endpoint": BROWSER["endpoint"]}).json() == {
        "ok": True, "removed": False,
    }
    assert read_state(state_path)["push_subscriptions"] == [laptop]


@pytest.mark.parametrize("path", ["/api/push/public-key", "/api/vapid-public"])
def test_public_key_is_404_until_web_push_is_set_up(make_app, path):
    client, _ = make_app()
    response = client.get(path)
    assert response.status_code == 404
    assert response.json() == {"detail": "web push not configured"}


def test_subscription_keeps_the_expiry_a_browser_sends(make_app, state_path):
    client, _ = make_app()
    client.post("/api/push/subscribe", json={**BROWSER, "expirationTime": 1_750_000_000_000})
    assert read_state(state_path)["push_subscriptions"][0]["expirationTime"] == 1_750_000_000_000


def test_resubscribing_with_new_keys_replaces_the_old_ones(make_app, state_path):
    client, _ = make_app()
    client.post("/api/push/subscribe", json=BROWSER)
    renewed = {**BROWSER, "keys": {"p256dh": "new-key", "auth": "new-auth"}}

    assert client.post("/api/push/subscribe", json=renewed).json() == {"ok": True, "added": False, "total": 1}
    assert read_state(state_path)["push_subscriptions"] == [renewed]


@pytest.mark.parametrize("body", [{"endpoint": "https://push.example.com/x"}, {"keys": {}}, {}])
def test_incomplete_subscription_is_refused(make_app, state_path, body):
    client, _ = make_app()
    assert client.post("/api/push/subscribe", json=body).status_code == 422
    assert not state_path.exists()


# ---- test notification ----------------------------------------------------------------------------------------


def test_test_notification_goes_to_the_configured_channels(make_app, fake_http):
    fake_http.handler = lambda request: httpx.Response(200, json={"id": "abc"})
    cfg = make_config(notifications=NotificationConfig(services=["ntfy"], ntfy_topic="my-windows"))
    client, _ = make_app(cfg)

    response = client.post("/api/notifications/test")

    assert response.json() == {"ok": True, "services": ["ntfy"]}
    (request,) = fake_http.requests
    assert str(request.url) == "https://ntfy.sh/my-windows"
    assert request.headers["Title"] == "BreezeBot test"


def test_test_notification_reports_what_the_channel_said(make_app, fake_http):
    fake_http.handler = lambda request: httpx.Response(403, text="forbidden")
    cfg = make_config(notifications=NotificationConfig(services=["ntfy"], ntfy_topic="my-windows"))
    client, _ = make_app(cfg)

    response = client.post("/api/notifications/test")

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail.startswith("Could not send: ")
    assert "403" in detail


def test_test_notification_with_no_subscribed_browser_explains_itself(make_app):
    client, _ = make_app()
    put(client, {"notifications": {"services": ["web_push"]}})

    response = client.post("/api/notifications/test")

    assert response.status_code == 502
    assert "no browser has subscribed" in response.json()["detail"]


def test_test_notification_on_the_console(make_app, capsys):
    client, _ = make_app()
    assert client.post("/api/notifications/test").json() == {"ok": True, "services": ["console"]}
    assert "[BreezeBot test]" in capsys.readouterr().out


# ---- endpoints from the first app ----------------------------------------------------------------------------------


def test_old_state_endpoint(make_app):
    client, _ = make_app()

    response = client.get("/api/state")
    state = response.json()

    assert response.status_code == 200
    assert set(state) == {
        "now", "indoor_f", "indoor_source", "today", "recommendation",
        "forecast_head", "problems", "location",
    }
    assert state["now"] == "2024-06-15T20:00:00-06:00"
    assert (state["indoor_f"], state["indoor_source"]) == (71.0, "ManualSource")
    assert state["today"] == {"weekday": "sat", "target_f": 65.0, "leave_at": None, "home_all_day": True}
    recommendation = state["recommendation"]
    assert set(recommendation) == {"action", "title", "body", "windows", "open_at", "close_at", "warnings"}
    assert (recommendation["action"], recommendation["title"]) == ("open", "Open the windows")
    assert recommendation["windows"] == ["bedroom"]
    assert len(state["forecast_head"]) == 6
    assert state["forecast_head"][0] == {
        "ts": "2024-06-15T20:00:00-06:00", "temp_f": 62.0, "wind_mph": 5.0, "rain_pct": 0.0,
    }
    assert state["location"] == {"address": None, "latitude": 39.74, "longitude": -104.99}


def test_old_state_endpoint_shows_leave_time_with_seconds_as_it_always_did(make_app, clock):
    clock.set(MONDAY_EVENING)
    client, _ = make_app(make_config(schedule=commuter_week()))
    assert client.get("/api/state").json()["today"]["leave_at"] == "07:30:00"


def test_old_state_endpoint_before_setup(make_app):
    client, _ = make_app(make_config(location=None))
    response = client.get("/api/state")
    assert response.status_code == 409
    assert response.json() == {"detail": "No location is set yet. Finish setup in the app."}


def test_old_state_endpoint_with_the_weather_down(make_app):
    client, _ = make_app(weather=weather_down("timed out"))

    state = client.get("/api/state").json()

    assert state["recommendation"]["action"] == "wait_until"
    assert state["forecast_head"] == []
    assert state["problems"] == [{"source": "weather", "message": "timed out"}]


def test_old_forecast_endpoint(make_app):
    client, _ = make_app()

    hours = client.get("/api/forecast").json()["hours"]

    assert len(hours) == 24
    assert hours[0] == {
        "ts": "2024-06-15T20:00:00-06:00", "temp_f": 62.0, "dew_point_f": None, "wind_mph": 5.0,
        "gust_mph": 8.0, "wind_dir_deg": 270.0, "rain_pct": 0.0, "aqi": None,
    }


def test_old_forecast_endpoint_with_the_weather_down(make_app):
    client, _ = make_app(weather=weather_down("Could not reach the National Weather Service"))
    response = client.get("/api/forecast")
    assert response.status_code == 503
    assert response.json() == {"detail": "Could not reach the National Weather Service"}


def test_old_forecast_endpoint_before_setup(make_app):
    client, _ = make_app(make_config(location=None))
    response = client.get("/api/forecast")
    assert response.status_code == 409
    assert response.json() == {"detail": "No location is set yet."}


def test_old_schedule_endpoint(make_app):
    client, _ = make_app(make_config(schedule=commuter_week(target_f=66.0, leave_at="07:30")))

    schedule = client.get("/api/schedule").json()

    assert list(schedule) == list(WEEKDAY_KEYS)
    assert schedule["mon"] == {"target_f": 66.0, "leave_at": "07:30:00", "home_all_day": False}
    assert schedule["sat"] == {"target_f": 66.0, "leave_at": None, "home_all_day": True}


def test_old_schedule_day_update_is_saved(make_app, config_path):
    client, _ = make_app(make_config(schedule=commuter_week()))

    response = client.post("/api/schedule/mon", json={"target_f": 70.0, "leave_at": "08:00"})

    assert response.json() == {"ok": True, "day": "mon"}
    saved = load_config(config_path).schedule
    assert (saved.mon.target_f, saved.mon.leave_at.strftime("%H:%M")) == (70.0, "08:00")
    assert saved.tue.target_f == 65.0
    assert client.get("/api/schedule").json()["mon"]["leave_at"] == "08:00:00"


@pytest.mark.parametrize(
    "body, expected",
    [
        ({"target_f": 70.0}, {"target_f": 70.0, "leave_at": "07:30:00", "home_all_day": False}),
        ({"leave_at": "08:15"}, {"target_f": 65.0, "leave_at": "08:15:00", "home_all_day": False}),
        ({"leave_at": ""}, {"target_f": 65.0, "leave_at": None, "home_all_day": False}),
        ({"home_all_day": True}, {"target_f": 65.0, "leave_at": None, "home_all_day": True}),
        ({"home_all_day": True, "leave_at": "08:00"}, {"target_f": 65.0, "leave_at": None, "home_all_day": True}),
    ],
    ids=["target only", "leave time only", "clear leave time", "home all day", "home all day wins"],
)
def test_old_schedule_day_update_changes_only_what_was_sent(make_app, body, expected):
    client, _ = make_app(make_config(schedule=commuter_week()))
    assert client.post("/api/schedule/tue", json=body).status_code == 200
    assert client.get("/api/schedule").json()["tue"] == expected


@pytest.mark.parametrize(
    "day, body, status",
    [
        ("funday", {"target_f": 70.0}, 400),
        ("mon", {"leave_at": "half past seven"}, 400),
        ("mon", {"target_f": 20.0}, 422),
        ("mon", {"target_f": 120.0}, 422),
    ],
    ids=["unknown day", "bad time", "too cold", "too hot"],
)
def test_old_schedule_day_update_rejects_bad_input(make_app, config_path, day, body, status):
    client, _ = make_app()
    on_disk = config_path.read_bytes()
    assert client.post(f"/api/schedule/{day}", json=body).status_code == status
    assert config_path.read_bytes() == on_disk


def test_old_schedule_day_update_needs_a_config_file(make_app):
    client, rt = make_app(on_disk=False)
    response = client.post("/api/schedule/mon", json={"target_f": 70.0})
    assert response.status_code == 409
    assert rt.cfg.schedule.mon.target_f == 65.0


def test_old_geocode_endpoint_looks_up_and_saves(make_app, fake_http, config_path, state_path):
    fake_http.handler = internet()
    write_state(state_path, {"location_cache": {"address": "old", "latitude": 1.0, "longitude": 2.0}})
    client, _ = make_app(make_config(location=Location(address="old", timezone="America/Denver")))

    response = client.post("/api/geocode", json={"address": "1 Main St, Denver CO"})

    assert response.json() == {
        "ok": True, "matched_address": "1 MAIN ST, DENVER, CO, 80202",
        "latitude": 39.74, "longitude": -104.99,
    }
    assert load_config(config_path).location == Location(
        address="1 MAIN ST, DENVER, CO, 80202", latitude=39.74, longitude=-104.99,
        timezone="America/Denver",
    )
    assert "location_cache" not in read_state(state_path)


def test_old_geocode_endpoint_works_without_a_config_file(make_app, fake_http):
    fake_http.handler = internet()
    client, rt = make_app(on_disk=False)

    assert client.post("/api/geocode", json={"address": "1 Main St, Denver CO"}).status_code == 200
    assert rt.cfg.location.address == "1 MAIN ST, DENVER, CO, 80202"


def test_old_geocode_endpoint_for_an_address_nobody_knows(make_app, fake_http, config_path):
    fake_http.handler = internet(matches=[])
    client, _ = make_app()
    on_disk = config_path.read_bytes()

    response = client.post("/api/geocode", json={"address": "nowhere in particular"})

    assert response.status_code == 400
    assert response.json() == {"detail": "No match for address: 'nowhere in particular'"}
    assert config_path.read_bytes() == on_disk


def test_healthz(make_app):
    client, _ = make_app(make_config(location=None))
    assert client.get("/healthz").json() == {"ok": True, "version": __version__}


# ---- the web app's own files ----------------------------------------------------------------------------------------


def test_index_page_is_served(make_app):
    client, _ = make_app()
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")


def test_index_page_is_served_before_setup_too(make_app):
    client, _ = make_app(make_config(location=None))
    assert client.get("/").status_code == 200


def test_config_js_points_the_app_at_this_server(make_app):
    client, _ = make_app()
    response = client.get("/config.js")
    assert response.status_code == 200
    assert response.text == 'window.BREEZEBOT_API_URL = "";\n'
    assert response.headers["content-type"].startswith("application/javascript")
    assert response.headers["cache-control"] == "no-store"


def test_service_worker_and_manifest_are_served_from_the_root(make_app):
    client, _ = make_app()

    worker = client.get("/sw.js")
    manifest = client.get("/manifest.webmanifest")

    assert worker.status_code == 200
    assert worker.headers["content-type"].startswith("application/javascript")
    assert worker.headers["cache-control"] == "no-cache"     # So an update is noticed.
    assert manifest.status_code == 200
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    assert isinstance(manifest.json(), dict)


def test_everything_the_index_page_loads_is_served(make_app):
    client, _ = make_app()
    assert client.get("/js/main.js").status_code == 200
    assert client.get("/icons/icon-192.png").status_code == 200


def test_old_static_prefix_still_reaches_the_same_files(make_app):
    client, _ = make_app()
    assert client.get("/static/index.html").text == client.get("/").text
    assert client.get("/static/sw.js").status_code == 200


def test_unknown_api_path_is_a_404_not_the_app(make_app):
    client, _ = make_app()
    assert client.get("/api/nope").status_code == 404


# ---- building and running the app ---------------------------------------------------------------------------------------


def test_app_built_from_a_config_keeps_that_object_current(state_path, config_path, clock, fake_http):
    fake_http.handler = internet()
    cfg = make_config()
    save_config(config_path, cfg)
    app = create_app(
        cfg, state_path, config_path=config_path,
        provider=ScriptedWeather(steady_hours(clock.now, 62.0)), aqi_provider=None,
    )
    client = TestClient(app)

    client.post("/api/schedule/mon", json={"target_f": 70.0})
    client.post("/api/geocode", json={"address": "1 Main St, Denver CO"})

    assert cfg.schedule.mon.target_f == 70.0
    assert cfg.location.address == "1 MAIN ST, DENVER, CO, 80202"
    assert load_config(config_path).schedule.mon.target_f == 70.0
    assert app.state.runtime.state_path == state_path


def test_app_built_from_a_config_store(state_path, config_path, clock):
    save_config(config_path, make_config())
    store = ConfigStore.from_path(config_path)
    app = create_app(store, state_path, provider=ScriptedWeather(steady_hours(clock.now, 62.0)))

    assert app.state.runtime.store is store
    assert TestClient(app).get("/api/preferences").json()["can_save"] is True


def test_app_needs_to_know_where_the_state_file_is():
    with pytest.raises(ValueError, match="state_path is required"):
        create_app(make_config())


def test_no_cors_headers_unless_an_origin_is_configured(make_app):
    client, _ = make_app()
    response = client.get("/api/session", headers={"Origin": "https://app.example.com"})
    assert "access-control-allow-origin" not in response.headers


def test_configured_origin_may_call_the_api_from_a_browser(make_app):
    cfg = make_config(web=WebServerConfig(
        cors_origins=["https://app.example.com"], data_log_path=Path("data_log.sqlite"),
    ))
    client, _ = make_app(cfg)

    allowed = client.get("/api/session", headers={"Origin": "https://app.example.com"})
    stranger = client.get("/api/session", headers={"Origin": "https://elsewhere.example.com"})
    preflight = client.options("/api/preferences", headers={
        "Origin": "https://app.example.com",
        "Access-Control-Request-Method": "PUT",
        "Access-Control-Request-Headers": "content-type",
    })

    assert allowed.headers["access-control-allow-origin"] == "https://app.example.com"
    assert "access-control-allow-origin" not in stranger.headers
    assert preflight.status_code == 200
    assert "PUT" in preflight.headers["access-control-allow-methods"]


def test_run_server_listens_where_the_config_says(monkeypatch, state_path, config_path):
    import uvicorn

    started: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.update(app=app, **kwargs))
    cfg = make_config(web=WebServerConfig(host="0.0.0.0", port=9090))
    save_config(config_path, cfg)

    run_server(cfg, state_path, config_path)

    assert (started["host"], started["port"]) == ("0.0.0.0", 9090)
    assert started["app"].state.runtime.store.path == config_path
    assert web_app.STATIC_DIR.name == "static"


# ---- quitting the desktop app -------------------------------------------------------------------


def test_the_desktop_app_can_be_quit_from_the_web_app(state_path):
    quits: list[bool] = []
    client = TestClient(create_app(make_config(), state_path, on_quit=lambda: quits.append(True)))

    assert client.get("/api/session").json()["can_quit"] is True
    response = client.post("/api/quit", json={})

    assert (response.status_code, response.json()) == (200, {"ok": True})
    assert quits == [True]


def test_a_service_cannot_be_stopped_from_the_web_app(state_path):
    client = TestClient(create_app(make_config(), state_path))

    response = client.post("/api/quit", json={})

    assert response.status_code == 409
    assert "service" in response.json()["detail"]


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", ""])
def test_another_website_cannot_quit_the_app(state_path, content_type):
    """These are the only kinds of POST a page elsewhere can make without permission."""
    quits: list[bool] = []
    client = TestClient(create_app(make_config(), state_path, on_quit=lambda: quits.append(True)))

    response = client.post("/api/quit", content="{}", headers={"Content-Type": content_type})

    assert response.status_code == 415
    assert quits == []


class FakeServer:
    """Stands in for uvicorn's server. packaging/smoke_test.py quits the real one."""

    starts = True

    def __init__(self, config: Any) -> None:
        self.config = config
        self.should_exit = False
        self.started = False

    def run(self) -> None:
        self.started = self.starts
        if self.started:
            assert TestClient(self.config.app).post("/api/quit", json={}).status_code == 200
            assert self.should_exit is True


def test_quitting_tells_the_server_to_stop(monkeypatch, state_path):
    import uvicorn

    servers: list[FakeServer] = []
    monkeypatch.setattr(uvicorn, "Server", lambda config: servers.append(FakeServer(config)) or servers[-1])
    cfg = make_config(web=WebServerConfig(host="127.0.0.1", port=9090))

    run_server(cfg, state_path, can_quit=True)

    (server,) = servers
    assert server.should_exit is True
    assert (server.config.host, server.config.port) == ("127.0.0.1", 9090)


def test_a_desktop_app_that_cannot_start_exits_with_an_error(monkeypatch, state_path):
    import uvicorn

    monkeypatch.setattr(FakeServer, "starts", False)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)

    with pytest.raises(SystemExit) as stopped:
        run_server(make_config(), state_path, can_quit=True)

    assert stopped.value.code == 3


# ---- after the first evening: the estimate, announced openings, long histories ----------------


def test_status_follows_a_typed_reading_through_the_night(make_app, clock):
    client, rt = make_app(weather=ScriptedWeather(steady_hours(clock.now, 62.0)))
    client.post("/api/indoor-temp", json={"temperature_f": 76.0})
    run_once(rt, notifier=RecordingNotifier())
    clock.advance(hours=2)
    rt.weather().hours = steady_hours(clock.now, 62.0)

    status = client.get("/api/status").json()
    assert status["indoor"]["temperature_f"] == 76.0        # As typed.
    assert 66 < status["indoor"]["estimate_f"] < 67
    # The chart starts from where the house is, not from where it was.
    assert status["timeline"][0]["indoor_f"] == status["indoor"]["estimate_f"]
    assert "indoor about 66°F" in status["decision"]["reason"]


def test_a_sensor_has_no_estimate(make_app, tmp_path):
    reading = tmp_path / "indoor.txt"
    reading.write_text("73.5")
    client, _ = make_app(make_config(indoor_temp={"source": "sensor_file", "sensor_file_path": str(reading)}))
    indoor = client.get("/api/status").json()["indoor"]
    assert indoor["temperature_f"] == 73.5 and indoor["estimate_f"] is None


def test_status_says_when_an_announced_opening_starts(make_app, clock):
    # Cool enough to stay open, not cool enough to open for.
    hours = [*steady_hours(clock.now, 70.0, 2), *steady_hours(clock.now + timedelta(hours=2), 62.0, 10)]
    client, rt = make_app(weather=ScriptedWeather(hours))
    run_once(rt, notifier=RecordingNotifier())

    status = client.get("/api/status").json()
    assert status["windows_state"] == {
        "last_action": "open", "since": "2024-06-15T20:00:00-06:00",
        "opens_at": "2024-06-15T22:00:00-06:00", "open_windows": ["bedroom"],
    }
    # Until then they're shut, and the plan says so.
    assert [p["windows_open"] for p in status["timeline"][:3]] == [False, False, True]


def test_the_evening_target_is_tomorrows(make_app):
    schedule = home_all_week(target_f=70.0)
    schedule.sun = DaySchedule(target_f=66.0, home_all_day=True)
    client, _ = make_app(make_config(schedule=schedule))
    status = client.get("/api/status").json()       # Saturday, 20:00
    assert status["today"]["target_f"] == 70.0
    assert status["target_f"] == 66.0


def test_the_history_summary_counts_more_than_the_list_shows(make_app, clock):
    client, rt = make_app()
    conn = history.connect(rt.data_log_path)
    try:
        first = clock.now - timedelta(days=300)
        for n in range(300):
            for hours, action in ((0, "open"), (4, "close")):
                conn.execute(
                    "INSERT INTO decisions (ts, action, cause, windows, notified) VALUES (?, ?, 'x', '[]', 1)",
                    ((first + timedelta(days=n, hours=hours)).isoformat(), action),
                )
        conn.commit()
    finally:
        conn.close()
    body = client.get("/api/history?days=365").json()
    assert len(body["events"]) == 500
    assert body["summary"] == {
        "days": 365, "open_notifications": 300, "close_notifications": 300,
        "nights_with_cooling": 300, "open_hours": 1200.0,
    }


# ---- who may use an app without a login -----------------------------------------------------


@pytest.mark.parametrize("host", [
    "localhost:8765", "127.0.0.1:8765", "192.168.1.20:8765", "[::1]:8765", "[fe80::1%25eth0]:8765",
    "raspberrypi:8765", "raspberrypi.local", "PI.LAN", "pi.home.arpa:8765", "app.localhost", "",
])
def test_the_app_answers_to_local_names(make_app, host):
    client, _ = make_app()
    assert client.get("/api/preferences", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", [
    "attacker.example", "attacker.example:8765", "192.168.1.20.attacker.example",
    "localhost.attacker.example",
])
def test_a_website_cannot_borrow_the_app_through_its_own_name(make_app, config_path, host):
    client, _ = make_app()
    before = config_path.read_bytes()
    for method, path in (("GET", "/api/preferences"), ("GET", "/"), ("PUT", "/api/preferences")):
        response = client.request(
            method, path, headers={"Host": host, "Content-Type": "application/json"},
            content=b'{"prefs": {"hysteresis_f": 9}}' if method == "PUT" else None,
        )
        assert response.status_code == 403
        name = host.partition(":")[0]
        assert f'allowed_hosts: ["{name}"]' in response.json()["detail"]
    assert config_path.read_bytes() == before


def test_a_name_from_the_config_is_answered(make_app):
    client, rt = make_app()
    ask = lambda: client.get("/api/session", headers={"Host": "breeze.example.com"}).status_code  # noqa: E731
    assert ask() == 403
    rt.store.update(lambda cfg: setattr(cfg.web, "allowed_hosts", ["Breeze.example.com"]))
    assert ask() == 200     # Without a restart.


def test_this_computers_own_name_is_answered(make_app, monkeypatch):
    monkeypatch.setattr("nightcool.web.guard.socket.gethostname", lambda: "Office.Corp.example")
    client, _ = make_app()
    assert client.get("/api/session", headers={"Host": "office.corp.example:8765"}).status_code == 200


def test_another_website_cannot_press_the_buttons(make_app, capsys):
    client, _ = make_app()
    elsewhere = {"Origin": "https://attacker.example"}
    for origin in ("https://attacker.example", "null"):
        response = client.post("/api/notifications/test", headers={"Origin": origin})
        assert response.status_code == 403
    assert capsys.readouterr().out == ""

    # The app itself, also behind a proxy that changes the Host header: it always sends JSON.
    assert client.post("/api/notifications/test", headers={"Origin": "http://testserver"}).status_code == 200
    assert client.post("/api/notifications/test", headers=elsewhere, json={}).status_code == 200


def test_a_frontend_hosted_elsewhere_still_works(make_app):
    cfg = make_config(web=WebServerConfig(cors_origins=["https://app.example.com"]))
    client, _ = make_app(cfg)
    headers = {"Origin": "https://app.example.com"}
    response = client.post("/api/notifications/test", headers=headers)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://app.example.com"


# ---- upgrades, broken files and broken channels ------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/js/main.js", "/css/app.css", "/static/js/main.js"])
def test_browsers_check_for_a_newer_version_of_the_app(make_app, path):
    client, _ = make_app()
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    again = client.get(path, headers={"If-None-Match": response.headers["etag"]})
    assert again.status_code == 304     # So checking costs next to nothing.


@pytest.mark.parametrize("save", [
    lambda c: c.put("/api/preferences", json={"prefs": {"hysteresis_f": 4}}),
    lambda c: c.post("/api/schedule/mon", json={"target_f": 70}),
    lambda c: c.post("/api/geocode", json={"address": "1 Main St"}),
], ids=["preferences", "schedule", "geocode"])
def test_saving_does_not_throw_away_an_edit_with_a_typo(make_app, config_path, fake_http, save):
    fake_http.handler = internet()
    client, _ = make_app()
    broken = config_path.read_text() + "\nnonsense: [unclosed\n"
    config_path.write_text(broken)
    stamp = config_path.stat().st_mtime_ns + 5_000_000_000
    os.utime(config_path, ns=(stamp, stamp))

    response = save(client)

    assert response.status_code == 409
    assert "Nothing was saved" in response.json()["detail"]
    assert config_path.read_text() == broken


def test_a_save_that_cannot_be_written_says_so(make_app, monkeypatch):
    client, rt = make_app()

    def full(path, text):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("nightcool.config.write_atomically", full)
    client = TestClient(client.app, raise_server_exceptions=False)
    response = put(client, {"prefs": {"hysteresis_f": 4}})
    assert response.status_code == 500
    assert response.json() == {
        "detail": "BreezeBot can't read or write its own files: No space left on device."
    }
    assert rt.cfg.prefs.hysteresis_f == 2.5


def test_a_time_sent_in_an_odd_form_cannot_break_the_poll(make_app):
    client, rt = make_app()
    assert put(client, {"prefs": {"quiet_hours_start": 1365}}).status_code == 422
    response = put(client, {"prefs": {"quiet_hours_start": "22:45:00Z"}})
    assert response.json()["prefs"]["quiet_hours_start"] == "22:45"
    run_once(rt, notifier=RecordingNotifier())


def test_the_test_message_tells_which_channel_failed(make_app, fake_http, capsys):
    fake_http.handler = lambda request: httpx.Response(200 if request.url.host == "ntfy.sh" else 400)
    channels = dict(ntfy_topic="my-windows", pushover_user_key="u", pushover_app_token="a")
    client, rt = make_app(make_config(
        notifications=NotificationConfig(services=["ntfy", "pushover"], **channels)
    ))
    body = client.post("/api/notifications/test").json()
    assert (body["ok"], body["services"]) == (True, ["ntfy"])
    assert len(body["problems"]) == 1 and body["problems"][0].startswith("pushover: ")

    # The console alone doesn't count: nobody was told.
    rt.store.update(lambda cfg: setattr(cfg.notifications, "services", ["console", "pushover"]))
    assert client.post("/api/notifications/test").status_code == 502


def test_status_gives_a_sensor_readings_own_time(make_app, tmp_path, state_path):
    write_state(state_path, {"indoor_temp_f": 77.0, "indoor_temp_time": "2024-06-01T08:00:00-06:00"})
    path = tmp_path / "indoor.txt"
    path.write_text("78")
    client, _ = make_app(make_config(indoor_temp={"source": "sensor_file", "sensor_file_path": str(path)}))
    indoor = client.get("/api/status").json()["indoor"]
    assert indoor["temperature_f"] == 78.0
    assert datetime.fromisoformat(indoor["updated_at"]).timestamp() == pytest.approx(
        path.stat().st_mtime, abs=0.001
    )
