"""Pure decision logic for opening/closing windows.

`decide()` is a pure function: given the current time, the weekly schedule,
the indoor temperature, an hourly outdoor forecast and the user's gates and
preferences, it returns one `Decision` — OPEN, CLOSE, or WAIT_UNTIL. It
performs no I/O, reads no clock and holds no state, so the same inputs
always give the same answer. Everything it needs is passed in.

That property is load-bearing: `workers/engine/engine.ts` is a line-for-line
port of this module for the hosted backend, and both implementations are
checked against the same corpus (`tests/fixtures/engine_corpus.json`). If
you change behavior here, regenerate the corpus and update the port.

How a decision is reached, in order:

1. Indoor at/below the comfort floor   -> CLOSE (without a forecast, only if
                                          windows are open)
2. No forecast                         -> WAIT_UNTIL
3. Air quality over the limit *now*    -> CLOSE
4. Windows shut and the house already
   at its target (no room to cool)     -> WAIT_UNTIL
5. Windows open and a whole-house
   blocker applies now (humid, wrong
   wind, too cold, warmer than inside) -> CLOSE
6. A window you opened is unsafe now   -> CLOSE (just those windows)
7. A cooling window worth the walk
   starts within the look-ahead        -> OPEN
8. A whole-house blocker applies now   -> CLOSE (that is, stay closed)
9. Otherwise                           -> WAIT_UNTIL (with the next window's
                                          start time when one is in view)

The target is where cooling *starts* being worth it, not where it stops:
once the windows are open they stay open down to the comfort floor, banking
cool for the next day. Rule 4 is what keeps that from flapping. Without it,
a house closed at its floor would be told to open again as soon as it
drifted back up a tenth of a degree.

`advance()` is the other half: given a decision and what the user has been
told so far, it says whether this is worth a notification.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import AbstractSet, Iterable, Literal, Sequence

from .models import (
    ComfortFloor,
    DailySchedule,
    Exposure,
    Gating,
    Prefs,
    Security,
    WarningPrefs,
    Window,
)


# Don't pester the user about an opportunity more than this far in advance.
OPEN_LOOKAHEAD_HOURS = 2
# An opening this close counts as "now"; further off, the notification says when.
OPEN_SOON_MINUTES = 10
# Opening to air that's far above the day's target is wasted effort.
USEFUL_DELTA_OVER_TARGET_F = 5.0
# Default first-order thermal rate (1/hour) with the windows open.
# Empirically reasonable for a typical house with cross-ventilation.
DEFAULT_OPEN_ALPHA_PER_HR = 0.6
# The same rate with the house closed up: slow drift toward outdoor.
DEFAULT_CLOSED_ALPHA_PER_HR = 0.05
# Covered windows (eave, awning) shrug off light rain.
COVERED_RAIN_LIMIT_PCT = 60.0
# After the user leaves for the day, don't suggest re-opening for this long
# (or until the cooling window they left during ends, whichever is first).
AWAY_HOLD_HOURS = 8
# How far back to look for a leave time since the last OPEN.
MAX_LEAVE_SCAN_DAYS = 8
# Until it has moved this far, the indoor estimate is just the typed reading.
ESTIMATE_MOVED_F = 0.5
# A shut house warms back up between these hours, and holds overnight.
DRIFT_START_HOUR = 9
DRIFT_END_HOUR = 21
MAX_ESTIMATE_GAP_HOURS = 24
# From this hour on, the target is the one for the morning being cooled
# toward; and someone who left in the morning is taken to be home again.
EVENING_START_HOUR = 17
# A routine close this soon before `leave_at` is left for the way out.
CLOSE_ON_THE_WAY_OUT_MINUTES = 90
# Opening up for less time than this isn't worth the walk round the house.
MIN_USEFUL_OPEN_MINUTES = 45
# After a CLOSE caused by the air or the weather, opening again needs the
# same reading to be this far inside the limit. A reading that hovers at the
# limit would otherwise send "close" and "open" turn about all evening.
REOPEN_AQI_FRACTION = 0.10
REOPEN_DEW_POINT_F = 2.0
REOPEN_RAIN_PCT = 5.0
REOPEN_GUST_MPH = 2.0
REOPEN_WIND_DEG = 25.0      # Forecasts give wind on a 16-point compass: 22.5° steps.
# ...but only while that close is recent. Later on the limit is just the limit.
REOPEN_MARGIN_HOURS = 6


Action = Literal["open", "close", "wait_until", "summary"]

# Closes with these causes are "routine": if you're about to leave the house
# anyway, you'll shut the windows on the way out. Everything else (smoke,
# rain, the comfort floor, ...) is worth a ping regardless.
ROUTINE_CLOSE_CAUSES: tuple[str | None, ...] = (None, "warmup")


@dataclass(frozen=True)
class HourlyForecast:
    """One hour of weather, normalized across providers."""

    timestamp: datetime
    temperature_f: float
    wind_speed_mph: float
    wind_gust_mph: float
    # Where the wind blows from. None on a calm hour: no direction to block.
    wind_direction_deg: float | None
    rain_chance_pct: float
    # Optional: not every provider/period exposes these. None means
    # "unknown", and an enabled gate treats unknown as a pass-through —
    # better to err toward usefulness than to silently refuse to open
    # windows because of missing data.
    dew_point_f: float | None = None
    aqi: float | None = None


@dataclass(frozen=True)
class Decision:
    """Engine output: what to tell the user, if anything.

    `eligible_windows` means "windows to open" for OPEN and "windows to
    close" for CLOSE, where an empty list on a CLOSE means all of them.
    `open_at` on a WAIT_UNTIL is the start of the next cooling window, or
    None when there isn't one in the forecast. `cause` is a stable,
    machine-readable code for why (`reason` is the human sentence).
    """

    action: Action
    eligible_windows: list[str]
    open_at: datetime | None
    close_at: datetime | None
    reason: str
    warnings: list[str] = field(default_factory=list)
    cause: str | None = None
    expected_indoor_f: float | None = None


# The engine's output used to be called a Recommendation; keep the name.
Recommendation = Decision


@dataclass(frozen=True)
class TimelinePoint:
    """One hour of the projected plan, for charts."""

    timestamp: datetime
    outdoor_f: float
    indoor_f: float
    windows_open: bool


@dataclass(frozen=True)
class _Blocker:
    """Why no window should be open during some hour."""

    cause: str
    now_text: str     # Full sentence(s), for a CLOSE happening now.
    later_text: str   # Clause, for "Close by HH:MM — <clause>."


def _in_bad_sector(direction_deg: float | None, sector: tuple[float, float] | None) -> bool:
    """Return True if `direction_deg` is inside the user's bad-wind arc."""
    if sector is None or direction_deg is None:
        return False
    lo, hi = sector
    if lo <= hi:
        return lo <= direction_deg <= hi
    return direction_deg >= lo or direction_deg <= hi


