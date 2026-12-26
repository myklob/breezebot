"""Property-based tests: the engine holds its promises for *any* sane input."""
from __future__ import annotations

import ast
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

import nightcool.engine as engine_module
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
    Decision,
    HourlyForecast,
    WindowState,
    advance,
    decide,
    opening_is_ahead,
    project_timeline,
)


def _finite(lo: float, hi: float) -> st.SearchStrategy[float]:
    return st.floats(min_value=lo, max_value=hi, allow_nan=False, allow_infinity=False)


times = st.builds(time, st.integers(0, 23), st.integers(0, 59))
days = st.builds(
    DaySchedule,
    target_f=_finite(55, 85),
    leave_at=st.none() | times,
    home_all_day=st.booleans(),
)
schedules = st.builds(
    DailySchedule, mon=days, tue=days, wed=days, thu=days, fri=days, sat=days, sun=days
)
prefs_s = st.builds(
    Prefs,
    hysteresis_f=_finite(0, 10),
    min_tolerable_outdoor_f=_finite(20, 70),
    quiet_hours_start=times,
    quiet_hours_end=times,
)
_bearing = st.floats(min_value=0, max_value=360, exclude_max=True, allow_nan=False)
sectors = st.none() | st.tuples(_bearing, _bearing)
warnings_s = st.builds(
    WarningPrefs,
    warn_on_rain=st.booleans(),
    max_rain_chance_pct=_finite(0, 100),
    warn_on_gusts=st.booleans(),
    max_gust_mph=_finite(0, 60),
    bad_wind_sector_deg=sectors,
)
gating_s = st.builds(
    Gating,
    max_dew_point_f=st.none() | _finite(30, 80),
    max_aqi=st.none() | _finite(0, 500),
)
window_ids = ["a", "b", "c", "d"]


@st.composite
def windows_s(draw) -> list[Window]:
    count = draw(st.integers(0, 4))
    return [
        Window(
            id=window_ids[i],
            name=f"Window {window_ids[i]}",
            exposure=draw(st.sampled_from(list(Exposure))),
            security=draw(st.sampled_from(list(Security))),
            on_bad_wind_sector=draw(st.booleans()),
        )
        for i in range(count)
    ]


starts = st.datetimes(
    min_value=datetime(2020, 1, 1), max_value=datetime(2035, 1, 1)
).map(lambda d: d.replace(second=0, microsecond=0))
offsets = st.integers(-12 * 60, 14 * 60)


@st.composite
def clocks(draw) -> tuple[datetime, list[HourlyForecast]]:
    """A `now` and an hourly forecast starting at the top of that hour."""
    tz = timezone(timedelta(minutes=draw(offsets)))
    now = draw(starts).replace(tzinfo=tz)
    top = now.replace(minute=0)
    count = draw(st.integers(0, 14))
    hours = [
        HourlyForecast(
            timestamp=top + timedelta(hours=i),
            temperature_f=draw(_finite(-20, 120)),
            wind_speed_mph=draw(_finite(0, 60)),
            wind_gust_mph=draw(_finite(0, 90)),
            wind_direction_deg=draw(_finite(0, 360)),
            rain_chance_pct=draw(_finite(0, 100)),
            dew_point_f=draw(st.none() | _finite(-20, 90)),
            aqi=draw(st.none() | _finite(0, 500)),
        )
        for i in range(count)
    ]
    return now, hours


@settings(max_examples=300, deadline=None)
@given(
    clock=clocks(),
    schedule=schedules,
    indoor=_finite(40, 100),
    gating=gating_s,
    windows=windows_s(),
    prefs=prefs_s,
    floor=_finite(40, 80),
    warnings=warnings_s,
    open_subset=st.sets(st.sampled_from(window_ids)),
)
def test_decision_is_always_well_formed(
    clock, schedule, indoor, gating, windows, prefs, floor, warnings, open_subset
):
    now, outdoor = clock
    decision = decide(
        now, schedule, indoor, outdoor, gating,
        windows=windows, prefs=prefs, comfort_floor=ComfortFloor(min_indoor_f=floor),
        warnings=warnings, open_windows=open_subset,
    )
    known = {w.id for w in windows}

    assert decision.action in ("open", "close", "wait_until")
    assert decision.reason
    assert decision.cause
    assert set(decision.eligible_windows) <= known

    if decision.action == "open":
        assert decision.eligible_windows, "an OPEN must name at least one window"
        assert decision.open_at is not None and decision.close_at is not None
        assert decision.close_at > decision.open_at
        assert decision.open_at - now <= timedelta(hours=2)
        assert indoor > floor
        opening = next(h for h in outdoor if h.timestamp == decision.open_at)
        # Never open onto air that's over a gate that is switched on.
        if gating.max_aqi is not None and opening.aqi is not None:
            assert opening.aqi <= gating.max_aqi
        if gating.max_dew_point_f is not None and opening.dew_point_f is not None:
            assert opening.dew_point_f <= gating.max_dew_point_f
        assert opening.temperature_f >= prefs.min_tolerable_outdoor_f
        assert opening.temperature_f <= indoor
    elif decision.action == "close":
        assert decision.close_at == now
        # A partial close only ever names windows that were open.
        assert set(decision.eligible_windows) <= open_subset
    else:
        assert decision.close_at is None

    if indoor <= floor and outdoor:
        assert decision.action == "close"

    # Pure: the same inputs give the same answer.
    again = decide(
        now, schedule, indoor, outdoor, gating,
        windows=windows, prefs=prefs, comfort_floor=ComfortFloor(min_indoor_f=floor),
        warnings=warnings, open_windows=open_subset,
    )
    assert again == decision


