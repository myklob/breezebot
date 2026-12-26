"""Whole nights through the real poll loop.

The unit tests ask the engine one question at a time. These run the loop
every 15 minutes for several days against a house that warms and cools, with
someone in it who does what the notifications say, and then look at what
that person's phone received.

Here the house has a live thermometer. For one typed-in reading, and for
more kinds of weather, see `test_weeks.py`.

They exist because this is where the nuisances show up: a house told to
open again minutes after it was told to close, or an "open" that arrives
while it is still hotter outside than in.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from nightcool.config import AppConfig, ComfortFloor, Prefs
from nightcool.daemon import run_once
from nightcool.engine import HourlyForecast
from nightcool.presets import PRESETS, apply_preset
from nightcool.providers.weather import WeatherProvider
from nightcool.state import read_state, set_indoor_temp, update_state

from .conftest import DENVER, Clock, RecordingNotifier, commuter_week, home_all_week, make_config

# A Saturday evening, so the first night has no leave time to think about.
START = datetime(2024, 7, 13, 18, 0, tzinfo=DENVER)
POLL = timedelta(minutes=15)


def outdoor_at(ts: datetime, *, low: float = 58.0, high: float = 92.0) -> float:
    """A dry-climate summer day: coolest around 4 am, hottest around 4 pm."""
    hour = ts.hour + ts.minute / 60
    mid, swing = (high + low) / 2, (high - low) / 2
    return mid + swing * math.cos((hour - 16) / 24 * 2 * math.pi)


class DailyCycle(WeatherProvider):
    """The same day's weather, every day, from wherever the clock is."""

    def __init__(self, clock: Clock, **shape: float) -> None:
        self.clock = clock
        self.shape = shape

    def hourly_forecast(self, hours: int = 12) -> list[HourlyForecast]:
        first = self.clock.now.replace(minute=0, second=0, microsecond=0)
        return [
            HourlyForecast(
                timestamp=first + timedelta(hours=i),
                temperature_f=round(outdoor_at(first + timedelta(hours=i), **self.shape), 1),
                wind_speed_mph=5.0,
                wind_gust_mph=8.0,
                wind_direction_deg=270.0,
                rain_chance_pct=0.0,
                dew_point_f=45.0,
            )
            for i in range(hours)
        ]

    def timezone(self) -> str | None:
        return "America/Denver"


class Sent:
    """One notification, with when it arrived and the house at that moment."""

    def __init__(self, at: datetime, title: str, body: str, indoor_f: float, outdoor_f: float) -> None:
        self.at, self.title, self.body = at, title, body
        self.indoor_f, self.outdoor_f = indoor_f, outdoor_f

    @property
    def kind(self) -> str:
        return "open" if self.title.startswith("Open") else "close" if self.title.startswith("Close") else "other"

    def __repr__(self) -> str:
        return f"{self.at:%a %H:%M} {self.title!r} (in {self.indoor_f:.1f}, out {self.outdoor_f:.1f})"


def live(make_runtime, clock: Clock, cfg: AppConfig, *, days: int, indoor_f: float, **weather: float) -> list[Sent]:
    """Run the poll loop for `days` and return what was sent.

    The house follows the outdoor air while its windows are open and warms
    slowly toward the afternoon when they're shut. The person opens and
    closes when told to, at the time they're told, and shuts the windows on
    the way out on days they leave the house.
    """
    clock.set(START)
    rt = make_runtime(cfg, weather=DailyCycle(clock, **weather))
    notifier = RecordingNotifier()
    sent: list[Sent] = []
    windows_open = False
    pending_open_at: datetime | None = None
    end = START + timedelta(days=days)
    while clock.now < end:
        now = clock.now
        update_state(rt.state_path, lambda st: set_indoor_temp(st, round(indoor_f, 1), now))
        before = len(notifier.sent)
        decision = run_once(rt, notifier=notifier)
        outdoor_f = outdoor_at(now, **weather)
        for title, body in notifier.sent[before:]:
            message = Sent(now, title, body, indoor_f, outdoor_f)
            sent.append(message)
            if message.kind == "open":
                # "Open the windows at 22:00" is acted on at 22:00.
                pending_open_at = decision.open_at or now
            elif message.kind == "close":
                windows_open, pending_open_at = False, None
        if pending_open_at is not None and now >= pending_open_at:
            windows_open, pending_open_at = True, None
        leave_at = cfg.schedule.for_weekday(now.weekday()).leave_at
        if leave_at is not None and now.time() <= leave_at < (now + POLL).time():
            windows_open, pending_open_at = False, None
        if windows_open:
            indoor_f += (outdoor_f - indoor_f) * 0.12
        else:
            indoor_f += (max(outdoor_f, 70.0) - indoor_f) * 0.012
        clock.advance(minutes=15)
    # What the engine believes matches what the person did.
    assert (read_state(rt.state_path).get("last_action") == "open") == (windows_open or pending_open_at is not None)
    return sent