def _widen_sector(
    sector: tuple[float, float] | None, margin_deg: float
) -> tuple[float, float] | None:
    """`sector` with `margin_deg` added at both ends (the full circle at most)."""
    if sector is None or margin_deg == 0:
        return sector
    lo, hi = sector
    if (hi - lo) % 360 + 2 * margin_deg >= 360:
        return 0.0, 360.0
    return (lo - margin_deg) % 360, (hi + margin_deg) % 360


def _global_blocker(
    hour: HourlyForecast,
    indoor_temp_f: float,
    prefs: Prefs,
    warnings: WarningPrefs,
    gating: Gating,
    sector_global: bool,
    windows_open: bool = False,
    closed_for: str | None = None,
    indoor_is_estimate: bool = False,
) -> _Blocker | None:
    """The reason, if any, that the whole house should be closed during `hour`.

    `windows_open` selects which edge of the hysteresis band applies: to
    start cooling, outdoor must be `hysteresis_f` cooler than indoor; once
    the windows are open they stay open until outdoor is no cooler than
    indoor at all. Without the band, a reading hovering at the threshold
    would flip between OPEN and CLOSE every poll.

    `closed_for` does the same for the other limits: it is the cause of a
    recent CLOSE, and that one reading then has to be clearly inside its
    limit, not just under it, before the house is opened again.
    """
    if gating.max_aqi is not None and hour.aqi is not None and hour.aqi > gating.max_aqi:
        return _Blocker(
            "air_quality",
            f"Air quality index is {hour.aqi:.0f}, above your limit of "
            f"{gating.max_aqi:.0f}. Keep that air outside.",
            f"air quality index rises to {hour.aqi:.0f}",
        )
    if (
        closed_for == "air_quality"
        and gating.max_aqi is not None
        and hour.aqi is not None
        and hour.aqi > gating.max_aqi * (1 - REOPEN_AQI_FRACTION)
    ):
        text = f"Air quality index is {hour.aqi:.0f}, only just under your limit of {gating.max_aqi:.0f}."
        return _Blocker("air_quality", f"{text} Waiting for it to clear a little more.", text)
    if (
        gating.max_dew_point_f is not None
        and hour.dew_point_f is not None
        and hour.dew_point_f > gating.max_dew_point_f
    ):
        return _Blocker(
            "humidity",
            f"Outdoor dew point is {hour.dew_point_f:.0f}°F, above your "
            f"{gating.max_dew_point_f:.0f}°F limit. Too muggy to let in.",
            f"dew point rises to {hour.dew_point_f:.0f}°F",
        )
    if (
        closed_for == "humidity"
        and gating.max_dew_point_f is not None
        and hour.dew_point_f is not None
        and hour.dew_point_f > gating.max_dew_point_f - REOPEN_DEW_POINT_F
    ):
        text = (
            f"Outdoor dew point is {hour.dew_point_f:.0f}°F, only just under your "
            f"{gating.max_dew_point_f:.0f}°F limit."
        )
        return _Blocker("humidity", f"{text} Waiting for the air to dry a little more.", text)
    if sector_global and _in_bad_sector(hour.wind_direction_deg, warnings.bad_wind_sector_deg):
        return _Blocker(
            "wind",
            f"Wind is from {hour.wind_direction_deg:.0f}°, inside your blocked sector.",
            "wind swings into your blocked sector",
        )
    if (
        sector_global
        and closed_for == "wind"
        and _in_bad_sector(
            hour.wind_direction_deg, _widen_sector(warnings.bad_wind_sector_deg, REOPEN_WIND_DEG)
        )
    ):
        text = f"Wind is from {hour.wind_direction_deg:.0f}°, only just outside your blocked sector."
        return _Blocker("wind", f"{text} Waiting for it to swing further round.", text)
    if hour.temperature_f < prefs.min_tolerable_outdoor_f:
        return _Blocker(
            "too_cold",
            f"Outdoor {hour.temperature_f:.1f}°F is below your "
            f"{prefs.min_tolerable_outdoor_f:.0f}°F minimum.",
            f"outdoor drops below {prefs.min_tolerable_outdoor_f:.0f}°F",
        )
    threshold = indoor_temp_f - (0.0 if windows_open else prefs.hysteresis_f)
    if hour.temperature_f > threshold:
        # A threshold worked out from an estimate has no business with a decimal.
        shown = f"about {threshold:.0f}" if indoor_is_estimate else f"{threshold:.1f}"
        return _Blocker(
            "warmup",
            f"Outdoor warmed to {hour.temperature_f:.1f}°F "
            f"(threshold {shown}°F). Trap the cool air.",
            "outdoor warmed back up",
        )
    return None


