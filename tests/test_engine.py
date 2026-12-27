"""Tests for the decision engine."""
from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone

import pytest

from nightcool.config import (
    ComfortFloor,
    DailySchedule,
    DaySchedule,
    Exposure,
    Gating,
    Prefs,
    Security,
    WarningPrefs,
    Window,
)
from nightcool.engine import (
    AWAY_HOLD_HOURS,
    Decision,
    HourlyForecast,
    IndoorEstimate,
    Recommendation,
    WindowState,
    advance,
    decide,
    decide_actions,
    format_notification,
    indoor_to_use,
    is_quiet_hours,
    news_in,
    predict_indoor_path,
    project_timeline,
    recent_close_cause,
    should_notify,
    target_for,
    track_indoor,
    windows_open_now,
)


# 2024-06-15 is a Saturday → home_all_day in the schedules below, so most
# tests aren't fighting leave-time logic.
BASE = datetime(2024, 6, 15, 20, 0, tzinfo=timezone.utc)


def make_hour(hours_ahead, temp_f, *, wind_dir=270.0, gusts=5.0, rain=0.0,
              dew_point_f=None, aqi=None, base=BASE):
    return HourlyForecast(
        timestamp=base + timedelta(hours=hours_ahead),
        temperature_f=temp_f,
        wind_speed_mph=5.0,
        wind_gust_mph=gusts,
        wind_direction_deg=wind_dir,
        rain_chance_pct=rain,
        dew_point_f=dew_point_f,
        aqi=aqi,
    )


def make_window(id="br_west", exposure=Exposure.EXPOSED, security=Security.SECURE, on_bad=False):
    return Window(id=id, name=id, exposure=exposure, security=security, on_bad_wind_sector=on_bad)


def _every_day(target_f=65.0):
    day = DaySchedule(target_f=target_f, home_all_day=True)
    return DailySchedule(mon=day, tue=day, wed=day, thu=day, fri=day, sat=day, sun=day)


def _commuter(target_f=65.0, leave_at=time(7, 30)):
    weekday = DaySchedule(target_f=target_f, leave_at=leave_at)
    weekend = DaySchedule(target_f=target_f, home_all_day=True)
    return DailySchedule(
        mon=weekday, tue=weekday, wed=weekday, thu=weekday, fri=weekday,
        sat=weekend, sun=weekend,
    )


def _decide(indoor, forecast, windows, *, target_f=65.0, hysteresis=2.5,
            bad_sector=None, warn_rain=False, warn_gusts=False, floor=10.0,
            max_dew_point_f=None, max_aqi=None, now=BASE, open_windows=None,
            schedule=None):
    return decide(
        now,
        schedule or _every_day(target_f),
        indoor,
        forecast,
        Gating(max_dew_point_f=max_dew_point_f, max_aqi=max_aqi),
        windows=windows,
        prefs=Prefs(hysteresis_f=hysteresis),
        comfort_floor=ComfortFloor(min_indoor_f=floor),
        warnings=WarningPrefs(
            bad_wind_sector_deg=bad_sector,
            warn_on_rain=warn_rain,
            warn_on_gusts=warn_gusts,
        ),
        open_windows=open_windows,
    )


# ---- Core open/close gate ----

def test_cooling_opportunity_when_outdoor_below_indoor_minus_hysteresis():
    forecast = [make_hour(i, 62.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()])
    assert rec.action == "open"
    assert rec.cause == "cooling"
    assert rec.eligible_windows == ["br_west"]
    assert rec.open_at == forecast[0].timestamp


def test_every_decision_is_one_of_the_three_actions():
    forecast = [make_hour(i, 62.0) for i in range(12)]
    for indoor in (55.0, 64.0, 71.0, 90.0):
        assert _decide(indoor, forecast, [make_window()]).action in ("open", "close", "wait_until")


def test_defaults_are_usable_with_only_the_five_core_arguments():
    forecast = [make_hour(i, 62.0) for i in range(12)]
    rec = decide(BASE, None, 71.0, forecast, None, windows=[make_window()])
    assert rec.action == "open"


def test_no_forecast_means_wait():
    rec = _decide(71.0, [], [make_window()])
    assert rec.action == "wait_until"
    assert rec.cause == "no_forecast"


def test_too_cold_outside_says_close():
    forecast = [make_hour(i, 45.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()])
    assert rec.action == "close"
    assert rec.cause == "too_cold"
    assert rec.eligible_windows == []


def test_no_open_when_outdoor_is_still_well_above_target():
    # target=65, so anything over 70 isn't worth opening for.
    forecast = [make_hour(i, 71.0) for i in range(12)]
    rec = _decide(80.0, forecast, [make_window()], target_f=65.0)
    assert rec.action == "wait_until"
    assert rec.cause == "not_useful"


def test_open_reason_names_the_close_time():
    forecast = [make_hour(i, 62.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()])
    # Home all day → close at the end of quiet hours (06:00 the next morning).
    assert rec.close_at == datetime(2024, 6, 16, 6, 0, tzinfo=timezone.utc)
    assert rec.reason.endswith("Close by 06:00.")
    assert rec.warnings == []
    assert rec.expected_indoor_f == pytest.approx(62.0, abs=0.1)


def test_close_time_is_the_next_leave_time_on_a_work_day():
    monday_evening = datetime(2024, 6, 17, 20, 0, tzinfo=timezone.utc)
    forecast = [make_hour(i, 62.0, base=monday_evening) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()], now=monday_evening, schedule=_commuter())
    assert rec.close_at == datetime(2024, 6, 18, 7, 30, tzinfo=timezone.utc)


def test_close_time_is_todays_leave_time_when_it_is_still_ahead():
    monday_early = datetime(2024, 6, 17, 5, 0, tzinfo=timezone.utc)
    forecast = [make_hour(i, 62.0, base=monday_early) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()], now=monday_early, schedule=_commuter())
    assert rec.close_at == datetime(2024, 6, 17, 7, 30, tzinfo=timezone.utc)


def test_close_time_is_when_it_warms_back_up():
    temps = [62.0, 62.0, 62.0, 75.0, 80.0]
    forecast = [make_hour(i, t) for i, t in enumerate(temps)]
    rec = _decide(71.0, forecast, [make_window()])
    assert rec.action == "open"
    assert rec.close_at == forecast[3].timestamp
    assert rec.warnings == []  # Warming up is routine; no special note.


# ---- Look-ahead ----

def test_opportunity_within_two_hours_says_open_with_a_start_time():
    temps = [78.0, 62.0, 62.0, 62.0]
    forecast = [make_hour(i, t) for i, t in enumerate(temps)]
    rec = _decide(71.0, forecast, [make_window()])
    assert rec.action == "open"
    assert rec.open_at == forecast[1].timestamp


def test_opportunity_further_out_says_wait_until():
    temps = [72.0, 72.0, 72.0, 72.0, 62.0, 62.0]
    forecast = [make_hour(i, t) for i, t in enumerate(temps)]
    rec = _decide(80.0, forecast, [make_window()])
    # 72 is cooler than the 80 inside (so no reason to close up) but still
    # well above the 65 target (so not worth opening for yet).
    assert rec.action == "wait_until"
    assert rec.cause == "not_yet"
    assert rec.open_at == forecast[4].timestamp
    assert rec.eligible_windows == ["br_west"]


def test_warm_now_with_a_window_later_says_close():
    temps = [78.0, 78.0, 78.0, 78.0, 62.0]
    forecast = [make_hour(i, t) for i, t in enumerate(temps)]
    rec = _decide(71.0, forecast, [make_window()])
    assert rec.action == "close"
    assert rec.cause == "warmup"


