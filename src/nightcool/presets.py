"""Comfort presets: sensible starting points for the temperature settings.

A preset fills in the nightly target, the comfort floor and the coldest
outdoor air worth letting in. It is a starting point, not a mode: every
value stays editable afterwards, and editing one switches the config's
`preset` to "custom".

Pure data and pure functions — the hosted backend carries the same table
(`workers/engine/presets.ts`).
"""
from __future__ import annotations

from dataclasses import dataclass

from .models import WEEKDAY_KEYS, ComfortFloor, DailySchedule, Prefs


@dataclass(frozen=True)
class Preset:
    key: str
    name: str
    tagline: str
    description: str
    # None on "custom": leave whatever the user has.
    target_f: float | None
    min_indoor_f: float | None
    min_tolerable_outdoor_f: float | None
    # Shown in the UI as the range the preset aims for.
    band_f: tuple[float, float] | None


PRESETS: dict[str, Preset] = {
    p.key: p
    for p in (
        Preset(
            key="comfort_first",
            name="Comfort first",
            tagline="70–74°F, the ASHRAE 55 comfort band",
            description=(
                "Cool the house toward 72°F and stop before it drops under 70°F. "
                "Fewer pings, never chilly."
            ),
            target_f=72.0,
            min_indoor_f=70.0,
            min_tolerable_outdoor_f=55.0,
            band_f=(70.0, 74.0),
        ),
        Preset(
            key="energy_saver",
            name="Energy saver",
            tagline="Pre-cool to 68°F so the AC starts late",
            description=(
                "Bank as much free cooling overnight as you can: down to 68°F, "
                "following the DOE's 68°F / 78°F setpoint guidance, so the house "
                "coasts well into the next afternoon."
            ),
            target_f=68.0,
            min_indoor_f=64.0,
            min_tolerable_outdoor_f=50.0,
            band_f=(68.0, 78.0),
        ),
        Preset(
            key="cool_sleeper",
            name="Cool sleeper",
            tagline="65°F overnight for people who sleep cold",
            description=(
                "Pull the bedroom down to 65°F overnight and let it drift back "
                "toward 70°F during the day."
            ),
            target_f=65.0,
            min_indoor_f=62.0,
            min_tolerable_outdoor_f=48.0,
            band_f=(65.0, 70.0),
        ),
        Preset(
            key="custom",
            name="Custom",
            tagline="Set every number yourself",
            description="No preset applied. You choose the target, floor and limits.",
            target_f=None,
            min_indoor_f=None,
            min_tolerable_outdoor_f=None,
            band_f=None,
        ),
    )
}

DEFAULT_PRESET = "comfort_first"


def get_preset(key: str) -> Preset:
    """Look up a preset by key. Raises KeyError with the valid choices."""
    try:
        return PRESETS[key]
    except KeyError:
        raise KeyError(
            f"unknown preset {key!r}; choose one of {', '.join(PRESETS)}"
        ) from None


def apply_preset(
    key: str,
    schedule: DailySchedule,
    comfort_floor: ComfortFloor,
    prefs: Prefs,
) -> tuple[DailySchedule, ComfortFloor, Prefs]:
    """Return copies of the three settings groups with `key` applied.

    Leave times and quiet hours are kept. "custom" changes nothing.
    """
    preset = get_preset(key)
    if preset.target_f is None:
        return schedule, comfort_floor, prefs
    days = {
        day: getattr(schedule, day).model_copy(update={"target_f": preset.target_f})
        for day in WEEKDAY_KEYS
    }
    return (
        DailySchedule(**days),
        comfort_floor.model_copy(update={"min_indoor_f": preset.min_indoor_f}),
        prefs.model_copy(update={"min_tolerable_outdoor_f": preset.min_tolerable_outdoor_f}),
    )


def matching_preset(
    schedule: DailySchedule, comfort_floor: ComfortFloor, prefs: Prefs
) -> str:
    """The preset whose numbers these settings currently equal, else "custom"."""
    targets = {getattr(schedule, day).target_f for day in WEEKDAY_KEYS}
    if len(targets) == 1:
        (target,) = targets
        for preset in PRESETS.values():
            if (
                preset.target_f == target
                and preset.min_indoor_f == comfort_floor.min_indoor_f
                and preset.min_tolerable_outdoor_f == prefs.min_tolerable_outdoor_f
            ):
                return preset.key
    return "custom"