def _window_blocker(
    window: Window,
    hour: HourlyForecast,
    warnings: WarningPrefs,
    sector_per_window: bool,
    closed_for: str | None = None,
) -> tuple[str, str] | None:
    """Why `window` specifically should be shut during `hour`: (cause, text).

    All checks here are opt-in via WarningPrefs. With defaults (no warnings
    enabled), every window is fine regardless of weather. `closed_for`
    asks for a margin before re-opening, as in `_global_blocker`.
    """
    sector_margin = REOPEN_WIND_DEG if closed_for == "wind" else 0.0
    if (
        sector_per_window
        and window.on_bad_wind_sector
        and _in_bad_sector(
            hour.wind_direction_deg, _widen_sector(warnings.bad_wind_sector_deg, sector_margin)
        )
    ):
        return "wind", "wind from your blocked direction"
    if warnings.warn_on_rain:
        if window.exposure == Exposure.EXPOSED:
            rain_limit: float | None = warnings.max_rain_chance_pct
        elif window.exposure == Exposure.COVERED:
            rain_limit = max(COVERED_RAIN_LIMIT_PCT, warnings.max_rain_chance_pct)
        else:
            rain_limit = None
        if rain_limit is not None and closed_for == "rain":
            rain_limit -= REOPEN_RAIN_PCT
        if rain_limit is not None and hour.rain_chance_pct > rain_limit:
            return "rain", f"rain chance {hour.rain_chance_pct:.0f}%"
    gust_limit = warnings.max_gust_mph - (REOPEN_GUST_MPH if closed_for == "gusts" else 0.0)
    if (
        warnings.warn_on_gusts
        and window.security == Security.UNSECURE
        and hour.wind_gust_mph > gust_limit
    ):
        return "gusts", f"gusts to {hour.wind_gust_mph:.0f} mph"
    return None


def _hour_passes_open_criteria(
    hour: HourlyForecast,
    indoor_temp_f: float,
    prefs: Prefs,
    target_f: float,
    warnings: WarningPrefs,
    gating: Gating | None = None,
    sector_global: bool = True,
    windows_open: bool = False,
    closed_for: str | None = None,
) -> bool:
    """True if `hour` is worth opening for, ignoring per-window concerns."""
    if hour.temperature_f > target_f + USEFUL_DELTA_OVER_TARGET_F:
        return False
    return (
        _global_blocker(
            hour, indoor_temp_f, prefs, warnings, gating or Gating(), sector_global,
            windows_open, closed_for,
        )
        is None
    )


def _room_to_cool(
    indoor_temp_f: float, target_f: float, comfort_floor: ComfortFloor, prefs: Prefs
) -> bool:
    """True if a closed-up house is warm enough to be worth opening.

    It has to be warmer than the day's target, and clear of the comfort
    floor by the usual margin (which only matters when the floor has been
    set close to, or above, the target).
    """
    return indoor_temp_f > max(target_f, comfort_floor.min_indoor_f + prefs.hysteresis_f)


def target_for(when: datetime, schedule: DailySchedule) -> float:
    """The target in force at `when`.

    A day's target is the temperature wanted by that morning, so from the
    evening on it is tomorrow's that counts.
    """
    day = when if when.hour < EVENING_START_HOUR else when + timedelta(days=1)
    return schedule.for_weekday(day.weekday()).target_f


def _leave_time_on(day: datetime, schedule: DailySchedule) -> datetime | None:
    """When they leave the house on `day`'s date, or None if they don't."""
    row = schedule.for_weekday(day.weekday())
    if row.leave_at is None or row.home_all_day:
        return None
    return day.replace(hour=row.leave_at.hour, minute=row.leave_at.minute, second=0, microsecond=0)


def _next_leave_or_wake(after: datetime, schedule: DailySchedule, prefs: Prefs) -> datetime:
    """The next `leave_at` strictly after `after`, in `after`'s own wall clock.

    Days without a leave time (home all day) fall back to
    `prefs.quiet_hours_end` — roughly "when you get up".
    """
    today = schedule.for_weekday(after.weekday())
    at = today.leave_at or prefs.quiet_hours_end
    candidate = after.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    if candidate > after:
        return candidate
    tomorrow = after + timedelta(days=1)
    at = schedule.for_weekday(tomorrow.weekday()).leave_at or prefs.quiet_hours_end
    return tomorrow.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)


def predict_indoor_path(
    indoor_temp_f: float,
    forecast: Sequence[HourlyForecast],
    *,
    alpha_per_hr: float = DEFAULT_OPEN_ALPHA_PER_HR,
) -> list[tuple[datetime, float]]:
    """First-order model of indoor temp with the windows open.

    Newton's law of cooling: indoor approaches outdoor exponentially with
    rate `alpha_per_hr` per hour. Intentionally simple.
    """
    path: list[tuple[datetime, float]] = []
    if not forecast:
        return path
    cur_t = indoor_temp_f
    prev_ts = forecast[0].timestamp
    for hour in forecast:
        dt_hr = max(0.0, (hour.timestamp - prev_ts).total_seconds() / 3600.0)
        # Closed-form integration step for dT/dt = -α(T - T_out).
        cur_t = hour.temperature_f + (cur_t - hour.temperature_f) * math.exp(-alpha_per_hr * dt_hr)
        path.append((hour.timestamp, cur_t))
        prev_ts = hour.timestamp
    return path


def _predict_indoor_at(
    indoor_temp_f: float,
    tail: Sequence[HourlyForecast],
    when: datetime,
    alpha_per_hr: float,
) -> float:
    """Predicted indoor temperature at `when`, windows open from `tail[0]`."""
    cur_t = indoor_temp_f
    cur_ts = tail[0].timestamp
    outdoor_f = tail[0].temperature_f
    for ts, predicted in predict_indoor_path(indoor_temp_f, tail, alpha_per_hr=alpha_per_hr):
        if ts > when:
            break
        cur_t, cur_ts = predicted, ts
    for hour in tail:
        if hour.timestamp <= when:
            outdoor_f = hour.temperature_f
    remaining_hr = max(0.0, (when - cur_ts).total_seconds() / 3600.0)
    return outdoor_f + (cur_t - outdoor_f) * math.exp(-alpha_per_hr * remaining_hr)


def _find_open(
    outdoor: Sequence[HourlyForecast],
    indoor_temp_f: float,
    prefs: Prefs,
    schedule: DailySchedule,
    warnings: WarningPrefs,
    gating: Gating,
    windows: Sequence[Window],
    sector_global: bool,
    sector_per_window: bool,
    open_ids: AbstractSet[str] = frozenset(),
    closed_for: str | None = None,
) -> tuple[int | None, list[Window], bool]:
    """First hour that is worth opening for *and* has a usable window.

    Returns (index, usable windows, whether some otherwise-good hour had
    every window ruled out).
    """
    windows_open = any(w.id in open_ids for w in windows)
    windows_blocked = False
    for i, hour in enumerate(outdoor):
        if not _hour_passes_open_criteria(
            hour, indoor_temp_f, prefs, target_for(hour.timestamp, schedule), warnings, gating,
            sector_global, windows_open, None if windows_open else closed_for,
        ):
            continue
        usable = [
            w for w in windows
            if _window_blocker(
                w, hour, warnings, sector_per_window, None if w.id in open_ids else closed_for
            ) is None
        ]
        if usable:
            return i, usable, windows_blocked
        windows_blocked = True
    return None, [], windows_blocked