def test_window_that_closes_the_moment_it_opens_is_not_an_opportunity():
    # A malformed forecast with a repeated timestamp: the "later" hour that
    # blocks is at the same instant as the hour that would open.
    forecast = [make_hour(0, 62.0), make_hour(0, 90.0)]
    rec = _decide(71.0, forecast, [make_window()])
    assert rec.action == "wait_until"
    assert rec.cause == "no_opportunity"


# ---- Window eligibility (opt-in warnings) ----

def test_no_windows_configured():
    forecast = [make_hour(i, 62.0) for i in range(12)]
    rec = _decide(71.0, forecast, [])
    assert rec.action == "wait_until"
    assert rec.cause == "no_windows"


def test_rain_not_blocked_when_warning_off():
    forecast = [make_hour(i, 62.0, rain=80.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window(exposure=Exposure.EXPOSED)])
    assert rec.action == "open"
    assert rec.eligible_windows == ["br_west"]


def test_rain_blocks_exposed_when_warning_on():
    forecast = [make_hour(i, 62.0, rain=80.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window(exposure=Exposure.EXPOSED)], warn_rain=True)
    assert rec.action == "wait_until"
    assert rec.cause == "windows_blocked"


def test_tiled_bathroom_recommended_when_exposed_blocked_by_rain():
    forecast = [make_hour(i, 62.0, rain=80.0) for i in range(12)]
    windows = [
        make_window(id="exposed", exposure=Exposure.EXPOSED),
        make_window(id="covered", exposure=Exposure.COVERED),
        make_window(id="bath", exposure=Exposure.TILED),
    ]
    rec = _decide(71.0, forecast, windows, warn_rain=True)
    assert rec.eligible_windows == ["bath"]


def test_a_covered_window_is_never_held_to_a_stricter_rain_limit_than_an_exposed_one():
    forecast = [make_hour(i, 62.0, rain=70.0) for i in range(12)]
    windows = [make_window(id="exposed"), make_window(id="covered", exposure=Exposure.COVERED)]
    warnings = WarningPrefs(warn_on_rain=True, max_rain_chance_pct=80.0)
    rec = decide(BASE, _every_day(65.0), 71.0, forecast, windows=windows, warnings=warnings)
    assert rec.eligible_windows == ["exposed", "covered"]


def test_covered_window_shrugs_off_light_rain():
    forecast = [make_hour(i, 62.0, rain=40.0) for i in range(12)]
    windows = [
        make_window(id="exposed", exposure=Exposure.EXPOSED),
        make_window(id="covered", exposure=Exposure.COVERED),
    ]
    rec = _decide(71.0, forecast, windows, warn_rain=True)
    assert rec.eligible_windows == ["covered"]


def test_later_hour_is_used_when_the_first_good_hour_has_no_usable_window():
    # Raining now, dry in an hour: open then, rather than giving up.
    forecast = [make_hour(0, 62.0, rain=80.0)] + [make_hour(i, 62.0) for i in range(1, 6)]
    rec = _decide(71.0, forecast, [make_window()], warn_rain=True)
    assert rec.action == "open"
    assert rec.open_at == forecast[1].timestamp


def test_open_warns_about_a_window_that_must_close_early():
    forecast = [make_hour(i, 62.0, rain=80.0 if i == 3 else 0.0) for i in range(8)]
    windows = [
        make_window(id="exposed", exposure=Exposure.EXPOSED),
        make_window(id="bath", exposure=Exposure.TILED),
    ]
    rec = _decide(71.0, forecast, windows, warn_rain=True)
    assert rec.action == "open"
    assert rec.eligible_windows == ["exposed", "bath"]
    assert rec.warnings == ["Close exposed by 23:00 — rain chance 80%."]


def test_unsecure_window_blocked_by_gusts_when_warning_on():
    forecast = [make_hour(i, 62.0, gusts=25.0) for i in range(12)]
    windows = [
        make_window(id="secure_w", security=Security.SECURE),
        make_window(id="unsecure_w", security=Security.UNSECURE),
    ]
    rec = _decide(71.0, forecast, windows, warn_gusts=True)
    assert rec.eligible_windows == ["secure_w"]


def test_unsecure_window_not_blocked_when_warning_off():
    forecast = [make_hour(i, 62.0, gusts=25.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window(security=Security.UNSECURE)])
    assert rec.action == "open"


# ---- Wind sector: whole-house vs per-window ----

def test_bad_wind_direction_blocks_opening_entirely_when_no_window_is_flagged():
    forecast = [make_hour(i, 62.0, wind_dir=90.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()], bad_sector=(60.0, 120.0))
    assert rec.action == "close"
    assert rec.cause == "wind"


def test_bad_sector_wraps_around_north():
    forecast = [make_hour(i, 62.0, wind_dir=5.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()], bad_sector=(350.0, 10.0))
    assert rec.action != "open"


@pytest.mark.parametrize("closed_for", [None, "wind"])
def test_a_calm_night_has_no_wind_to_keep_out(closed_for):
    # The app's own suggestion for a sector, which takes in north.
    forecast = [make_hour(i, 62.0, wind_dir=None) for i in range(12)]
    for windows in ([make_window()], [make_window(on_bad=True)]):
        rec = decide(BASE, _every_day(65.0), 71.0, forecast, windows=windows, closed_for=closed_for,
                     warnings=WarningPrefs(bad_wind_sector_deg=(270.0, 0.0)))
        assert rec.action == "open"
        assert rec.eligible_windows == [windows[0].id]


def test_wind_outside_the_sector_blocks_nothing():
    forecast = [make_hour(i, 62.0, wind_dir=180.0) for i in range(12)]
    windows = [make_window(id="east", on_bad=True), make_window(id="west")]
    rec = _decide(71.0, forecast, windows, bad_sector=(60.0, 120.0))
    assert set(rec.eligible_windows) == {"east", "west"}


def test_flagged_windows_take_the_sector_rule_onto_themselves():
    # Wind is in the bad sector, but only the east window faces it.
    forecast = [make_hour(i, 62.0, wind_dir=90.0) for i in range(12)]
    windows = [make_window(id="east", on_bad=True), make_window(id="west")]
    rec = _decide(71.0, forecast, windows, bad_sector=(60.0, 120.0))
    assert rec.action == "open"
    assert rec.eligible_windows == ["west"]


def test_flagged_window_without_a_configured_sector_is_just_a_window():
    forecast = [make_hour(i, 62.0, wind_dir=90.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window(on_bad=True)])
    assert rec.action == "open"


# ---- Hysteresis ----

def test_hysteresis_prevents_opening_on_a_one_degree_delta():
    forecast = [make_hour(i, 70.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()])
    assert rec.action != "open"


def test_close_signal_when_outdoor_warm_enough():
    forecast = [make_hour(i, 75.0) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()])
    assert rec.action == "close"
    assert rec.cause == "warmup"


def test_open_windows_stay_open_inside_the_hysteresis_band():
    # 70 outside vs 71 inside: not enough to *start*, but still (barely)
    # cooling, so windows that are already open are left alone.
    forecast = [make_hour(i, 70.0) for i in range(12)]
    closed = _decide(71.0, forecast, [make_window()], target_f=68.0)
    already_open = _decide(71.0, forecast, [make_window()], target_f=68.0,
                           open_windows=["br_west"])
    assert closed.action == "close"
    assert already_open.action == "open"


def test_open_windows_close_once_outdoor_is_no_cooler_than_indoor():
    forecast = [make_hour(i, 71.5) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()], open_windows=["br_west"])
    assert rec.action == "close"
    assert rec.cause == "warmup"


# ---- Comfort floor ----

