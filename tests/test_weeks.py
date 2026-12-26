"""Weeks of polls in many climates, through the engine's pure functions.

`test_nights.py` runs the real loop with a live thermometer. Most people
don't have one: they type the temperature in once and get on with their
lives. Here the engine only ever gets that one number (or a sensor, for
comparison), while a hidden house, which the test can see and the engine
can't, warms and cools and has its windows opened and closed as told.
"""
from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

import pytest

from nightcool.engine import (
    Decision,
    HourlyForecast,
    IndoorEstimate,
    WindowState,
    advance,
    decide,
    indoor_to_use,
    news_in,
    recent_close_cause,
    track_indoor,
    windows_open_now,
)
from nightcool.models import (
    WEEKDAY_KEYS,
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
from nightcool.presets import apply_preset

from .conftest import DENVER

START = datetime(2026, 7, 11, 18, 0, tzinfo=DENVER)     # A Saturday
POLL = timedelta(minutes=15)
DAYS = 10

CLIMATES = {                # Typical overnight low and afternoon high, °F.
    "dry": (58, 88), "warm": (64, 94), "mild": (60, 82), "coast": (54, 72), "hot": (72, 98),
}
PRESET_KEYS = ["comfort_first", "energy_saver", "cool_sleeper"]
ONE_WINDOW = [Window(id="all", name="All windows", security=Security.UNSECURE)]


class Weather:
    """Hourly weather for the whole run: a daily cycle with some noise.

    `near` = (field, value, spread) makes one other reading hover around a
    value, which is how a limit gets crossed again and again.
    """

    def __init__(self, low: float, high: float, seed: int, near: tuple[str, float, float] | None = None):
        rng = random.Random(seed)
        self.first = START.replace(hour=0)
        self.near = near
        self.temps: list[float] = []
        self.nears: list[float] = []
        wander = day = 0.0
        for i in range(24 * (DAYS + 3)):
            if i % 24 == 0:
                day = rng.gauss(0, 3)
            wander = 0.7 * wander + rng.gauss(0, 1.2)
            cycle = math.cos((i % 24 - 16) / 24 * 2 * math.pi)
            self.temps.append(round((low + high) / 2 + (high - low) / 2 * cycle + wander + day))
            self.nears.append(max(0, round(near[1] + rng.gauss(0, near[2]))) if near else 0)

    def forecast(self, now: datetime) -> list[HourlyForecast]:
        top = now.replace(minute=0)
        at = int((now - self.first).total_seconds() // 3600)
        hours = []
        for k in range(24):
            fields = dict(
                wind_speed_mph=5.0, wind_gust_mph=8.0, wind_direction_deg=270.0,
                rain_chance_pct=0.0, dew_point_f=45.0, aqi=None,
            )
            if self.near:
                # Air quality is one reading for the whole forecast; the rest are hourly.
                fields[self.near[0]] = self.nears[at if self.near[0] == "aqi" else at + k]
            hours.append(HourlyForecast(top + timedelta(hours=k), self.temps[at + k], **fields))
        return hours


@dataclass
class Week:
    told: list[tuple[datetime, Decision]] = field(default_factory=list)
    hours_under_floor: dict[str, float] = field(default_factory=lambda: defaultdict(float))

    def by_night(self) -> dict[str, list[tuple[datetime, Decision]]]:
        nights = defaultdict(list)
        for at, news in self.told:
            nights[night_of(at)].append((at, news))
        return nights

    def nights_opened(self) -> set[str]:
        return {night_of(at) for at, news in self.told if news.action == "open"}


def night_of(at: datetime) -> str:
    return f"{at - timedelta(hours=12):%m-%d}"


def week(leave_at: time | None) -> DailySchedule:
    workday = DaySchedule(target_f=72, leave_at=leave_at, home_all_day=leave_at is None)
    weekend = DaySchedule(target_f=72, home_all_day=True)
    return DailySchedule(**{k: weekend if k in ("sat", "sun") else workday for k in WEEKDAY_KEYS})


def live(
    weather: Weather, preset: str, *, typed: bool, leave_at: time | None = None,
    held_by_ac_at: float | None = None, windows=ONE_WINDOW, gating=None, warnings=None,
) -> Week:
    schedule, floor, prefs = apply_preset(preset, week(leave_at), ComfortFloor(), Prefs())
    house_f = typed_f = held_by_ac_at or 78.0
    estimate: IndoorEstimate | None = None
    state = WindowState()
    open_now: set[str] = set()
    to_open: tuple[datetime, set[str]] | None = None
    out = Week()
    now = START
    while now < START + timedelta(days=DAYS):
        forecast = weather.forecast(now)
        outdoor_f = forecast[0].temperature_f
        if typed:
            estimate = track_indoor(estimate, typed_f, "saturday", state, now, outdoor_f)
            indoor_f, is_estimate = indoor_to_use(estimate)
        else:
            indoor_f, is_estimate = round(house_f, 1), False
        decision = decide(
            now, schedule, indoor_f, forecast, gating, windows=windows, prefs=prefs,
            comfort_floor=floor, warnings=warnings, open_windows=windows_open_now(state, now),
            closed_for=recent_close_cause(state, now), indoor_is_estimate=is_estimate,
        )
        notify, after = advance(decision, state, now, schedule=schedule, prefs=prefs)
        if notify:
            news = news_in(decision, state, after)
            out.told.append((now, news))
            if news.action == "open":
                to_open = (max(now, news.open_at), set(news.eligible_windows))
            else:
                open_now -= set(news.eligible_windows) or open_now
                to_open = None
        state = after

        # The person does as they're told, and shuts up when they leave.
        if to_open and now >= to_open[0]:
            open_now |= to_open[1]
            to_open = None
        row = schedule.for_weekday(now.weekday())
        if row.leave_at and now.time() <= row.leave_at < (now + POLL).time():
            open_now, to_open = set(), None
        if open_now:
            rate = 0.6 * len(open_now) / len(windows)
            house_f = outdoor_f + (house_f - outdoor_f) * math.exp(-rate / 4)
            if house_f < floor.min_indoor_f - 0.5:
                out.hours_under_floor[night_of(now)] += 0.25
        else:
            sun_and_people = 0.6 if 9 <= now.hour < 18 else 0.1
            house_f = outdoor_f + (house_f - outdoor_f) * math.exp(-0.05 / 4) + sun_and_people / 4
            if held_by_ac_at:
                house_f = min(house_f, held_by_ac_at)
        now += POLL
    return out


@pytest.mark.parametrize("held_by_ac_at", [None, 74.0], ids=["no ac", "ac"])
@pytest.mark.parametrize("leave_at", [None, time(7, 30)], ids=["home", "commuter"])
@pytest.mark.parametrize("preset", PRESET_KEYS)
@pytest.mark.parametrize("climate", ["dry", "warm", "mild"])
def test_a_reading_typed_once_does_nearly_as_well_as_a_sensor(climate, preset, leave_at, held_by_ac_at):
    weather = Weather(*CLIMATES[climate], seed=1)
    options = dict(leave_at=leave_at, held_by_ac_at=held_by_ac_at)
    sensor = live(weather, preset, typed=False, **options)
    typed = live(weather, preset, typed=True, **options)

    # Tonight's opening is still announced, evening after evening.
    assert len(sensor.nights_opened()) >= 6
    assert len(sensor.nights_opened() - typed.nights_opened()) <= 1
    # No pestering, and in particular no "open" again at dawn.
    assert max(len(told) for told in typed.by_night().values()) <= 2
    # The worst case is a house held just above its target, where the sensor
    # sees a few cool mornings aren't worth it: three of them in ten days.
    assert len(typed.told) <= len(sensor.told) + 6
    # And the real house isn't left cooling long after it reached its floor.
    assert max(typed.hours_under_floor.values(), default=0) <= 1.5


@pytest.mark.parametrize("climate", CLIMATES)
@pytest.mark.parametrize("preset", PRESET_KEYS)
@pytest.mark.parametrize("typed", [False, True], ids=["sensor", "typed"])
def test_a_plain_night_is_an_open_and_a_close(climate, preset, typed):
    for seed in (1, 2):
        nights = live(Weather(*CLIMATES[climate], seed=seed), preset, typed=typed).by_night()
        assert nights or climate == "hot"        # Some hot weeks have no cool nights.
        for told in nights.values():
            actions = [news.action for _, news in told]
            # Turn about, starting with an open.
            assert actions[::2] == ["open"] * len(actions[::2]), told
            assert actions[1::2] == ["close"] * len(actions[1::2]), told
        busy = [told for told in nights.values() if len(told) > 2]
        assert len(busy) <= 1, busy


RAIN = WarningPrefs(warn_on_rain=True)
BESIDE_THE_BATH = [
    Window(id="bed", name="Bedroom", on_bad_wind_sector=True),
    Window(id="bath", name="Bathroom", exposure=Exposure.TILED),
]


@pytest.mark.parametrize("near, options", [
    (("aqi", 100, 5), dict(gating=Gating(max_aqi=100))),
    (("aqi", 95, 20), dict(gating=Gating(max_aqi=100))),
    (("dew_point_f", 60, 1.5), dict(gating=Gating(max_dew_point_f=60))),
    (("rain_chance_pct", 18, 6), dict(warnings=RAIN)),
    (("rain_chance_pct", 18, 6), dict(warnings=RAIN, windows=BESIDE_THE_BATH)),
    (("wind_gust_mph", 17, 3), dict(warnings=WarningPrefs(warn_on_gusts=True))),
    (("wind_direction_deg", 280, 20), dict(warnings=WarningPrefs(bad_wind_sector_deg=(180, 270)))),
    (("wind_direction_deg", 280, 20),
     dict(warnings=WarningPrefs(bad_wind_sector_deg=(180, 270)), windows=BESIDE_THE_BATH)),
], ids=["aqi", "aqi wide", "dew point", "rain", "rain, two windows", "gusts", "wind", "wind, one side"])
@pytest.mark.parametrize("typed", [False, True], ids=["sensor", "typed"])
def test_a_reading_that_hovers_at_its_limit_does_not_ring_the_phone_all_night(near, options, typed):
    """The hardest case for each limit: it's crossed again and again, at random."""
    counts = []
    for seed in range(3):
        told = live(Weather(58, 86, seed=seed, near=near), "comfort_first", typed=typed, **options)
        for messages in told.by_night().values():
            counts.append(len(messages))
            opened_for = [max(at, news.open_at) for at, news in messages if news.action == "open"]
            assert len(set(opened_for)) == len(opened_for), messages
    # Two spells of good air in a night, each with its close, at the very worst.
    assert max(counts) <= 4