def _is_wobble(
    outdoor: Sequence[HourlyForecast], idx: int, indoor_temp_f: float, prefs: Prefs
) -> bool:
    """True if `outdoor[idx]` is only slightly warmer than inside, and not for long.

    On a still night the forecast can tick up a degree and drop again. With
    the windows open that isn't worth getting anyone out of bed for.
    """
    hour = outdoor[idx]
    if hour.temperature_f > indoor_temp_f + prefs.hysteresis_f:
        return False
    until = hour.timestamp + timedelta(hours=OPEN_LOOKAHEAD_HOURS)
    return any(
        later.temperature_f <= indoor_temp_f
        for later in outdoor[idx + 1:]
        if later.timestamp <= until
    )


def _find_close(
    outdoor: Sequence[HourlyForecast],
    open_idx: int,
    start: datetime,
    indoor_temp_f: float,
    prefs: Prefs,
    floor: ComfortFloor,
    schedule: DailySchedule,
    warnings: WarningPrefs,
    gating: Gating,
    sector_global: bool,
    alpha_per_hr: float,
) -> tuple[datetime, str, str]:
    """When to close after opening at `start`, during `outdoor[open_idx]`:
    (time, cause, clause).

    Earliest of:
      * a later hour where the whole house should be closed (it got warmer
        than the house will be by then, turned muggy or smoky, got too
        cold, wind swung around)
      * the predicted indoor temp hitting the comfort floor
      * the next `leave_at` (or, on home days, `quiet_hours_end`)
    """
    tail = outdoor[open_idx:]
    path = predict_indoor_path(indoor_temp_f, tail, alpha_per_hr=alpha_per_hr)
    morning = _next_leave_or_wake(start, schedule, prefs)
    leaving = _leave_time_on(morning, schedule) is not None
    candidates: list[tuple[datetime, str, str]] = []
    for i in range(1, len(tail)):
        hour, predicted_f = tail[i], path[i][1]
        blocker = _global_blocker(hour, predicted_f, prefs, warnings, gating, sector_global, True)
        if blocker is None:
            continue
        if blocker.cause == "warmup":
            if _is_wobble(tail, i, predicted_f, prefs):
                continue
            # `advance` leaves a warm-up this near leaving to the way out,
            # so that is the time to give.
            if leaving and hour.timestamp <= morning <= hour.timestamp + timedelta(
                minutes=CLOSE_ON_THE_WAY_OUT_MINUTES
            ):
                continue
        candidates.append((hour.timestamp, blocker.cause, blocker.later_text))
        break
    for ts, predicted_f in path:
        if predicted_f <= floor.min_indoor_f:
            candidates.append(
                (ts, "comfort_floor", f"indoor would hit {floor.min_indoor_f:.0f}°F floor")
            )
            break
    candidates.append((morning, "morning", "morning routine"))
    return min(candidates, key=lambda c: c[0])


def _windows_to_close(
    open_windows: Iterable[str] | None,
    windows: Sequence[Window],
    hour: HourlyForecast,
    now: datetime,
    warnings: WarningPrefs,
    sector_per_window: bool,
) -> Decision | None:
    """A CLOSE for just the already-open windows that `hour` makes unsafe."""
    open_ids = set(open_windows or ())
    hits: list[tuple[Window, tuple[str, str]]] = []
    for w in windows:
        if w.id not in open_ids:
            continue
        blocker = _window_blocker(w, hour, warnings, sector_per_window)
        if blocker is not None:
            hits.append((w, blocker))
    if not hits:
        return None
    cause, text = hits[0][1]
    names = ", ".join(w.name for w, _ in hits)
    return Decision(
        action="close",
        eligible_windows=[w.id for w, _ in hits],
        open_at=None,
        close_at=now,
        reason=f"Close {names}: {text}.",
        cause=cause,
    )


def is_quiet_hours(now: datetime, prefs: Prefs) -> bool:
    """True if `now` (local wall clock) falls between quiet_hours_start and quiet_hours_end."""
    t = now.time()
    start, end = prefs.quiet_hours_start, prefs.quiet_hours_end
    if start <= end:
        return start <= t < end
    return t >= start or t < end