def test_close_at_pulled_in_when_floor_would_be_hit():
    forecast = [make_hour(i, 52.0) for i in range(12)]
    rec = _decide(75.0, forecast, [make_window()], floor=65.0)
    assert rec.action == "open"
    assert rec.close_at is not None
    assert (rec.close_at - forecast[0].timestamp).total_seconds() < 8 * 3600
    # The reason for the early close is said once, as a note.
    assert rec.warnings == [f"Close by {rec.close_at:%H:%M} — indoor would hit 65°F floor."]
    assert "Close by" not in rec.reason
    assert rec.expected_indoor_f is not None and rec.expected_indoor_f <= 65.0


def test_indoor_at_the_floor_says_close():
    forecast = [make_hour(i, 55.0) for i in range(12)]
    rec = _decide(72.0, forecast, [make_window()], floor=72.0)
    assert rec.action == "close"
    assert rec.cause == "comfort_floor"


def test_expected_indoor_between_forecast_hours():
    # Leave at 22:30, between the 22:00 and 23:00 forecast hours.
    monday_evening = datetime(2024, 6, 17, 20, 0, tzinfo=timezone.utc)
    forecast = [make_hour(i, 62.0, base=monday_evening) for i in range(12)]
    rec = _decide(71.0, forecast, [make_window()], now=monday_evening,
                  schedule=_commuter(leave_at=time(22, 30)))
    assert rec.close_at == monday_evening.replace(hour=22, minute=30)
    path = dict(predict_indoor_path(71.0, forecast))
    assert path[forecast[3].timestamp] < rec.expected_indoor_f < path[forecast[2].timestamp]


# ---- Dew point gate ----

def test_dew_point_gate_blocks_muggy_open():
    # Cool 65°F night, but a 70°F dew point: not worth letting in.
    forecast = [make_hour(i, 65.0, dew_point_f=70.0) for i in range(12)]
    rec = _decide(75.0, forecast, [make_window()], max_dew_point_f=60.0)
    assert rec.action == "close"
    assert rec.cause == "humidity"


def test_dew_point_gate_allows_open_when_air_is_dry():
    forecast = [make_hour(i, 65.0, dew_point_f=50.0) for i in range(12)]
    rec = _decide(75.0, forecast, [make_window()], max_dew_point_f=60.0)
    assert rec.action == "open"


def test_dew_point_gate_disabled_by_default_ignores_dew_point():
    forecast = [make_hour(i, 65.0, dew_point_f=70.0) for i in range(12)]
    rec = _decide(75.0, forecast, [make_window()])
    assert rec.action == "open"


def test_dew_point_gate_passes_through_unknown_dew_point():
    forecast = [make_hour(i, 65.0, dew_point_f=None) for i in range(12)]
    rec = _decide(75.0, forecast, [make_window()], max_dew_point_f=60.0)
    assert rec.action == "open"


def test_open_notes_when_humidity_will_end_the_window():
    forecast = [make_hour(i, 65.0, dew_point_f=50.0 if i < 3 else 66.0) for i in range(8)]
    rec = _decide(75.0, forecast, [make_window()], max_dew_point_f=60.0)
    assert rec.action == "open"
    assert rec.close_at == forecast[3].timestamp
    assert rec.warnings == ["Close by 23:00 — dew point rises to 66°F."]


# ---- Air quality gate ----

def test_aqi_150_blocks_open():
    forecast = [make_hour(i, 62.0, aqi=150.0) for i in range(12)]
    rec = _decide(75.0, forecast, [make_window()], max_aqi=100.0)
    assert rec.action == "close"
    assert rec.cause == "air_quality"
    assert "150" in rec.reason


def test_aqi_under_the_limit_allows_open():
    forecast = [make_hour(i, 62.0, aqi=60.0) for i in range(12)]
    rec = _decide(75.0, forecast, [make_window()], max_aqi=100.0)
    assert rec.action == "open"


def test_aqi_gate_disabled_by_default_and_unknown_aqi_passes():
    smoky = [make_hour(i, 62.0, aqi=300.0) for i in range(12)]
    unknown = [make_hour(i, 62.0, aqi=None) for i in range(12)]
    assert _decide(75.0, smoky, [make_window()]).action == "open"
    assert _decide(75.0, unknown, [make_window()], max_aqi=100.0).action == "open"


def test_bad_air_now_closes_even_if_it_clears_within_the_lookahead():
    forecast = [make_hour(0, 62.0, aqi=180.0)] + [make_hour(i, 62.0, aqi=40.0) for i in range(1, 6)]
    rec = _decide(75.0, forecast, [make_window()], max_aqi=100.0)
    assert rec.action == "close"
    assert rec.cause == "air_quality"


# ---- Partial closes ----

def _two_windows():
    return [
        make_window(id="exposed", exposure=Exposure.EXPOSED),
        make_window(id="bath", exposure=Exposure.TILED),
    ]


def test_rain_closes_only_the_exposed_window_that_is_open():
    forecast = [make_hour(i, 62.0, rain=80.0) for i in range(12)]
    rec = _decide(71.0, forecast, _two_windows(), warn_rain=True,
                  open_windows=["exposed", "bath"])
    assert rec.action == "close"
    assert rec.cause == "rain"
    assert rec.eligible_windows == ["exposed"]
    assert rec.reason == "Close exposed: rain chance 80%."


def test_no_partial_close_for_a_window_that_is_not_open():
    forecast = [make_hour(i, 62.0, rain=80.0) for i in range(12)]
    rec = _decide(71.0, forecast, _two_windows(), warn_rain=True, open_windows=["bath"])
    assert rec.action == "open"
    assert rec.eligible_windows == ["bath"]


def test_partial_close_when_nothing_else_is_worth_opening():
    # Warm-ish hour (not worth opening for, not warm enough to close up),
    # gusts too strong for the unlatched window that's open.
    forecast = [make_hour(i, 72.0, gusts=30.0) for i in range(12)]
    windows = [make_window(id="loose", security=Security.UNSECURE)]
    rec = _decide(80.0, forecast, windows, target_f=65.0, warn_gusts=True,
                  open_windows=["loose"])
    assert rec.action == "close"
    assert rec.cause == "gusts"
    assert rec.eligible_windows == ["loose"]


def test_wind_sector_partial_close_for_a_flagged_window():
    forecast = [make_hour(i, 62.0, wind_dir=90.0) for i in range(12)]
    windows = [make_window(id="east", on_bad=True), make_window(id="west")]
    rec = _decide(71.0, forecast, windows, bad_sector=(60.0, 120.0),
                  open_windows=["east", "west"])
    assert rec.action == "close"
    assert rec.cause == "wind"
    assert rec.eligible_windows == ["east"]


# ---- Quiet hours + dedup (should_notify) ----

def test_quiet_hours_suppress_open_but_not_close():
    prefs = Prefs(quiet_hours_start=time(22, 30), quiet_hours_end=time(6, 0))
    night = datetime(2024, 6, 15, 23, 30, tzinfo=timezone.utc)
    assert is_quiet_hours(night, prefs)
    open_rec = Recommendation("open", ["br_west"], night, night, "")
    close_rec = Recommendation("close", [], None, night, "")
    assert should_notify(open_rec, None, night, prefs=prefs, schedule=_every_day()) is False
    assert should_notify(close_rec, "open", night, prefs=prefs, schedule=_every_day()) is True


def test_dedup_same_action_twice_in_a_row_suppressed():
    day = datetime(2024, 6, 15, 14, 0, tzinfo=timezone.utc)
    open_rec = Recommendation("open", ["br_west"], day, day, "")
    assert should_notify(open_rec, None, day, schedule=_every_day()) is True
    assert should_notify(open_rec, "open", day, schedule=_every_day()) is False


def test_close_only_notifies_if_previously_opened():
    day = datetime(2024, 6, 15, 14, 0, tzinfo=timezone.utc)
    close_rec = Recommendation("close", [], None, day, "")
    assert should_notify(close_rec, None, day, schedule=_every_day()) is False
    assert should_notify(close_rec, "open", day, schedule=_every_day()) is True


