"""Tests for the decision engine."""
from __future__ import annotations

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
    Recommendation,
    WindowState,
    advance,
    decide,
    decide_actions,
    format_notification,
    is_quiet_hours,
    predict_indoor_path,
    project_timeline,
    should_notify,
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
    assert state == WindowState("close", later, (), None)


def test_advance_partial_close_keeps_the_rest_open():
    opened = WindowState("open", SAT_2PM, ("a", "b"))
    close_a = Decision("close", ["a"], None, SAT_2PM, "", cause="rain")
    notify, state = advance(close_a, opened, SAT_2PM + timedelta(hours=1), schedule=_every_day())
    assert notify is True
    assert state == WindowState("open", SAT_2PM, ("b",), None)
    # Asking again for the same window is not news.
    assert advance(close_a, state, SAT_2PM + timedelta(hours=2), schedule=_every_day()) == (
        False, state
    )


def test_advance_partial_close_of_the_last_window_is_a_full_close():
    opened = WindowState("open", SAT_2PM, ("a",))
    close_a = Decision("close", ["a"], None, SAT_2PM, "", cause="rain")
    later = SAT_2PM + timedelta(hours=1)
    assert advance(close_a, opened, later, schedule=_every_day()) == (
        True, WindowState("close", later, (), None)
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