def decide(
    now: datetime,
    schedule: DailySchedule | None,
    indoor: float,
    outdoor: Sequence[HourlyForecast],
    gating: Gating | None = None,
    *,
    windows: Sequence[Window] = (),
    prefs: Prefs | None = None,
    comfort_floor: ComfortFloor | None = None,
    warnings: WarningPrefs | None = None,
    open_windows: Iterable[str] | None = None,
    closed_for: str | None = None,
    indoor_is_estimate: bool = False,
    alpha_per_hr: float = DEFAULT_OPEN_ALPHA_PER_HR,
) -> Decision:
    """Decide whether to open, close, or wait. Pure function.

    `now` and the forecast timestamps must be mutually comparable (all
    timezone-aware, or all naive). `now` should be in the house's local
    time: its weekday picks the schedule. `indoor` is °F; set
    `indoor_is_estimate` when it was worked out rather than read (see
    `track_indoor`), and the wording says "about". `outdoor` is the hourly
    forecast with the current hour first. `open_windows` is the set of
    window ids that are open now, if any (see `windows_open_now`) — it lets
    the engine ask for just those to be closed when rain or gusts arrive,
    and keeps windows that are already open from being closed over a wobble
    in the reading (see `_global_blocker`). `closed_for` is the cause of a
    recent CLOSE (see `recent_close_cause`).
    """
    schedule = schedule or DailySchedule()
    gating = gating or Gating()
    prefs = prefs or Prefs()
    comfort_floor = comfort_floor or ComfortFloor()
    warnings = warnings or WarningPrefs()
    windows = list(windows)

    target_f = target_for(now, schedule)
    sector_per_window = any(w.on_bad_wind_sector for w in windows)
    sector_global = warnings.bad_wind_sector_deg is not None and not sector_per_window
    open_ids = set(open_windows or ())
    windows_open = any(w.id in open_ids for w in windows)

    # The floor needs no forecast, so an outage mustn't leave the house
    # cooling past it. With nothing open there's nothing to say about it.
    if indoor <= comfort_floor.min_indoor_f and (outdoor or windows_open):
        if indoor_is_estimate:
            reason = (
                f"Going by the last temperature you entered, it's probably about "
                f"{indoor:.0f}°F inside now, at your {comfort_floor.min_indoor_f:.0f}°F "
                f"comfort floor. Close up to keep the warmth in."
            )
        else:
            reason = (
                f"Indoor {indoor:.1f}°F is at your {comfort_floor.min_indoor_f:.0f}°F "
                f"comfort floor. Close up to keep the warmth in."
            )
        return Decision(
            action="close",
            eligible_windows=[],
            open_at=None,
            close_at=now,
            reason=reason,
            cause="comfort_floor",
        )

    if not outdoor:
        return Decision(
            "wait_until", [], None, None, "No forecast available.", cause="no_forecast"
        )

    current = outdoor[0]
    blocker_now = _global_blocker(
        current, indoor, prefs, warnings, gating, sector_global, windows_open,
        None if windows_open else closed_for, indoor_is_estimate,
    )
    if blocker_now is not None and blocker_now.cause == "air_quality":
        return Decision(
            "close", [], None, now, blocker_now.now_text, cause=blocker_now.cause
        )

    if not windows_open and not _room_to_cool(indoor, target_f, comfort_floor, prefs):
        if indoor <= target_f:
            inside = (
                f"It's probably about {indoor:.0f}°F inside,"
                if indoor_is_estimate else f"Indoor {indoor:.1f}°F is"
            )
            reason = f"{inside} already at or below your {target_f:.0f}°F target."
        elif indoor_is_estimate:
            reason = (
                f"It's probably about {indoor:.0f}°F inside, close to your "
                f"{comfort_floor.min_indoor_f:.0f}°F comfort floor."
            )
        else:
            reason = (
                f"Indoor {indoor:.1f}°F is only "
                f"{indoor - comfort_floor.min_indoor_f:.1f}°F above your "
                f"{comfort_floor.min_indoor_f:.0f}°F comfort floor."
            )
        return Decision("wait_until", [], None, None, reason, cause="at_target")

    open_idx, usable, windows_blocked = _find_open(
        outdoor, indoor, prefs, schedule, warnings, gating,
        windows, sector_global, sector_per_window, open_ids, closed_for,
    )
    lookahead = timedelta(hours=OPEN_LOOKAHEAD_HOURS)

    # What's wrong now comes before what may be fine later: someone whose
    # windows are open has to hear about it.
    if (
        windows_open
        and blocker_now is not None
        and not (blocker_now.cause == "warmup" and _is_wobble(outdoor, 0, indoor, prefs))
    ):
        return Decision(
            "close", [], None, now, blocker_now.now_text, cause=blocker_now.cause
        )
    partial_close = _windows_to_close(
        open_windows, windows, current, now, warnings, sector_per_window
    )
    if partial_close is not None:
        return partial_close

    if open_idx is not None and outdoor[open_idx].timestamp - now <= lookahead:
        open_hour = outdoor[open_idx]
        start = max(now, open_hour.timestamp)
        close_at, close_cause, close_text = _find_close(
            outdoor, open_idx, start, indoor, prefs, comfort_floor, schedule,
            warnings, gating, sector_global, alpha_per_hr,
        )
        # Windows that are shut stay shut unless there's time to do some good.
        # Ones that are open already may as well stay open to the end.
        if windows_open or close_at - start >= timedelta(minutes=MIN_USEFUL_OPEN_MINUTES):
            # A routine close ("it warms up", "you leave") needs no comment;
            # anything else is worth saying why.
            notes: list[str] = []
            close_by = ""
            if close_cause not in ("warmup", "morning"):
                notes.append(f"Close by {close_at:%H:%M} — {close_text}.")
            elif close_at - start < timedelta(hours=20):
                # Further off than that, the time alone would read as today's.
                close_by = f" Close by {close_at:%H:%M}."
            for w in usable:
                for later in outdoor[open_idx + 1:]:
                    if later.timestamp >= close_at:
                        break
                    blocker = _window_blocker(w, later, warnings, sector_per_window)
                    if blocker is not None:
                        notes.append(
                            f"Close {w.name} by {later.timestamp:%H:%M} — {blocker[1]}."
                        )
                        break
            inside = f"about {indoor:.0f}" if indoor_is_estimate else f"{indoor:.1f}"
            open_target_f = target_for(open_hour.timestamp, schedule)
            return Decision(
                action="open",
                eligible_windows=[w.id for w in usable],
                open_at=open_hour.timestamp,
                close_at=close_at,
                reason=(
                    f"Outdoor {open_hour.temperature_f:.1f}°F at "
                    f"{open_hour.timestamp:%H:%M}, indoor {inside}°F "
                    f"(target {open_target_f:.0f}°F).{close_by}"
                ),
                warnings=notes,
                cause="cooling",
                expected_indoor_f=_predict_indoor_at(
                    indoor, outdoor[open_idx:], close_at, alpha_per_hr
                ),
            )

    if blocker_now is not None:
        return Decision(
            "close", [], None, now, blocker_now.now_text, cause=blocker_now.cause
        )

    if open_idx is not None and outdoor[open_idx].timestamp - now > lookahead:
        later_hour = outdoor[open_idx]
        return Decision(
            action="wait_until",
            eligible_windows=[w.id for w in usable],
            open_at=later_hour.timestamp,
            close_at=None,
            reason=(
                f"Next cooling window opens around {later_hour.timestamp:%H:%M} "
                f"(outdoor {later_hour.temperature_f:.1f}°F)."
            ),
            cause="not_yet",
        )
    if not windows:
        return Decision(
            "wait_until", [], None, None,
            "No windows are configured, so there is nothing to open.",
            cause="no_windows",
        )
    if windows_blocked:
        return Decision(
            "wait_until", [], None, None,
            "It's cool enough outside, but rain or wind rules out every window.",
            cause="windows_blocked",
        )
    if current.temperature_f > target_f + USEFUL_DELTA_OVER_TARGET_F:
        return Decision(
            "wait_until", [], None, None,
            (
                f"Outdoor {current.temperature_f:.1f}°F is cooler than inside but "
                f"still well above your {target_f:.0f}°F target."
            ),
            cause="not_useful",
        )
    return Decision(
        "wait_until", [], None, None,
        "No worthwhile cooling window right now.",
        cause="no_opportunity",
    )