def test_wait_and_summary_never_notify():
    day = datetime(2024, 6, 15, 14, 0, tzinfo=timezone.utc)
    for action in ("wait_until", "summary"):
        rec = Decision(action, [], None, None, "")
        assert should_notify(rec, "open", day) is False


def test_urgent_close_fires_before_leave_time_but_routine_one_does_not():
    monday_6am = datetime(2024, 6, 17, 6, 0, tzinfo=timezone.utc)
    routine = Decision("close", [], None, monday_6am, "", cause="warmup")
    urgent = Decision("close", [], None, monday_6am, "", cause="air_quality")
    assert should_notify(routine, "open", monday_6am, schedule=_commuter()) is False
    assert should_notify(urgent, "open", monday_6am, schedule=_commuter()) is True


def test_is_quiet_hours_non_wrapping_window():
    prefs = Prefs(quiet_hours_start=time(13, 0), quiet_hours_end=time(15, 0))
    assert is_quiet_hours(datetime(2024, 6, 15, 14, 0, tzinfo=timezone.utc), prefs)
    assert not is_quiet_hours(datetime(2024, 6, 15, 12, 0, tzinfo=timezone.utc), prefs)


# ---- The notification state machine (advance) ----

SAT_2PM = datetime(2024, 6, 15, 14, 0, tzinfo=timezone.utc)
OPEN_BOTH = Decision("open", ["a", "b"], SAT_2PM, None, "", cause="cooling")
CLOSE_ALL = Decision("close", [], None, SAT_2PM, "", cause="warmup")
WAIT = Decision("wait_until", [], None, None, "", cause="not_useful")


def test_advance_open_notifies_once_and_remembers_the_windows():
    notify, state = advance(OPEN_BOTH, None, SAT_2PM, schedule=_every_day())
    assert notify is True
    assert state == WindowState("open", SAT_2PM, ("a", "b"), None)
    notify_again, state_again = advance(OPEN_BOTH, state, SAT_2PM + timedelta(minutes=15),
                                        schedule=_every_day())
    assert notify_again is False
    assert state_again == state


def test_advance_open_waits_out_quiet_hours():
    night = datetime(2024, 6, 15, 23, 30, tzinfo=timezone.utc)
    notify, state = advance(OPEN_BOTH, None, night, schedule=_every_day())
    assert notify is False
    assert state == WindowState()
    morning = datetime(2024, 6, 16, 6, 15, tzinfo=timezone.utc)
    assert advance(OPEN_BOTH, state, morning, schedule=_every_day())[0] is True


def test_advance_close_needs_a_prior_open():
    notify, state = advance(CLOSE_ALL, None, SAT_2PM, schedule=_every_day())
    assert (notify, state) == (False, WindowState())


def test_advance_full_close_clears_the_open_windows():
    opened = WindowState("open", SAT_2PM, ("a", "b"))
    later = SAT_2PM + timedelta(hours=3)
    notify, state = advance(CLOSE_ALL, opened, later, schedule=_every_day())
    assert notify is True
    assert state == WindowState(
        "close", later, last_close_cause=CLOSE_ALL.cause, last_close_at=later
    )


def test_advance_partial_close_keeps_the_rest_open():
    opened = WindowState("open", SAT_2PM, ("a", "b"))
    close_a = Decision("close", ["a"], None, SAT_2PM, "", cause="rain")
    later = SAT_2PM + timedelta(hours=1)
    notify, state = advance(close_a, opened, later, schedule=_every_day())
    assert notify is True
    assert state == WindowState(
        "open", SAT_2PM, ("b",), last_close_cause="rain", last_close_at=later
    )
    # Asking again for the same window is not news.
    assert advance(close_a, state, SAT_2PM + timedelta(hours=2), schedule=_every_day()) == (
        False, state
    )


def test_advance_partial_close_of_the_last_window_is_a_full_close():
    opened = WindowState("open", SAT_2PM, ("a",))
    close_a = Decision("close", ["a"], None, SAT_2PM, "", cause="rain")
    later = SAT_2PM + timedelta(hours=1)
    assert advance(close_a, opened, later, schedule=_every_day()) == (
        True, WindowState("close", later, last_close_cause="rain", last_close_at=later)
    )


def test_advance_routine_close_before_leave_time_is_skipped():
    monday_6am = datetime(2024, 6, 17, 6, 0, tzinfo=timezone.utc)
    opened = WindowState("open", monday_6am - timedelta(hours=8), ("a",))
    notify, state = advance(CLOSE_ALL, opened, monday_6am, schedule=_commuter())
    assert (notify, state) == (False, opened)
    smoke = Decision("close", [], None, monday_6am, "", cause="air_quality")
    assert advance(smoke, opened, monday_6am, schedule=_commuter())[0] is True


def test_advance_wait_changes_nothing():
    opened = WindowState("open", SAT_2PM, ("a",))
    assert advance(WAIT, opened, SAT_2PM + timedelta(hours=1), schedule=_every_day()) == (
        False, opened
    )


def test_advance_assumes_closed_once_leave_time_passes():
    sunday_10pm = datetime(2024, 6, 16, 22, 0, tzinfo=timezone.utc)
    monday_leave = datetime(2024, 6, 17, 7, 30, tzinfo=timezone.utc)
    opened = WindowState("open", sunday_10pm, ("a",))
    # 07:45 Monday, still cool: the engine still says OPEN, but they've left.
    notify, state = advance(OPEN_BOTH, opened, monday_leave + timedelta(minutes=15),
                            schedule=_commuter())
    assert notify is False
    assert state == WindowState("close", monday_leave, (), monday_leave)
    # Mid-morning it warms up: no CLOSE ping for windows they already shut.
    notify, state = advance(CLOSE_ALL, state, monday_leave + timedelta(hours=3),
                            schedule=_commuter())
    assert notify is False
    assert state.away_since is None
    # That evening a new cooling window is news again.
    evening = datetime(2024, 6, 17, 19, 0, tzinfo=timezone.utc)
    assert advance(OPEN_BOTH, state, evening, schedule=_commuter())[0] is True


def test_advance_away_hold_expires_on_a_day_that_stays_cool():
    sunday_10pm = datetime(2024, 6, 16, 22, 0, tzinfo=timezone.utc)
    monday_leave = datetime(2024, 6, 17, 7, 30, tzinfo=timezone.utc)
    opened = WindowState("open", sunday_10pm, ("a",))
    _, away = advance(OPEN_BOTH, opened, monday_leave + timedelta(minutes=15),
                      schedule=_commuter())
    still_held = monday_leave + timedelta(hours=AWAY_HOLD_HOURS - 1)
    assert advance(OPEN_BOTH, away, still_held, schedule=_commuter())[0] is False
    released = monday_leave + timedelta(hours=AWAY_HOLD_HOURS, minutes=15)
    notify, state = advance(OPEN_BOTH, away, released, schedule=_commuter())
    assert notify is True
    assert state.last_action == "open"


def test_advance_open_after_the_leave_time_is_not_treated_as_left():
    # Told to open at 08:00 on a work-from-home Monday: 07:30 already passed.
    monday_8am = datetime(2024, 6, 17, 8, 0, tzinfo=timezone.utc)
    opened = WindowState("open", monday_8am, ("a",))
    notify, state = advance(CLOSE_ALL, opened, monday_8am + timedelta(hours=2),
                            schedule=_commuter())
    assert notify is True
    assert state.last_action == "close"


def test_advance_without_a_timestamp_cannot_infer_a_departure():
    monday_9am = datetime(2024, 6, 17, 9, 0, tzinfo=timezone.utc)
    opened = WindowState("open", None, ("a",))
    assert advance(CLOSE_ALL, opened, monday_9am, schedule=_commuter())[0] is True