actions = st.sampled_from(["open", "close", "wait_until", "summary"])
causes = st.sampled_from(
    [None, "cooling", "warmup", "rain", "air_quality", "comfort_floor", "no_forecast"]
)
window_subsets = st.lists(st.sampled_from(window_ids), unique=True)


@st.composite
def states(draw, now: datetime) -> WindowState:
    last_action = draw(st.sampled_from([None, "open", "close"]))
    back = timedelta(minutes=draw(st.integers(0, 6 * 24 * 60)))
    return WindowState(
        last_action=last_action,
        last_action_at=draw(st.none() | st.just(now - back)),
        open_windows=tuple(draw(window_subsets)) if last_action == "open" else (),
        away_since=draw(st.none() | st.just(now - back)),
        opens_at=(
            draw(st.none() | st.just(now + timedelta(minutes=draw(st.integers(-120, 120)))))
            if last_action == "open" else None
        ),
        last_close_cause=draw(st.sampled_from([None, "rain", "air_quality"])),
        last_close_at=draw(st.none() | st.just(now - back)),
    )


@settings(max_examples=300, deadline=None)
@given(data=st.data(), schedule=schedules, prefs=prefs_s, action=actions, cause=causes,
       windows=window_subsets, start=starts, offset=offsets)
def test_advance_never_notifies_without_cause(
    data, schedule, prefs, action, cause, windows, start, offset
):
    now = start.replace(tzinfo=timezone(timedelta(minutes=offset)))
    state = data.draw(states(now))
    decision = Decision(action, windows, None, None, "because", cause=cause)
    notify, new_state = advance(decision, state, now, schedule=schedule, prefs=prefs)

    assert new_state.last_action in (None, "open", "close")
    if action in ("wait_until", "summary") or cause == "no_forecast":
        assert notify is False
    if opening_is_ahead(state, now):
        # They've been told when. Nothing more until then.
        assert notify is False
    if notify:
        assert action in ("open", "close")
        if action == "open":
            assert new_state.last_action == "open"
            assert set(windows) <= set(new_state.open_windows)
            assert set(new_state.open_windows) <= set(windows) | set(state.open_windows)
        else:
            # A CLOSE is only news to someone who was told to open.
            assert set(new_state.open_windows) < set(state.open_windows) or (
                new_state.last_action == "close"
            )
    if new_state.last_action != "open":
        assert new_state.open_windows == ()
    # Telling the user the same thing again is never news.
    notify_again, final = advance(decision, new_state, now, schedule=schedule, prefs=prefs)
    assert notify_again is False
    assert final == new_state


@settings(max_examples=150, deadline=None)
@given(clock=clocks(), schedule=schedules, indoor=_finite(40, 100), gating=gating_s,
       windows=windows_s(), prefs=prefs_s, floor=_finite(40, 80), warnings=warnings_s,
       open_now=st.booleans())
def test_timeline_matches_the_forecast_and_stays_between_extremes(
    clock, schedule, indoor, gating, windows, prefs, floor, warnings, open_now
):
    _, outdoor = clock
    points = project_timeline(
        schedule, indoor, outdoor, gating, windows=windows, prefs=prefs,
        comfort_floor=ComfortFloor(min_indoor_f=floor), warnings=warnings,
        windows_open_now=open_now,
    )
    assert [p.timestamp for p in points] == [h.timestamp for h in outdoor]
    if outdoor:
        low = min(indoor, *(h.temperature_f for h in outdoor))
        high = max(indoor, *(h.temperature_f for h in outdoor))
        for p in points:
            # Relaxing toward outdoor can never overshoot either extreme.
            assert low - 1e-6 <= p.indoor_f <= high + 1e-6
            if p.windows_open:
                assert windows, "windows can't be open in a house with none"


# ---- The engine stays pure ----

ALLOWED_IMPORTS = {"__future__", "math", "dataclasses", "datetime", "typing", "models"}
FORBIDDEN_NAMES = {"open", "print", "input", "exec", "eval", "__import__"}


def test_engine_imports_nothing_that_does_io():
    tree = ast.parse(Path(engine_module.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= ALLOWED_IMPORTS, f"unexpected imports: {imported - ALLOWED_IMPORTS}"


def test_engine_never_reads_the_clock_or_touches_the_outside_world():
    tree = ast.parse(Path(engine_module.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                assert func.id not in FORBIDDEN_NAMES, f"engine calls {func.id}()"
            if isinstance(func, ast.Attribute):
                assert func.attr not in ("now", "utcnow", "today"), (
                    f"engine reads the clock via .{func.attr}()"
                )


def test_models_module_is_pure_too():
    import nightcool.models as models_module

    tree = ast.parse(Path(models_module.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "datetime", "enum", "typing", "pydantic"}