def decide_actions(
    indoor_temp_f: float,
    hourly_forecast: Sequence[HourlyForecast],
    windows: Sequence[Window],
    now: datetime,
    *,
    schedule: DailySchedule | None = None,
    prefs: Prefs | None = None,
    comfort_floor: ComfortFloor | None = None,
    warnings: WarningPrefs | None = None,
    gating: Gating | None = None,
    open_windows: Iterable[str] | None = None,
) -> Decision:
    """`decide()` under its original name and argument order."""
    return decide(
        now, schedule, indoor_temp_f, hourly_forecast, gating,
        windows=windows, prefs=prefs, comfort_floor=comfort_floor,
        warnings=warnings, open_windows=open_windows,
    )


def _about_to_leave(now: datetime, schedule: DailySchedule) -> bool:
    """True if they leave the house so soon that a routine close can wait
    for the way out."""
    leave_at = _leave_time_on(now, schedule)
    if leave_at is None:
        return False
    return now < leave_at <= now + timedelta(minutes=CLOSE_ON_THE_WAY_OUT_MINUTES)


def _home_again_at(left_at: datetime) -> datetime:
    """When someone who left at `left_at` can use an "open" again: by the
    evening, and after `AWAY_HOLD_HOURS` at the latest."""
    evening = left_at.replace(hour=EVENING_START_HOUR, minute=0, second=0, microsecond=0)
    latest = left_at + timedelta(hours=AWAY_HOLD_HOURS)
    return min(evening, latest) if left_at < evening else latest


def _out_for_the_day(when: datetime, schedule: DailySchedule) -> bool:
    """True between a day's `leave_at` and when they're taken to be home."""
    leave_at = _leave_time_on(when, schedule)
    return leave_at is not None and leave_at <= when < _home_again_at(leave_at)


def should_notify(
    rec: Decision,
    last_action: str | None,
    now: datetime,
    *,
    schedule: DailySchedule | None = None,
    prefs: Prefs | None = None,
) -> bool:
    """Apply dedup + quiet-hours + daily-schedule rules to a decision.

    - Never notify the same action twice in a row (dedup).
    - Quiet hours suppress OPEN but NOT CLOSE.
    - CLOSE only fires if the user was previously told to OPEN.
    - A routine "it warmed up" CLOSE shortly before the day's `leave_at` is
      suppressed (the user closes on the way out). Closes for any other
      cause — smoke, rain, the comfort floor — always fire.
    - WAIT_UNTIL and summaries never notify from here.
    """
    schedule = schedule or DailySchedule()
    prefs = prefs or Prefs()

    if rec.action == "open":
        return last_action != "open" and not is_quiet_hours(now, prefs)
    if rec.action == "close":
        if last_action != "open":
            return False
        if rec.cause in ROUTINE_CLOSE_CAUSES and _about_to_leave(now, schedule):
            return False
        return True
    return False


@dataclass(frozen=True)
class WindowState:
    """What the user has been told so far — the engine's only memory.

    `open_windows` are the window ids from the last OPEN that haven't been
    asked closed since. `away_since` is set when the user is assumed to
    have closed up and left for the day (see `advance`). `opens_at` is the
    hour the last OPEN named, if it was still ahead: until then the
    windows are shut, whatever `last_action` says. `last_close_cause` and
    `last_close_at` describe the last CLOSE sent, whole or partial.
    """

    last_action: str | None = None
    last_action_at: datetime | None = None
    open_windows: tuple[str, ...] = ()
    away_since: datetime | None = None
    opens_at: datetime | None = None
    last_close_cause: str | None = None
    last_close_at: datetime | None = None


def opening_is_ahead(state: WindowState, now: datetime) -> bool:
    """True if the user was told to open at a time that hasn't come yet."""
    return state.last_action == "open" and state.opens_at is not None and now < state.opens_at


def windows_open_now(state: WindowState, now: datetime) -> tuple[str, ...]:
    """The windows that are open at `now`, if the user did as they were told."""
    return () if opening_is_ahead(state, now) else state.open_windows


def recent_close_cause(state: WindowState, now: datetime) -> str | None:
    """Why the user was last told to close, while that is recent enough to
    want a margin before opening again (see `_global_blocker`)."""
    if state.last_close_at is None:
        return None
    if now - state.last_close_at >= timedelta(hours=REOPEN_MARGIN_HOURS):
        return None
    return state.last_close_cause


@dataclass(frozen=True)
class IndoorEstimate:
    """Where the indoor temperature has probably got to since it was typed in.

    `typed_f` and `typed_at` say which reading this follows from (`typed_at`
    is only ever compared, never read as a time). A new reading starts a
    new estimate.
    """

    temperature_f: float
    at: datetime
    typed_f: float
    typed_at: str | None = None


