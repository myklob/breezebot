"""Engine-facing data models.

Everything the decision engine needs to know about a house lives here, with
no file, network, or clock access: these are plain validated values. The
YAML loader and the app-level sections (indoor sensors, notification
backends, web server) live in `config.py`, which re-exports these names.

Keeping this module I/O-free is what lets `engine.py` be ported one-for-one
to TypeScript for the hosted backend.
"""
from __future__ import annotations

from datetime import time
from enum import Enum
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    field_validator,
    model_validator,
)


WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def pad_hour(value: Any) -> Any:
    """`7:30` as `07:30`; anything else as it was."""
    if isinstance(value, str) and value.strip()[1:2] == ":":
        return "0" + value.strip()
    return value


def _as_written(value: Any) -> Any:
    if isinstance(value, (int, float)):
        # Taken as seconds since midnight otherwise, which nobody means.
        raise ValueError('write the time as "HH:MM", for example "07:30"')
    return pad_hour(value)


# A time on the house's own clock, so never one with a time zone attached.
ClockTime = Annotated[
    time, BeforeValidator(_as_written), AfterValidator(lambda t: t.replace(tzinfo=None))
]


class Exposure(str, Enum):
    """Where rain ends up if it hits this window."""

    EXPOSED = "exposed"   # Rain inside is a problem.
    COVERED = "covered"   # Eave or awning; light rain is fine.
    TILED = "tiled"       # Bathroom; rain is fine.


class Security(str, Enum):
    """Whether contents near this window can blow around."""

    SECURE = "secure"
    UNSECURE = "unsecure"


class Location(BaseModel):
    """Where the house is.

    You can give either an `address` (we'll geocode it via the US Census
    Geocoder) or explicit `latitude`/`longitude`. If you give both, the
    coordinates win and the address is informational.

    `timezone` is optional: when omitted it is looked up from the National
    Weather Service for your coordinates, so quiet hours and the weekly
    schedule follow the house rather than the server.
    """

    address: str | None = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    timezone: str | None = None

    @model_validator(mode="after")
    def _require_some_location(self) -> "Location":
        has_coords = self.latitude is not None and self.longitude is not None
        if not has_coords and not self.address:
            raise ValueError(
                "location requires either 'address' or both 'latitude' and 'longitude'"
            )
        return self


class DaySchedule(BaseModel):
    """One day's comfort target and routine.

    `target_f` is the temperature you'd like the house to be at by the
    time you wake up (or, on `home_all_day` days, throughout the day).
    `leave_at` is the time you typically leave the house — if a routine
    "it warmed up" CLOSE falls before this time, the app assumes you'll
    close on the way out and skips the notification. Set `home_all_day`
    for weekends, days off, or WFH days.
    """

    target_f: float = Field(default=65.0, ge=40, le=100)
    leave_at: ClockTime | None = None
    home_all_day: bool = False


class DailySchedule(BaseModel):
    """A target + routine for each day of the week."""

    mon: DaySchedule = Field(default_factory=DaySchedule)
    tue: DaySchedule = Field(default_factory=DaySchedule)
    wed: DaySchedule = Field(default_factory=DaySchedule)
    thu: DaySchedule = Field(default_factory=DaySchedule)
    fri: DaySchedule = Field(default_factory=DaySchedule)
    sat: DaySchedule = Field(default_factory=lambda: DaySchedule(home_all_day=True))
    sun: DaySchedule = Field(default_factory=lambda: DaySchedule(home_all_day=True))

    def for_weekday(self, weekday: int) -> DaySchedule:
        """Look up the schedule for Python's `datetime.weekday()` (Mon=0)."""
        return getattr(self, WEEKDAY_KEYS[weekday % 7])


class ComfortFloor(BaseModel):
    """The "don't let the house get too cold" guard.

    When the app predicts that opening the windows would let indoor
    temperature drop below `min_indoor_f`, it shortens the close-by time so
    the house stops at the floor, and it recommends CLOSE once the house
    is actually there.
    """

    min_indoor_f: float = Field(default=60.0, ge=0, le=100)


class Prefs(BaseModel):
    """House-wide knobs that don't fit the daily schedule."""

    hysteresis_f: float = Field(default=2.5, ge=0)
    """Outdoor must be at least this much cooler than indoor to qualify as
    a cooling opportunity. Prevents flapping on tiny deltas."""

    min_tolerable_outdoor_f: float = 50.0
    """Hard floor on outdoor temperature regardless of indoor temp;
    nobody wants air this cold blowing in."""

    quiet_hours_start: ClockTime = time(22, 30)
    """Suppress OPEN notifications after this local time."""

    quiet_hours_end: ClockTime = time(6, 0)
    """Resume OPEN notifications after this local time."""


class WarningPrefs(BaseModel):
    """Opt-in alerts about *secondary* concerns while windows are open.

    All of these default to "off" (None / False) — turn on only the ones
    that matter to your house.
    """

    warn_on_rain: bool = False
    """If true, exposed windows are excluded when rain chance exceeds
    `max_rain_chance_pct` (covered windows tolerate 60%, or that if it is higher)."""

    max_rain_chance_pct: float = Field(default=20.0, ge=0, le=100)

    warn_on_gusts: bool = False
    """If true, windows marked `unsecure` (loose paperwork, light
    curtains) are excluded when forecast gusts exceed `max_gust_mph`."""

    max_gust_mph: float = Field(default=18.0, ge=0)

    bad_wind_sector_deg: tuple[float, float] | None = None
    """Set to [lo, hi] degrees if you have a wind direction you don't
    want air coming from — neighbor's smoking, a landfill, a road, an
    allergen source. Wraps around: [350, 10] covers the 20° arc around
    true north. If any window is marked `on_bad_wind_sector`, only those
    windows are skipped; if none is, the sector blocks every window."""

    @field_validator("bad_wind_sector_deg")
    @classmethod
    def _check_sector(cls, v: tuple[float, float] | None) -> tuple[float, float] | None:
        if v is None:
            return v
        lo, hi = v
        if not (0 <= lo < 360 and 0 <= hi < 360):
            raise ValueError("bad_wind_sector_deg values must be in [0, 360)")
        return v


class Gating(BaseModel):
    """Whole-house gates: conditions under which no window should be open.

    Unlike the per-window warnings above, a gate applies to the house as a
    whole — humid or smoky air is unwelcome through any window. Both are
    off (None) by default.
    """

    max_dew_point_f: float | None = None
    """Refuse to open (and recommend closing) when the outdoor dew point
    exceeds this. A 70 °F night at a 70 °F dew point feels miserable
    indoors even though the raw temperature looks like free cooling.
    60 °F is "comfortable"; 65 °F is "noticeable"; above 70 °F is
    "oppressive"."""

    max_aqi: float | None = Field(default=None, ge=0, le=500)
    """Refuse to open (and recommend closing) when the US Air Quality
    Index exceeds this. 100 is the top of "moderate"; 150 is the top of
    "unhealthy for sensitive groups"."""


class Window(BaseModel):
    """One window in the house."""

    id: str
    name: str
    exposure: Exposure = Exposure.EXPOSED
    security: Security = Security.SECURE
    on_bad_wind_sector: bool = False