def test_advance_scans_only_a_bounded_number_of_days_for_a_leave_time():
    long_ago = datetime(2024, 1, 6, 12, 0, tzinfo=timezone.utc)  # a Saturday
    schedule = _every_day()  # nobody ever leaves
    opened = WindowState("open", long_ago, ("a",))
    notify, state = advance(CLOSE_ALL, opened, SAT_2PM, schedule=schedule)
    assert notify is True and state.away_since is None


# ---- Notification text ----

def test_format_open_and_close_titles_are_verbs():
    windows = [Window(id="a", name="Bedroom"), Window(id="b", name="Office")]
    open_all = Decision("open", ["a", "b"], None, None, "Cool out.", warnings=["Rain at 2."])
    assert format_notification(open_all, windows) == ("Open the windows", "Cool out. Rain at 2.")
    open_one = Decision("open", ["b"], None, None, "Cool out.")
    assert format_notification(open_one, windows)[0] == "Open: Office"
    assert format_notification(Decision("close", [], None, None, "Warm."), windows) == (
        "Close the windows", "Warm."
    )
    assert format_notification(Decision("close", ["a"], None, None, "Rain."), windows)[0] == (
        "Close: Bedroom"
    )


def test_format_falls_back_to_ids_and_handles_other_actions():
    assert format_notification(Decision("open", ["x"], None, None, "r"))[0] == "Open the windows"
    assert format_notification(Decision("summary", [], None, None, "r"))[0] == (
        "Missed some free cooling"
    )
    assert format_notification(Decision("wait_until", [], None, None, "r")) == (
        "Keep the windows closed", "r"
    )
    unknown = [Window(id="a", name="A"), Window(id="b", name="B")]
    assert format_notification(Decision("open", ["zz"], None, None, "r"), unknown)[0] == "Open: zz"


# ---- Thermal helpers ----

def test_predict_indoor_path_empty_forecast():
    assert predict_indoor_path(70.0, []) == []


def test_decide_actions_is_decide_with_the_old_argument_order():
    forecast = [make_hour(i, 62.0) for i in range(12)]
    kwargs = dict(schedule=_every_day(), prefs=Prefs(), comfort_floor=ComfortFloor(min_indoor_f=10),
                  warnings=WarningPrefs())
    assert decide_actions(71.0, forecast, [make_window()], BASE, **kwargs) == decide(
        BASE, _every_day(), 71.0, forecast, None, windows=[make_window()],
        prefs=Prefs(), comfort_floor=ComfortFloor(min_indoor_f=10), warnings=WarningPrefs(),
    )


# ---- Timeline projection ----

def test_timeline_opens_for_the_cool_hours_and_closes_when_it_warms():
    temps = [80.0, 66.0, 62.0, 60.0, 60.0, 72.0, 80.0]
    forecast = [make_hour(i, t) for i, t in enumerate(temps)]
    points = project_timeline(_every_day(), 76.0, forecast, None, windows=[make_window()],
                              comfort_floor=ComfortFloor(min_indoor_f=10))
    assert [p.windows_open for p in points] == [False, True, True, True, True, False, False]
    assert [p.outdoor_f for p in points] == temps
    assert points[0].indoor_f == 76.0
    # Indoor falls while open, and barely moves once closed.
    assert points[4].indoor_f < points[1].indoor_f
    assert abs(points[6].indoor_f - points[5].indoor_f) < 1.0


def test_timeline_stops_at_the_comfort_floor_and_respects_blocked_windows():
    forecast = [make_hour(i, 52.0) for i in range(8)]
    points = project_timeline(_every_day(), 75.0, forecast, None, windows=[make_window()],
                              comfort_floor=ComfortFloor(min_indoor_f=65.0),
                              windows_open_now=True)
    assert points[0].windows_open is True
    assert points[-1].windows_open is False
    # 65 is where the windows shut; closed-house drift then takes it a little lower.
    assert min(p.indoor_f for p in points) > 60.0

    rainy = [make_hour(i, 62.0, rain=90.0) for i in range(4)]
    blocked = project_timeline(None, 75.0, rainy, None, windows=[make_window()],
                               warnings=WarningPrefs(warn_on_rain=True))
    assert not any(p.windows_open for p in blocked)
    assert project_timeline(None, 75.0, [], None) == []


def test_timeline_honours_the_wind_sector_rules():
    windy = [make_hour(i, 62.0, wind_dir=90.0) for i in range(3)]
    sector = WarningPrefs(bad_wind_sector_deg=(60.0, 120.0))
    whole_house = project_timeline(None, 75.0, windy, None, windows=[make_window()],
                                   warnings=sector, comfort_floor=ComfortFloor(min_indoor_f=10))
    per_window = project_timeline(
        None, 75.0, windy, None,
        windows=[make_window(id="east", on_bad=True), make_window(id="west")],
        warnings=sector, comfort_floor=ComfortFloor(min_indoor_f=10),
    )
    assert not any(p.windows_open for p in whole_house)
    assert all(p.windows_open for p in per_window)


# ---- A closed-up house that is already cool enough ----

def test_a_closed_house_at_its_target_is_not_told_to_open():
    forecast = [make_hour(i, 60.0) for i in range(8)]
    rec = _decide(66.0, forecast, [make_window()], target_f=68.0, floor=60.0)
    assert (rec.action, rec.cause) == ("wait_until", "at_target")
    assert rec.reason == "Indoor 66.0°F is already at or below your 68°F target."
    assert rec.open_at is None and rec.eligible_windows == []
    # Exactly at the target counts; a hair over does not.
    assert _decide(68.0, forecast, [make_window()], target_f=68.0, floor=60.0).cause == "at_target"
    assert _decide(68.1, forecast, [make_window()], target_f=68.0, floor=60.0).action == "open"


def test_open_windows_keep_cooling_below_the_target_down_to_the_floor():
    # The target is where cooling starts being worth it, not where it stops:
    # an open house goes on banking cool until the comfort floor.
    forecast = [make_hour(i, 58.0) for i in range(8)]
    windows = [make_window()]
    rec = _decide(66.0, forecast, windows, target_f=68.0, floor=62.0, open_windows=["br_west"])
    assert (rec.action, rec.cause) == ("open", "cooling")
    at_floor = _decide(62.0, forecast, windows, target_f=68.0, floor=62.0, open_windows=["br_west"])
    assert (at_floor.action, at_floor.cause) == ("close", "comfort_floor")


def test_no_reopening_right_after_a_comfort_floor_close():
    # The 6 am flap: closed at the floor, the house drifts up two tenths of
    # a degree, and it is still cold out. That must not be a new OPEN.
    forecast = [make_hour(i, 58.0) for i in range(8)]
    windows = [make_window()]
    closed = _decide(63.9, forecast, windows, target_f=68.0, floor=64.0, open_windows=["br_west"])
    assert (closed.action, closed.cause) == ("close", "comfort_floor")
    for drifted in (64.1, 64.5, 66.0, 67.9):
        rec = _decide(drifted, forecast, windows, target_f=68.0, floor=64.0)
        assert (rec.action, rec.cause) == ("wait_until", "at_target"), drifted


def test_a_floor_set_above_the_target_still_gets_a_margin():
    # A contradictory setup (never below 70, but aim for 65) would otherwise
    # flap around 70.0. The usual margin applies above the floor.
    forecast = [make_hour(i, 60.0) for i in range(8)]
    windows = [make_window()]
    near = _decide(70.5, forecast, windows, target_f=65.0, floor=70.0, hysteresis=2.5)
    assert (near.action, near.cause) == ("wait_until", "at_target")
    assert near.reason == "Indoor 70.5°F is only 0.5°F above your 70°F comfort floor."
    assert _decide(72.5, forecast, windows, target_f=65.0, floor=70.0, hysteresis=2.5).cause == "at_target"
    assert _decide(72.6, forecast, windows, target_f=65.0, floor=70.0, hysteresis=2.5).action == "open"