def nights(sent: list[Sent]) -> dict[str, list[Sent]]:
    """Group by the evening a night started on (noon to noon)."""
    out: dict[str, list[Sent]] = {}
    for message in sent:
        out.setdefault(f"{message.at - timedelta(hours=12):%a}", []).append(message)
    return out


def preset_config(key: str, schedule=None) -> AppConfig:
    base = make_config(schedule=schedule or home_all_week())
    schedule_, floor, prefs = apply_preset(key, base.schedule, base.comfort_floor, base.prefs)
    return make_config(schedule=schedule_, comfort_floor=floor, prefs=prefs)


@pytest.mark.parametrize("preset", [key for key, p in PRESETS.items() if p.target_f is not None])
def test_one_open_a_night_and_no_reopening_after_the_floor(make_runtime, clock, preset):
    cfg = preset_config(preset)
    sent = live(make_runtime, clock, cfg, days=4, indoor_f=78.0)
    by_night = nights(sent)
    assert len(by_night) == 4, sent

    for night, messages in by_night.items():
        opens = [m for m in messages if m.kind == "open"]
        closes = [m for m in messages if m.kind == "close"]
        # Told to open once. Not again at 6 am after the house hit its floor.
        assert len(opens) == 1, f"{preset} {night}: {messages}"
        assert 1 <= len(closes) <= 2, f"{preset} {night}: {messages}"
        assert messages[0] is opens[0], f"{preset} {night}: {messages}"
        # Nobody is asked to open a house that is already as cool as they wanted.
        target = cfg.schedule.for_weekday(opens[0].at.weekday()).target_f
        assert opens[0].indoor_f > target, f"{preset} {night}: {opens[0]}"


def test_the_house_is_never_taken_below_its_floor_by_more_than_a_poll(make_runtime, clock):
    cfg = preset_config("energy_saver")
    sent = live(make_runtime, clock, cfg, days=3, indoor_f=78.0)
    floor = cfg.comfort_floor.min_indoor_f
    floor_closes = [m for m in sent if m.kind == "close" and "comfort floor" in m.body]
    assert floor_closes, sent
    for message in floor_closes:
        # Caught on the first poll at or under the floor: within one
        # 15-minute step of cooling, not degrees past it.
        assert floor - 1.0 < message.indoor_f <= floor, message


def test_an_open_sent_ahead_of_time_says_when(make_runtime, clock):
    # A hot evening: at 20:00 it's still warmer out than in, and the first
    # useful hour is a while off.
    cfg = preset_config("energy_saver")
    sent = live(make_runtime, clock, cfg, days=1, indoor_f=74.0, low=60.0, high=96.0)
    first = next(m for m in sent if m.kind == "open")
    # It arrived while it was still warmer outside than in, so it must not
    # read as "do this now".
    assert first.outdoor_f >= first.indoor_f, first
    assert first.title.startswith("Open the windows at "), first
    when = first.title.removeprefix("Open the windows at ")
    assert when != f"{first.at:%H:%M}", first
    # The body quotes the forecast for that same hour.
    assert f"at {when}" in first.body, first


def test_a_commuter_is_told_to_close_before_leaving_not_after(make_runtime, clock):
    # A mild night that never reaches the floor, so the windows are still
    # open on Monday morning.
    cfg = make_config(
        schedule=commuter_week(target_f=68.0, leave_at="07:30"),
        comfort_floor=ComfortFloor(min_indoor_f=55.0),
        prefs=Prefs(min_tolerable_outdoor_f=50.0),
    )
    sent = live(make_runtime, clock, cfg, days=3, indoor_f=78.0, low=64.0, high=90.0)
    monday = [m for m in sent if m.at.weekday() == 0 and m.at.hour < 12]
    closes = [m for m in monday if m.kind == "close"]
    # The open said when to close; on a work morning nothing more is sent
    # before the door, and nothing at all is sent telling them to open.
    assert not [m for m in monday if m.kind == "open"], monday
    assert len(closes) <= 1, monday
    sunday_open = next(m for m in sent if m.kind == "open" and (m.at - timedelta(hours=12)).weekday() == 6)
    assert "Close by 07:30" in sunday_open.body, sunday_open