def track_indoor(
    previous: IndoorEstimate | None,
    typed_f: float,
    typed_at: str | None,
    state: WindowState,
    now: datetime,
    outdoor_f: float | None,
) -> IndoorEstimate:
    """Carry the estimate of the indoor temperature forward to `now`.

    A typed-in reading was true at that moment. Taking it as true all night
    would mean never saying "close" at the comfort floor. So:

    - With the windows open, the estimate follows the outdoor air.
    - With them shut it holds overnight, unless it's warmer outside. During
      the day it drifts back toward the typed reading, which stands for
      what the house does by itself (sun, people, air conditioning), or
      toward the outdoor air if that is hotter. That brings it back up in
      time for the next evening, and not at dawn, when a house that was
      closed at its floor would be told to open again.
    - It never goes above the typed reading: this may not claim the house
      is hotter than its owner said.

    `now` should be in the house's local time. `state` says when the
    windows were open. With no `outdoor_f` (the weather can't be reached)
    the estimate stays where it was, and catches up once the weather is
    back. After `MAX_ESTIMATE_GAP_HOURS` without a poll there is nothing
    sensible to catch up from, and the typed reading counts again.
    """
    fresh = IndoorEstimate(typed_f, now, typed_f, typed_at)
    if previous is None or (previous.typed_f, previous.typed_at) != (typed_f, typed_at):
        return fresh
    elapsed = (now - previous.at).total_seconds() / 3600.0
    if elapsed > MAX_ESTIMATE_GAP_HOURS:
        return fresh
    if outdoor_f is None or elapsed <= 0:
        return previous

    open_for = 0.0
    if state.last_action == "open" and state.open_windows:
        open_for = elapsed
        if state.opens_at is not None:
            # Told ahead of time: shut until the hour that was named.
            since = (now - state.opens_at).total_seconds() / 3600.0
            open_for = min(elapsed, max(0.0, since))

    # Usually one 15-minute step; an hour at a time if polls were missed.
    estimate_f = previous.temperature_f
    clock = now.hour + now.minute / 60.0
    left = elapsed
    while left > 1e-9:
        is_open = left <= open_for
        step = min(left, 1.0) if is_open else min(left - open_for, 1.0)
        daytime = DRIFT_START_HOUR <= (clock - left) % 24 < DRIFT_END_HOUR
        if is_open:
            toward_f, alpha = outdoor_f, DEFAULT_OPEN_ALPHA_PER_HR
        elif daytime:
            toward_f, alpha = max(typed_f, outdoor_f), DEFAULT_CLOSED_ALPHA_PER_HR
        else:
            toward_f, alpha = max(estimate_f, outdoor_f), DEFAULT_CLOSED_ALPHA_PER_HR
        estimate_f = toward_f + (estimate_f - toward_f) * math.exp(-alpha * step)
        estimate_f = min(typed_f, estimate_f)
        left -= step
    return IndoorEstimate(estimate_f, now, typed_f, typed_at)


def indoor_to_use(estimate: IndoorEstimate) -> tuple[float, bool]:
    """(°F, whether that is an estimate) to give `decide`: the reading as
    typed until the estimate has clearly moved away from it."""
    if abs(estimate.temperature_f - estimate.typed_f) < ESTIMATE_MOVED_F:
        return estimate.typed_f, False
    return estimate.temperature_f, True


def first_leave_between(
    after: datetime, until: datetime, schedule: DailySchedule
) -> datetime | None:
    """The first `leave_at` later than `after` and no later than `until`."""
    day = after
    for _ in range(MAX_LEAVE_SCAN_DAYS):
        if day.date() > until.date():
            break
        leave_at = _leave_time_on(day, schedule)
        if leave_at is not None and after < leave_at <= until:
            return leave_at
        day = day + timedelta(days=1)
    return None


def advance(
    decision: Decision,
    state: WindowState | None,
    now: datetime,
    *,
    schedule: DailySchedule | None = None,
    prefs: Prefs | None = None,
) -> tuple[bool, WindowState]:
    """Decide whether `decision` is worth a notification, and what the user
    will have been told afterwards. Pure: returns (notify, new state).

    The rules:

    - OPEN notifies once, and never during quiet hours (it'll fire when
      they end if it still applies). If it names an hour still ahead,
      nothing more is sent until then: the windows are shut, so there is
      nothing to close, and if things have changed by then the CLOSE goes
      out at that hour.
    - With some windows open already, an OPEN for others (the rain on that
      side has passed) notifies for just those; see `news_in`.
    - CLOSE only notifies if the user was told to OPEN. A partial CLOSE
      names just the affected windows and the rest stay "open".
    - A routine "it warmed up" CLOSE shortly before today's `leave_at` is
      skipped: the user closes on the way out.
    - When a `leave_at` passes while windows are open, the user is assumed
      to have closed up and left, and no CLOSE is sent.
    - No OPEN is sent to someone who is out: from `leave_at` until the
      evening, or for `AWAY_HOLD_HOURS` if that is shorter.
    - A missing forecast is not advice. It changes nothing.
    - WAIT_UNTIL and summaries never notify from here.
    """
    schedule = schedule or DailySchedule()
    prefs = prefs or Prefs()
    state = state or WindowState()

    if decision.cause == "no_forecast":
        return False, state

    if state.last_action == "open" and state.last_action_at is not None:
        # Did a leave time pass since the windows were opened?
        left_at = first_leave_between(state.opens_at or state.last_action_at, now, schedule)
        if left_at is not None:
            state = WindowState("close", left_at, (), left_at)

    if state.away_since is not None:
        if decision.action == "open" and now < _home_again_at(state.away_since):
            return False, state
        state = replace(state, away_since=None)

    if opening_is_ahead(state, now):
        return False, state

    if decision.action == "open":
        if is_quiet_hours(now, prefs):
            return False, state
        start = max(now, decision.open_at) if decision.open_at is not None else now
        opens_at = start if start - now > timedelta(minutes=OPEN_SOON_MINUTES) else None
        if state.last_action == "open":
            more = tuple(w for w in decision.eligible_windows if w not in state.open_windows)
            worth_it = decision.close_at is None or decision.close_at - now >= timedelta(
                minutes=MIN_USEFUL_OPEN_MINUTES
            )
            if not more or opens_at is not None or not worth_it:
                return False, state
            return True, replace(
                state, open_windows=state.open_windows + more,
                last_close_cause=None, last_close_at=None,
            )
        if _out_for_the_day(start, schedule):
            return False, state
        return True, WindowState(
            "open", now, tuple(decision.eligible_windows), opens_at=opens_at
        )

    if decision.action == "close":
        if state.last_action != "open":
            return False, state
        if decision.eligible_windows:
            closing = [w for w in decision.eligible_windows if w in state.open_windows]
            if not closing:
                return False, state
            remaining = tuple(w for w in state.open_windows if w not in closing)
            if remaining:
                return True, replace(
                    state, open_windows=remaining,
                    last_close_cause=decision.cause, last_close_at=now,
                )
        elif decision.cause in ROUTINE_CLOSE_CAUSES and _about_to_leave(now, schedule):
            return False, state
        return True, WindowState(
            "close", now, last_close_cause=decision.cause, last_close_at=now
        )

    return False, state