def test_smoke_now_still_outranks_being_at_the_target():
    forecast = [make_hour(i, 60.0, aqi=180.0) for i in range(4)]
    rec = _decide(66.0, forecast, [make_window()], target_f=68.0, max_aqi=100.0)
    assert (rec.action, rec.cause) == ("close", "air_quality")


def test_timeline_keeps_a_cool_house_closed():
    forecast = [make_hour(i, 58.0) for i in range(6)]
    cool = project_timeline(_every_day(68.0), 66.0, forecast, None, windows=[make_window()],
                            comfort_floor=ComfortFloor(min_indoor_f=60))
    assert [p.windows_open for p in cool] == [False] * 6
    # Already open: the plan keeps going, as decide() does.
    banking = project_timeline(_every_day(68.0), 66.0, forecast, None, windows=[make_window()],
                               comfort_floor=ComfortFloor(min_indoor_f=60), windows_open_now=True)
    assert banking[0].windows_open is True


def test_timeline_does_not_flap_at_the_floor():
    # Cold night, warm house: open, hit the floor, close, and stay closed
    # while the house sits just above it.
    forecast = [make_hour(i, 50.0) for i in range(12)]
    points = project_timeline(_every_day(68.0), 76.0, forecast, None, windows=[make_window()],
                              prefs=Prefs(min_tolerable_outdoor_f=45.0),
                              comfort_floor=ComfortFloor(min_indoor_f=64))
    opened = [p.windows_open for p in points]
    assert opened[0] is True
    first_close = opened.index(False)
    assert not any(opened[first_close:]), opened


# ---- An OPEN sent ahead of time says when ----

def test_format_says_when_if_the_opening_is_still_ahead():
    windows = [Window(id="a", name="Bedroom"), Window(id="b", name="Office")]
    at_ten = BASE + timedelta(hours=2)
    ahead = Decision("open", ["a", "b"], at_ten, None, "Cool at 22:00.")
    assert format_notification(ahead, windows, BASE)[0] == "Open the windows at 22:00"
    some = Decision("open", ["b"], at_ten, None, "Cool at 22:00.")
    assert format_notification(some, windows, BASE)[0] == "Open at 22:00: Office"
    # The body is unchanged.
    assert format_notification(ahead, windows, BASE)[1] == "Cool at 22:00."


def test_format_treats_the_next_ten_minutes_as_now():
    windows = [Window(id="a", name="Bedroom"), Window(id="b", name="Office")]
    both = Decision("open", ["a", "b"], BASE, None, "Cool out.")
    one = Decision("open", ["b"], BASE, None, "Cool out.")
    for minutes_before in (0, 10):
        now = BASE - timedelta(minutes=minutes_before)
        assert format_notification(both, windows, now)[0] == "Open the windows"
        assert format_notification(one, windows, now)[0] == "Open: Office"
    assert format_notification(both, windows, BASE - timedelta(minutes=11))[0] == (
        "Open the windows at 20:00"
    )
    # The hour already started: plainly "now".
    assert format_notification(both, windows, BASE + timedelta(minutes=30))[0] == "Open the windows"


def test_format_without_a_clock_or_an_opening_time_is_the_bare_verb():
    windows = [Window(id="a", name="Bedroom")]
    later = Decision("open", ["a"], BASE + timedelta(hours=2), None, "Cool later.")
    assert format_notification(later, windows)[0] == "Open the windows"
    no_time = Decision("open", ["a"], None, None, "Cool out.")
    assert format_notification(no_time, windows, BASE)[0] == "Open the windows"
    # Closing is never "at": it is always about now.
    close = Decision("close", [], None, BASE + timedelta(hours=2), "Warm.")
    assert format_notification(close, windows, BASE)[0] == "Close the windows"


# ---- a night in progress: what is wrong now comes before what may be fine later ----


NIGHT_8PM = datetime(2024, 6, 15, 20, 0, tzinfo=timezone.utc)      # Saturday


def _forecast(temps, start=NIGHT_8PM, **overrides):
    hours = []
    for i, temp in enumerate(temps):
        fields = dict(
            timestamp=start + timedelta(hours=i), temperature_f=float(temp),
            wind_speed_mph=5.0, wind_gust_mph=5.0, wind_direction_deg=270.0,
            rain_chance_pct=0.0, dew_point_f=45.0, aqi=20.0,
        )
        for key, value in overrides.items():
            fields[key] = value[i] if isinstance(value, list) else value
        hours.append(HourlyForecast(**fields))
    return hours


ONE = [Window(id="w", name="Bedroom")]


@pytest.mark.parametrize("forecast, cause, options", [
    (_forecast([75, 74, 64, 62]), "warmup", {}),
    (_forecast([62] * 4, dew_point_f=[66.0, 66.0, 50.0, 50.0]), "humidity",
     {"gating": Gating(max_dew_point_f=60)}),
    (_forecast([62] * 4, wind_direction_deg=[90.0, 90.0, 270.0, 270.0]), "wind",
     {"warnings": WarningPrefs(bad_wind_sector_deg=(60, 120))}),
    (_forecast([45, 48, 55, 55]), "too_cold", {}),
])
def test_open_windows_are_closed_for_what_is_wrong_now(forecast, cause, options):
    """Good air two hours off used to hide the bad air coming in now."""
    decision = decide(
        NIGHT_8PM, _every_day(), 71.0, forecast, options.pop("gating", None),
        windows=ONE, comfort_floor=ComfortFloor(min_indoor_f=50), open_windows=["w"], **options,
    )
    assert (decision.action, decision.cause) == ("close", cause)


def test_a_degree_too_warm_for_an_hour_gets_nobody_out_of_bed():
    decision = decide(
        NIGHT_8PM, _every_day(), 66.0, _forecast([67, 65, 62, 62]),
        windows=ONE, comfort_floor=ComfortFloor(min_indoor_f=55), open_windows=["w"],
    )
    assert decision.action == "open"
    # The same degree without better to come is worth a close.
    decision = decide(
        NIGHT_8PM, _every_day(), 66.0, _forecast([67, 68, 70, 72]),
        windows=ONE, comfort_floor=ComfortFloor(min_indoor_f=55), open_windows=["w"],
    )
    assert (decision.action, decision.cause) == ("close", "warmup")


def test_the_comfort_floor_needs_no_forecast():
    floor = ComfortFloor(min_indoor_f=62)
    at_floor = decide(NIGHT_8PM, None, 61.8, [], windows=ONE, comfort_floor=floor, open_windows=["w"])
    assert (at_floor.action, at_floor.cause) == ("close", "comfort_floor")
    # Windows shut, or the house still warm: nothing to say.
    for indoor, open_windows in [(61.8, []), (70.0, ["w"])]:
        quiet = decide(
            NIGHT_8PM, None, indoor, [], windows=ONE, comfort_floor=floor, open_windows=open_windows
        )
        assert (quiet.action, quiet.cause) == ("wait_until", "no_forecast")


def test_shut_windows_stay_shut_for_a_very_short_opening():
    seven = NIGHT_8PM.replace(hour=7) + timedelta(days=2)      # Monday; they leave at 07:30.
    options = dict(windows=ONE, comfort_floor=ComfortFloor(min_indoor_f=55))
    shut = decide(seven, _commuter(), 71.0, _forecast([62] * 6, start=seven), **options)
    assert shut.action == "wait_until"
    # Windows that are open already may as well stay open to the end.
    already = decide(
        seven, _commuter(), 71.0, _forecast([62] * 6, start=seven), open_windows=["w"], **options
    )
    assert already.action == "open"


