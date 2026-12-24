"""Comfort presets: the table, applying one, and recognising one."""
from __future__ import annotations

from datetime import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from nightcool.config import AppConfig
from nightcool.models import WEEKDAY_KEYS, ComfortFloor, DailySchedule, DaySchedule, Prefs
from nightcool.presets import (
    DEFAULT_PRESET,
    PRESETS,
    apply_preset,
    get_preset,
    matching_preset,
)


NUMERIC_PRESETS = [key for key, preset in PRESETS.items() if preset.target_f is not None]


def _commuter_schedule() -> DailySchedule:
    weekday = DaySchedule(target_f=66.0, leave_at=time(7, 30))
    return DailySchedule(
        mon=weekday, tue=weekday, wed=weekday, thu=weekday,
        fri=DaySchedule(target_f=67.0, leave_at=time(8, 15)),
        sat=DaySchedule(target_f=64.0, home_all_day=True),
        sun=DaySchedule(target_f=64.0, home_all_day=True),
    )


def test_the_four_presets_from_the_plan_exist():
    assert list(PRESETS) == ["comfort_first", "energy_saver", "cool_sleeper", "custom"]
    assert all(preset.key == key for key, preset in PRESETS.items())


def test_headline_numbers():
    # ASHRAE 55 band; DOE 68 °F; 65 °F overnight.
    assert PRESETS["comfort_first"].band_f == (70.0, 74.0)
    assert PRESETS["energy_saver"].target_f == 68.0
    assert PRESETS["cool_sleeper"].target_f == 65.0


def test_default_preset_is_a_real_numeric_preset():
    assert DEFAULT_PRESET in NUMERIC_PRESETS


@pytest.mark.parametrize("key", NUMERIC_PRESETS)
def test_preset_numbers_make_a_workable_night(key):
    """A floor above the target would close the windows before the target is
    reached; an outdoor minimum above the floor would never let cool air in."""
    preset = PRESETS[key]
    assert preset.min_tolerable_outdoor_f < preset.min_indoor_f < preset.target_f
    low, high = preset.band_f
    assert low <= preset.target_f <= high
    assert preset.name and preset.tagline and preset.description


def test_custom_preset_has_no_numbers():
    custom = PRESETS["custom"]
    assert (custom.target_f, custom.min_indoor_f, custom.min_tolerable_outdoor_f, custom.band_f) == (
        None, None, None, None,
    )


def test_get_preset_returns_the_entry():
    assert get_preset("cool_sleeper") is PRESETS["cool_sleeper"]


def test_unknown_preset_error_lists_the_choices():
    with pytest.raises(KeyError) as excinfo:
        get_preset("arctic")
    message = excinfo.value.args[0]
    assert "arctic" in message
    for key in PRESETS:
        assert key in message


@pytest.mark.parametrize("key", NUMERIC_PRESETS)
def test_apply_sets_target_floor_and_outdoor_minimum(key):
    preset = PRESETS[key]
    schedule, floor, prefs = apply_preset(key, _commuter_schedule(), ComfortFloor(), Prefs())

    assert {getattr(schedule, day).target_f for day in WEEKDAY_KEYS} == {preset.target_f}
    assert floor.min_indoor_f == preset.min_indoor_f
    assert prefs.min_tolerable_outdoor_f == preset.min_tolerable_outdoor_f


def test_apply_keeps_the_routine_and_everything_else():
    before = _commuter_schedule()
    prefs_before = Prefs(hysteresis_f=3.5, quiet_hours_start=time(21, 0), quiet_hours_end=time(7, 0))

    schedule, _, prefs = apply_preset("cool_sleeper", before, ComfortFloor(), prefs_before)

    for day in WEEKDAY_KEYS:
        assert getattr(schedule, day).leave_at == getattr(before, day).leave_at
        assert getattr(schedule, day).home_all_day == getattr(before, day).home_all_day
    assert schedule.fri.leave_at == time(8, 15)
    assert (prefs.hysteresis_f, prefs.quiet_hours_start, prefs.quiet_hours_end) == (
        3.5, time(21, 0), time(7, 0),
    )


def test_apply_does_not_modify_its_inputs():
    schedule, floor, prefs = _commuter_schedule(), ComfortFloor(min_indoor_f=61.0), Prefs()
    snapshot = (schedule.model_copy(deep=True), floor.model_copy(), prefs.model_copy())

    apply_preset("comfort_first", schedule, floor, prefs)

    assert (schedule, floor, prefs) == snapshot


def test_apply_gives_each_day_its_own_settings():
    """Changing Monday afterwards must not change the rest of the week."""
    schedule, _, _ = apply_preset("energy_saver", AppConfig().schedule, ComfortFloor(), Prefs())
    schedule.mon.target_f = 80.0
    assert schedule.tue.target_f == PRESETS["energy_saver"].target_f


def test_custom_changes_nothing():
    schedule, floor, prefs = _commuter_schedule(), ComfortFloor(min_indoor_f=61.0), Prefs()
    assert apply_preset("custom", schedule, floor, prefs) == (schedule, floor, prefs)


def test_apply_unknown_preset_raises():
    with pytest.raises(KeyError, match="unknown preset"):
        apply_preset("arctic", DailySchedule(), ComfortFloor(), Prefs())


@pytest.mark.parametrize("key", NUMERIC_PRESETS)
def test_applied_preset_is_recognised(key):
    assert matching_preset(*apply_preset(key, _commuter_schedule(), ComfortFloor(), Prefs())) == key


def test_hand_tuned_settings_are_custom():
    assert matching_preset(_commuter_schedule(), ComfortFloor(), Prefs()) == "custom"


@pytest.mark.parametrize("key", NUMERIC_PRESETS)
def test_any_single_edit_after_a_preset_makes_it_custom(key):
    schedule, floor, prefs = apply_preset(key, DailySchedule(), ComfortFloor(), Prefs())

    one_day_off = schedule.model_copy(deep=True)
    one_day_off.wed = one_day_off.wed.model_copy(update={"target_f": schedule.wed.target_f + 1})
    assert matching_preset(one_day_off, floor, prefs) == "custom"

    other_floor = floor.model_copy(update={"min_indoor_f": floor.min_indoor_f - 1})
    assert matching_preset(schedule, other_floor, prefs) == "custom"

    other_minimum = prefs.model_copy(
        update={"min_tolerable_outdoor_f": prefs.min_tolerable_outdoor_f + 2}
    )
    assert matching_preset(schedule, floor, other_minimum) == "custom"


def test_edits_that_presets_do_not_cover_keep_the_preset():
    schedule, floor, prefs = apply_preset("comfort_first", DailySchedule(), ComfortFloor(), Prefs())
    schedule.mon = schedule.mon.model_copy(update={"leave_at": time(9, 0)})
    prefs = prefs.model_copy(update={"hysteresis_f": 4.0, "quiet_hours_end": time(7, 0)})
    assert matching_preset(schedule, floor, prefs) == "comfort_first"


@given(
    first=st.sampled_from(NUMERIC_PRESETS),
    second=st.sampled_from(list(PRESETS)),
    targets=st.lists(st.floats(min_value=50, max_value=90), min_size=7, max_size=7),
)
def test_last_numeric_preset_applied_wins_whatever_came_before(first, second, targets):
    schedule = DailySchedule(
        **{day: DaySchedule(target_f=t) for day, t in zip(WEEKDAY_KEYS, targets)}
    )
    settings = apply_preset(first, schedule, ComfortFloor(), Prefs())
    settings = apply_preset(second, *settings)
    expected = first if second == "custom" else second
    assert matching_preset(*settings) == expected