def news_in(decision: Decision, before: WindowState, after: WindowState) -> Decision:
    """`decision` cut down to what is new to the user, for the notification.

    `before` and `after` are the states either side of `advance`. Someone
    whose bathroom window is open and who can now open the bedroom too
    should read "Open: Bedroom", not "Open the windows".
    """
    added_to = (
        decision.action == "open"
        and before.last_action == after.last_action == "open"
        and before.last_action_at == after.last_action_at
    )
    if not added_to:
        return decision
    more = [w for w in after.open_windows if w not in before.open_windows]
    return replace(decision, eligible_windows=more)


def format_notification(
    decision: Decision, windows: Sequence[Window] = (), now: datetime | None = None
) -> tuple[str, str]:
    """The (title, body) to show for a decision. Titles are verbs.

    An OPEN can be issued up to `OPEN_LOOKAHEAD_HOURS` ahead (so it arrives
    before bedtime rather than during quiet hours). Pass `now` and the title
    says when: "Open the windows at 23:00". Acting on a bare "Open the
    windows" two hours early would let the warm evening air in.
    """
    names = {w.id: w.name for w in windows}
    listed = ", ".join(names.get(w, w) for w in decision.eligible_windows)
    covers_all = len(decision.eligible_windows) >= len(names)
    if decision.action == "open":
        later = (
            now is not None
            and decision.open_at is not None
            and decision.open_at - now > timedelta(minutes=OPEN_SOON_MINUTES)
        )
        if covers_all or not listed:
            title = "Open the windows"
            if later:
                title += f" at {decision.open_at:%H:%M}"
        elif later:
            title = f"Open at {decision.open_at:%H:%M}: {listed}"
        else:
            title = f"Open: {listed}"
        return title, " ".join([decision.reason, *decision.warnings])
    if decision.action == "close":
        title = "Close the windows" if covers_all or not listed else f"Close: {listed}"
        return title, decision.reason
    if decision.action == "summary":
        return "Missed some free cooling", decision.reason
    return "Keep the windows closed", decision.reason


def summarize_missed_opportunity(
    forecast: Sequence[HourlyForecast],
    indoor_temp_f: float,
    prefs: Prefs,
    target_f: float,
    warnings: WarningPrefs,
    gating: Gating | None = None,
) -> Decision | None:
    """Build a 'you missed a cooling window' summary for the morning. Returns
    None when nothing notable happened."""
    cool_hours = [
        h for h in forecast
        if _hour_passes_open_criteria(h, indoor_temp_f, prefs, target_f, warnings, gating)
    ]
    if not cool_hours:
        return None
    coolest = min(cool_hours, key=lambda h: h.temperature_f)
    delta = indoor_temp_f - coolest.temperature_f
    return Decision(
        action="summary",
        eligible_windows=[],
        open_at=coolest.timestamp,
        close_at=None,
        reason=(
            f"Overnight low {coolest.temperature_f:.1f}°F at "
            f"{coolest.timestamp:%H:%M} — {delta:.1f}°F of free cooling "
            f"if windows had been open."
        ),
        cause="missed",
    )


def project_timeline(
    schedule: DailySchedule | None,
    indoor: float,
    outdoor: Sequence[HourlyForecast],
    gating: Gating | None = None,
    *,
    windows: Sequence[Window] = (),
    prefs: Prefs | None = None,
    comfort_floor: ComfortFloor | None = None,
    warnings: WarningPrefs | None = None,
    windows_open_now: bool = False,
    closed_for: str | None = None,
    alpha_open_per_hr: float = DEFAULT_OPEN_ALPHA_PER_HR,
    alpha_closed_per_hr: float = DEFAULT_CLOSED_ALPHA_PER_HR,
) -> list[TimelinePoint]:
    """Project the plan across the forecast, hour by hour, for charts.

    Walks the forecast applying the same rules as `decide()`: windows go
    open when an hour is worth opening for and stay open until a blocker or
    the comfort floor says otherwise, while the indoor temperature relaxes
    toward outdoor at the open or closed rate. This is a picture of the
    plan, not a promise — it knows nothing about when you actually leave.
    """
    schedule = schedule or DailySchedule()
    gating = gating or Gating()
    prefs = prefs or Prefs()
    comfort_floor = comfort_floor or ComfortFloor()
    warnings = warnings or WarningPrefs()
    windows = list(windows)
    sector_per_window = any(w.on_bad_wind_sector for w in windows)
    sector_global = warnings.bad_wind_sector_deg is not None and not sector_per_window

    points: list[TimelinePoint] = []
    cur_t = indoor
    is_open = windows_open_now
    prev_ts: datetime | None = None
    for hour in outdoor:
        if prev_ts is not None:
            dt_hr = max(0.0, (hour.timestamp - prev_ts).total_seconds() / 3600.0)
            alpha = alpha_open_per_hr if is_open else alpha_closed_per_hr
            cur_t = hour.temperature_f + (cur_t - hour.temperature_f) * math.exp(-alpha * dt_hr)
        prev_ts = hour.timestamp

        margin_for = None if is_open else closed_for
        has_window = any(
            _window_blocker(w, hour, warnings, sector_per_window, margin_for) is None
            for w in windows
        )
        safe = (
            has_window
            and cur_t > comfort_floor.min_indoor_f
            and _global_blocker(
                hour, cur_t, prefs, warnings, gating, sector_global, is_open, margin_for
            ) is None
        )
        if is_open:
            is_open = safe
        else:
            target_f = target_for(hour.timestamp, schedule)
            is_open = (
                safe
                and hour.temperature_f <= target_f + USEFUL_DELTA_OVER_TARGET_F
                and _room_to_cool(cur_t, target_f, comfort_floor, prefs)
            )
        points.append(TimelinePoint(hour.timestamp, hour.temperature_f, cur_t, is_open))
    return points