def test_close_by_is_judged_against_the_house_as_it_will_be_then():
    # 75 outside at midnight is cooler than the house is now (78), but not
    # than it will be after four hours of 64-degree air.
    decision = decide(
        NIGHT_8PM, _every_day(70), 78.0, _forecast([66, 64, 64, 64, 75, 77, 80]),
        windows=ONE, comfort_floor=ComfortFloor(min_indoor_f=50),
    )
    assert decision.close_at == NIGHT_8PM + timedelta(hours=4)


def test_close_by_never_names_a_time_that_reads_as_past():
    nine = NIGHT_8PM.replace(hour=9, minute=10)
    decision = decide(
        nine, _every_day(66), 74.0, _forecast([62] * 24, start=nine.replace(minute=0)),
        windows=ONE, comfort_floor=ComfortFloor(min_indoor_f=50),
    )
    assert decision.action == "open"
    # The next morning is 21 hours off: "Close by 06:00" at 09:10 would confuse.
    assert "Close by" not in decision.reason
    assert decision.close_at > nine


def test_a_warm_up_just_before_leaving_gives_the_leave_time():
    monday = NIGHT_8PM + timedelta(days=2)
    options = dict(windows=ONE, comfort_floor=ComfortFloor(min_indoor_f=50))
    near = _forecast([62] * 10 + [72, 76, 80], start=monday)       # Warm from 06:00.
    assert "Close by 07:30" in decide(monday, _commuter(), 74.0, near, **options).reason
    early = _forecast([62] * 8 + [72, 76, 80, 80, 80], start=monday)      # Warm from 04:00.
    assert "Close by 04:00" in decide(monday, _commuter(), 74.0, early, **options).reason


def test_the_evening_goes_by_the_target_for_the_morning():
    schedule = _every_day(72)
    schedule.sun = DaySchedule(target_f=66, home_all_day=True)
    options = dict(windows=ONE, comfort_floor=ComfortFloor(min_indoor_f=55))
    assert target_for(NIGHT_8PM.replace(hour=16, minute=59), schedule) == 72
    assert target_for(NIGHT_8PM.replace(hour=17), schedule) == 66
    evening = decide(NIGHT_8PM, schedule, 70.0, _forecast([60] * 12), **options)
    assert evening.action == "open" and "(target 66°F)" in evening.reason
    nine = NIGHT_8PM.replace(hour=9)
    morning = decide(nine, schedule, 70.0, _forecast([60] * 12, start=nine), **options)
    assert morning.cause == "at_target"


# ---- opening again after a close ----------------------------------------------------


RAIN, GUSTS = WarningPrefs(warn_on_rain=True), WarningPrefs(warn_on_gusts=True)
SECTOR = WarningPrefs(bad_wind_sector_deg=(60, 120))


@pytest.mark.parametrize("cause, near, clear, options", [
    ("air_quality", {"aqi": 95.0}, {"aqi": 89.0}, {"gating": Gating(max_aqi=100)}),
    ("humidity", {"dew_point_f": 59.0}, {"dew_point_f": 57.5}, {"gating": Gating(max_dew_point_f=60)}),
    ("rain", {"rain_chance_pct": 18.0}, {"rain_chance_pct": 14.0}, {"warnings": RAIN}),
    ("gusts", {"wind_gust_mph": 17.0}, {"wind_gust_mph": 15.5}, {"warnings": GUSTS}),
    ("wind", {"wind_direction_deg": 140.0}, {"wind_direction_deg": 150.0}, {"warnings": SECTOR}),
])
def test_opening_again_needs_the_reading_clearly_back_inside_its_limit(cause, near, clear, options):
    """A reading hovering at the limit used to send "close" and "open" turn about."""
    windows = [Window(id="w", name="Bedroom", security=Security.UNSECURE)]

    def action(conditions, closed_for, open_windows=()):
        return decide(
            NIGHT_8PM, _every_day(), 71.0, _forecast([62] * 6, **conditions),
            options.get("gating"), warnings=options.get("warnings"), windows=windows,
            closed_for=closed_for, open_windows=open_windows,
        )

    assert action(near, None).action == "open"          # A first opening: the limit is the limit.
    held = action(near, cause)
    assert held.action != "open"
    if cause not in ("rain", "gusts"):
        assert (held.action, held.cause) == ("close", cause)        # And it says why.
    assert "above" not in held.reason and "inside your blocked sector" not in held.reason
    assert action(clear, cause).action == "open"
    # The margin is for that one reading, and not for windows that are open.
    assert action(near, "comfort_floor").action == "open"
    assert action(near, cause, open_windows=["w"]).action == "open"


def test_a_sector_whose_margin_covers_the_circle_waits_in_any_wind():
    """Blocked from 20 round to 340: with the margin at both ends no direction
    is clear. The two ends must not pass each other and leave a gap."""
    warnings = WarningPrefs(bad_wind_sector_deg=(20.0, 340.0))
    for direction in (0.0, 5.0, 355.0):
        for closed_for, action in ((None, "open"), ("wind", "close")):
            forecast = _forecast([62] * 6, wind_direction_deg=direction)
            decision = decide(
                NIGHT_8PM, _every_day(), 71.0, forecast, None,
                windows=[make_window()], warnings=warnings, closed_for=closed_for,
            )
            assert decision.action == action, (direction, closed_for)


def test_a_close_stops_mattering_after_six_hours():
    state = WindowState(
        "close", NIGHT_8PM, last_close_cause="rain", last_close_at=NIGHT_8PM
    )
    assert recent_close_cause(state, NIGHT_8PM + timedelta(hours=5, minutes=59)) == "rain"
    assert recent_close_cause(state, NIGHT_8PM + timedelta(hours=6)) is None
    assert recent_close_cause(WindowState(), NIGHT_8PM) is None


# ---- advance: an opening that is still ahead, more windows, going out ------------------


OPEN_AT_4PM = Decision(
    "open", ["a", "b"], SAT_2PM + timedelta(hours=2), SAT_2PM + timedelta(hours=14), "", cause="cooling"
)


def test_nothing_is_sent_between_the_notice_and_the_hour_it_named():
    notify, state = advance(OPEN_AT_4PM, None, SAT_2PM, schedule=_every_day())
    assert notify and state.opens_at == SAT_2PM + timedelta(hours=2)
    soon = SAT_2PM + timedelta(minutes=45)
    assert windows_open_now(state, soon) == ()
    for decision in (CLOSE_ALL, OPEN_BOTH, Decision("close", ["a"], None, soon, "", cause="rain")):
        # The windows are shut: there is nothing to close.
        assert advance(decision, state, soon, schedule=_every_day()) == (False, state)
    # From that hour on they are open, and a close is a close.
    four = SAT_2PM + timedelta(hours=2)
    assert windows_open_now(state, four) == ("a", "b")
    assert advance(CLOSE_ALL, state, four, schedule=_every_day())[0] is True


def test_going_out_before_the_announced_hour_does_not_repeat_the_notice():
    # Told at 16:00 to open at 18:00, out at 16:30, taken to be back by 17:00.
    four = datetime(2024, 6, 17, 16, 0, tzinfo=timezone.utc)
    decision = Decision("open", ["a"], four + timedelta(hours=2), None, "", cause="cooling")
    schedule = _commuter(leave_at=time(16, 30))
    _, state = advance(decision, None, four, schedule=schedule)
    five = four + timedelta(hours=1)
    assert advance(decision, state, five, schedule=schedule) == (False, state)


def test_an_opening_within_ten_minutes_counts_as_now():
    soon = replace(OPEN_AT_4PM, open_at=SAT_2PM + timedelta(minutes=10))
    assert advance(soon, None, SAT_2PM, schedule=_every_day())[1].opens_at is None


def test_a_window_that_becomes_safe_later_is_offered_on_its_own():
    bath_open = WindowState("open", SAT_2PM - timedelta(hours=1), ("bath",))
    both = replace(OPEN_AT_4PM, open_at=SAT_2PM, eligible_windows=["bath", "bed"])
    notify, state = advance(both, bath_open, SAT_2PM, schedule=_every_day())
    assert notify and state.open_windows == ("bath", "bed")
    assert news_in(both, bath_open, state).eligible_windows == ["bed"]
    names = [Window(id="bath", name="Bathroom"), Window(id="bed", name="Bedroom")]
    assert format_notification(news_in(both, bath_open, state), names, SAT_2PM)[0] == "Open: Bedroom"
    # Once. And not with only half an hour left of the night.
    assert advance(both, state, SAT_2PM, schedule=_every_day())[0] is False
    ending = replace(both, close_at=SAT_2PM + timedelta(minutes=30))
    assert advance(ending, bath_open, SAT_2PM, schedule=_every_day())[0] is False


def test_a_first_open_is_passed_on_whole():
    notify, state = advance(OPEN_BOTH, WindowState(), SAT_2PM, schedule=_every_day())
    assert notify and news_in(OPEN_BOTH, WindowState(), state) == OPEN_BOTH


def test_a_routine_close_long_before_leaving_is_still_sent():
    # Monday 03:00; they leave at 07:30. Four hours of warm air is not
    # something to leave for the way out.
    three = datetime(2024, 6, 17, 3, 0, tzinfo=timezone.utc)
    opened = WindowState("open", three - timedelta(hours=5), ("a",))
    assert advance(CLOSE_ALL, opened, three, schedule=_commuter())[0] is True
    assert should_notify(CLOSE_ALL, "open", three, schedule=_commuter()) is True
    six = three.replace(hour=6)
    assert advance(CLOSE_ALL, opened, six, schedule=_commuter())[0] is False
    assert should_notify(CLOSE_ALL, "open", six, schedule=_commuter()) is False


@pytest.mark.parametrize("leave_at, hour, told", [
    (time(7, 30), 7, True), (time(7, 30), 8, False), (time(7, 30), 15, False),
    (time(7, 30), 16, True),            # Eight hours on.
    (time(12, 0), 16, False), (time(12, 0), 17, True),      # The evening.
    (time(16, 30), 16, True), (time(16, 30), 18, True),     # Back for the evening either way.
    (time(18, 0), 20, False),           # Night shift.
])
def test_nobody_is_told_to_open_while_they_are_out(leave_at, hour, told):
    now = datetime(2024, 6, 17, hour, 0, tzinfo=timezone.utc)       # Monday
    decision = Decision("open", ["a"], now, None, "", cause="cooling")
    assert advance(decision, None, now, schedule=_commuter(leave_at=leave_at))[0] is told


def test_an_outage_does_not_end_the_time_they_are_away():
    left = datetime(2024, 6, 17, 7, 30, tzinfo=timezone.utc)
    away = WindowState("close", left, (), left)
    nothing = Decision("wait_until", [], None, None, "", cause="no_forecast")
    noon = left.replace(hour=12, minute=0)
    assert advance(nothing, away, noon, schedule=_commuter()) == (False, away)
    # Any other answer means that cooling window is over.
    other = Decision("wait_until", [], None, None, "", cause="not_useful")
    assert advance(other, away, noon, schedule=_commuter())[1].away_since is None


# ---- a typed-in reading, hours later ------------------------------------------------------


OPENED = WindowState("open", NIGHT_8PM, ("w",))
TYPED = IndoorEstimate(76.0, NIGHT_8PM, 76.0, "typed at eight")


def _track(previous, state, now, outdoor_f, typed_f=76.0, typed_at="typed at eight"):
    return track_indoor(previous, typed_f, typed_at, state, now, outdoor_f)


def test_with_the_windows_open_the_estimate_follows_the_air():
    estimate, seen = TYPED, []
    for quarter in range(1, 25):
        estimate = _track(estimate, OPENED, NIGHT_8PM + timedelta(minutes=15 * quarter), 60.0)
        seen.append(estimate.temperature_f)
    assert seen == sorted(seen, reverse=True)
    # The same curve the close time is worked out from, however often it's polled.
    assert seen[-1] == pytest.approx(60 + 16 * math.exp(-0.6 * 6))
    once = _track(TYPED, OPENED, NIGHT_8PM + timedelta(hours=6), 60.0)
    assert once.temperature_f == pytest.approx(seen[-1])


def test_the_estimate_waits_for_the_announced_hour():
    state = replace(OPENED, opens_at=NIGHT_8PM + timedelta(hours=2))
    assert _track(TYPED, state, NIGHT_8PM + timedelta(hours=1), 60.0).temperature_f == 76.0
    later = _track(TYPED, state, NIGHT_8PM + timedelta(hours=3), 60.0)
    assert later.temperature_f == pytest.approx(60 + 16 * math.exp(-0.6))


def test_a_shut_house_holds_overnight_and_warms_up_by_the_evening():
    shut = WindowState("close", NIGHT_8PM, ())
    cooled = IndoorEstimate(62.0, NIGHT_8PM + timedelta(hours=9), 76.0, "typed at eight")   # 05:00
    assert _track(cooled, shut, cooled.at + timedelta(hours=3), 58.0).temperature_f == 62.0
    evening = _track(cooled, shut, cooled.at + timedelta(hours=14), 80.0)       # 19:00
    assert 68.0 < evening.temperature_f < 76.0
    # Never above what the person said, however hot it gets.
    hot = _track(cooled, shut, cooled.at + timedelta(hours=14), 110.0)
    assert hot.temperature_f == 76.0


def test_a_new_reading_starts_over_and_an_old_estimate_is_dropped():
    cooled = IndoorEstimate(62.0, NIGHT_8PM, 76.0, "typed at eight")
    now = NIGHT_8PM + timedelta(minutes=15)
    assert _track(cooled, OPENED, now, 60.0, typed_at="typed at nine").temperature_f == 76.0
    assert _track(cooled, OPENED, now, 60.0, typed_f=70.0).temperature_f == 70.0
    assert _track(cooled, OPENED, NIGHT_8PM + timedelta(hours=25), 60.0).temperature_f == 76.0
    assert _track(None, OPENED, now, 60.0).temperature_f == 76.0


def test_without_weather_the_estimate_waits_and_then_catches_up():
    halfway = _track(TYPED, OPENED, NIGHT_8PM + timedelta(hours=1), None)
    assert halfway == TYPED
    caught_up = _track(halfway, OPENED, NIGHT_8PM + timedelta(hours=2), 60.0)
    assert caught_up.temperature_f == pytest.approx(60 + 16 * math.exp(-1.2))


def test_the_reading_is_used_as_typed_until_the_estimate_has_clearly_moved():
    assert indoor_to_use(replace(TYPED, temperature_f=75.6)) == (76.0, False)
    assert indoor_to_use(replace(TYPED, temperature_f=75.4)) == (75.4, True)


@pytest.mark.parametrize("indoor, floor, open_windows, forecast", [
    (71.43, 55, [], [60] * 8), (59.61, 60, ["w"], [55] * 8), (66.43, 55, ["w"], [75] * 8),
    (64.37, 55, [], [55] * 8), (71.43, 70, [], [55] * 8),
])
def test_an_estimate_is_never_quoted_to_a_decimal(indoor, floor, open_windows, forecast):
    decision = decide(
        NIGHT_8PM, _every_day(), indoor, _forecast(forecast), windows=ONE,
        comfort_floor=ComfortFloor(min_indoor_f=floor), open_windows=open_windows,
        indoor_is_estimate=True,
    )
    assert f"about {indoor:.0f}°F" in decision.reason, decision.reason
    assert f"{indoor:.1f}" not in decision.reason
