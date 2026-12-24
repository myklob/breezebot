"""The engine parity corpus.

`tests/fixtures/engine_corpus.json` is a list of engine inputs with the
outputs the Python engine gives for them. The TypeScript port in
`workers/engine/` runs the same file and must produce the same outputs,
which is how "both implementations behave identically" is enforced.

The corpus is generated, deterministically, by this module:

    python -m tests.corpus --write

Regenerate it whenever engine behaviour changes on purpose. A test fails
if the checked-in file is stale, and the TypeScript tests then fail until
the port is brought back in line.

JSON shapes: a timestamp is `{"epoch": <seconds>, "offset": <minutes east of
UTC>}`; clock times are "HH:MM"; everything else mirrors the model fields
(and the preferences document in docs/API.md).
"""
from __future__ import annotations

import json
import random
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from nightcool.engine import (
    Decision,
    HourlyForecast,
    WindowState,
    advance,
    decide,
    format_notification,
    project_timeline,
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


CORPUS_PATH = Path(__file__).parent / "fixtures" / "engine_corpus.json"
PRESETS_PATH = Path(__file__).parent / "fixtures" / "presets.json"
SEED = 20240615


# ---- JSON encoding ---------------------------------------------------------

def enc_dt(dt: datetime | None) -> dict[str, int] | None:
    if dt is None:
        return None
    offset = dt.utcoffset()
    assert offset is not None, "corpus timestamps must be timezone-aware"
    return {"epoch": int(dt.timestamp()), "offset": int(offset.total_seconds() // 60)}


def dec_dt(data: dict[str, int] | None) -> datetime | None:
    if data is None:
        return None
    return datetime.fromtimestamp(data["epoch"], timezone(timedelta(minutes=data["offset"])))


def _hhmm(value: time | None) -> str | None:
    return value.strftime("%H:%M") if value is not None else None


def enc_hour(h: HourlyForecast) -> dict[str, Any]:
    return {
        "timestamp": enc_dt(h.timestamp),
        "temperature_f": h.temperature_f,
        "wind_speed_mph": h.wind_speed_mph,
        "wind_gust_mph": h.wind_gust_mph,
        "wind_direction_deg": h.wind_direction_deg,
        "rain_chance_pct": h.rain_chance_pct,
        "dew_point_f": h.dew_point_f,
        "aqi": h.aqi,
    }


def dec_hour(d: dict[str, Any]) -> HourlyForecast:
    return HourlyForecast(**{**d, "timestamp": dec_dt(d["timestamp"])})


def enc_schedule(s: DailySchedule) -> dict[str, Any]:
    return {
        day: {
            "target_f": getattr(s, day).target_f,
            "leave_at": _hhmm(getattr(s, day).leave_at),
            "home_all_day": getattr(s, day).home_all_day,
        }
        for day in WEEKDAY_KEYS
    }


def enc_prefs(p: Prefs) -> dict[str, Any]:
    return {
        "hysteresis_f": p.hysteresis_f,
        "min_tolerable_outdoor_f": p.min_tolerable_outdoor_f,
        "quiet_hours_start": _hhmm(p.quiet_hours_start),
        "quiet_hours_end": _hhmm(p.quiet_hours_end),
    }


def enc_warnings(w: WarningPrefs) -> dict[str, Any]:
    return {
        "warn_on_rain": w.warn_on_rain,
        "max_rain_chance_pct": w.max_rain_chance_pct,
        "warn_on_gusts": w.warn_on_gusts,
        "max_gust_mph": w.max_gust_mph,
        "bad_wind_sector_deg": (
            list(w.bad_wind_sector_deg) if w.bad_wind_sector_deg is not None else None
        ),
    }


def enc_gating(g: Gating) -> dict[str, Any]:
    return {"max_dew_point_f": g.max_dew_point_f, "max_aqi": g.max_aqi}


def enc_window(w: Window) -> dict[str, Any]:
    return w.model_dump(mode="json")


def enc_decision(d: Decision) -> dict[str, Any]:
    return {
        "action": d.action,
        "eligible_windows": list(d.eligible_windows),
        "open_at": enc_dt(d.open_at),
        "close_at": enc_dt(d.close_at),
        "reason": d.reason,
        "warnings": list(d.warnings),
        "cause": d.cause,
        "expected_indoor_f": d.expected_indoor_f,
    }


def dec_decision(d: dict[str, Any]) -> Decision:
    return Decision(
        action=d["action"],
        eligible_windows=list(d["eligible_windows"]),
        open_at=dec_dt(d["open_at"]),
        close_at=dec_dt(d["close_at"]),
        reason=d["reason"],
        warnings=list(d["warnings"]),
        cause=d["cause"],
        expected_indoor_f=d["expected_indoor_f"],
    )


def enc_state(s: WindowState) -> dict[str, Any]:
    return {
        "last_action": s.last_action,
        "last_action_at": enc_dt(s.last_action_at),
        "open_windows": list(s.open_windows),
        "away_since": enc_dt(s.away_since),
    }


def dec_state(d: dict[str, Any]) -> WindowState:
    return WindowState(
        last_action=d["last_action"],
        last_action_at=dec_dt(d["last_action_at"]),
        open_windows=tuple(d["open_windows"]),
        away_since=dec_dt(d["away_since"]),
    )


# ---- running a case from its JSON ---------------------------------------------

def run_case(case: dict[str, Any]) -> Any:
    """Evaluate one corpus case from its JSON input; returns JSON output."""
    i = case["input"]
    kind = case["kind"]
    if kind == "decide":
        decision = decide(
            dec_dt(i["now"]),
            DailySchedule.model_validate(i["schedule"]),
            i["indoor"],
            [dec_hour(h) for h in i["outdoor"]],
            Gating.model_validate(i["gating"]),
            windows=[Window.model_validate(w) for w in i["windows"]],
            prefs=Prefs.model_validate(i["prefs"]),
            comfort_floor=ComfortFloor.model_validate(i["comfort_floor"]),
            warnings=WarningPrefs.model_validate(i["warnings"]),
            open_windows=i["open_windows"],
        )
        return enc_decision(decision)
    if kind == "advance":
        notify, state = advance(
            dec_decision(i["decision"]),
            dec_state(i["state"]),
            dec_dt(i["now"]),
            schedule=DailySchedule.model_validate(i["schedule"]),
            prefs=Prefs.model_validate(i["prefs"]),
        )
        return {"notify": notify, "state": enc_state(state)}
    if kind == "timeline":
        points = project_timeline(
            DailySchedule.model_validate(i["schedule"]),
            i["indoor"],
            [dec_hour(h) for h in i["outdoor"]],
            Gating.model_validate(i["gating"]),
            windows=[Window.model_validate(w) for w in i["windows"]],
            prefs=Prefs.model_validate(i["prefs"]),
            comfort_floor=ComfortFloor.model_validate(i["comfort_floor"]),
            warnings=WarningPrefs.model_validate(i["warnings"]),
            windows_open_now=i["windows_open_now"],
        )
        return [
            {
                "timestamp": enc_dt(p.timestamp),
                "outdoor_f": p.outdoor_f,
                "indoor_f": p.indoor_f,
                "windows_open": p.windows_open,
            }
            for p in points
        ]
    if kind == "format":
        title, body = format_notification(
            dec_decision(i["decision"]),
            [Window.model_validate(w) for w in i["windows"]],
            dec_dt(i["now"]) if i.get("now") is not None else None,
        )
        return {"title": title, "body": body}
    raise ValueError(f"unknown case kind {kind!r}")


# ---- hand-written scenarios (one per behaviour worth pinning) --------------------

UTC = timezone.utc
DENVER = timezone(timedelta(hours=-6))
SAT_8PM = datetime(2024, 6, 15, 20, 0, tzinfo=DENVER)     # Saturday
MON_8PM = datetime(2024, 6, 17, 20, 0, tzinfo=DENVER)     # Monday


def _hours(start: datetime, temps: list[float], **overrides: Any) -> list[HourlyForecast]:
    out = []
    for i, temp in enumerate(temps):
        fields = dict(
            timestamp=start + timedelta(hours=i),
            temperature_f=float(temp),
            wind_speed_mph=5.0,
            wind_gust_mph=5.0,
            wind_direction_deg=270.0,
            rain_chance_pct=0.0,
            dew_point_f=None,
            aqi=None,
        )
        for key, value in overrides.items():
            fields[key] = value[i] if isinstance(value, list) else value
        out.append(HourlyForecast(**fields))
    return out


def _home_all_week(target_f: float = 65.0) -> DailySchedule:
    day = DaySchedule(target_f=target_f, home_all_day=True)
    return DailySchedule(**{k: day for k in WEEKDAY_KEYS})


def _commuter(target_f: float = 65.0) -> DailySchedule:
    weekday = DaySchedule(target_f=target_f, leave_at=time(7, 30))
    weekend = DaySchedule(target_f=target_f, home_all_day=True)
    return DailySchedule(
        mon=weekday, tue=weekday, wed=weekday, thu=weekday, fri=weekday,
        sat=weekend, sun=weekend,
    )


def _decide_input(
    now: datetime,
    indoor: float,
    outdoor: list[HourlyForecast],
    *,
    schedule: DailySchedule | None = None,
    gating: Gating | None = None,
    windows: list[Window] | None = None,
    prefs: Prefs | None = None,
    floor: float = 10.0,
    warnings: WarningPrefs | None = None,
    open_windows: list[str] | None = None,
) -> dict[str, Any]:
    if windows is None:
        windows = [Window(id="bedroom", name="Bedroom")]
    return {
        "now": enc_dt(now),
        "schedule": enc_schedule(schedule or _home_all_week()),
        "indoor": float(indoor),
        "outdoor": [enc_hour(h) for h in outdoor],
        "gating": enc_gating(gating or Gating()),
        "windows": [enc_window(w) for w in windows],
        "prefs": enc_prefs(prefs or Prefs()),
        "comfort_floor": {"min_indoor_f": float(floor)},
        "warnings": enc_warnings(warnings or WarningPrefs()),
        "open_windows": list(open_windows or []),
    }


def _scenarios() -> list[dict[str, Any]]:
    two = [
        Window(id="exposed", name="Front window", exposure=Exposure.EXPOSED),
        Window(id="bath", name="Bathroom", exposure=Exposure.TILED),
    ]
    sided = [
        Window(id="east", name="East", on_bad_wind_sector=True),
        Window(id="west", name="West"),
    ]
    loose = [Window(id="loose", name="Porch door", security=Security.UNSECURE)]
    sector = WarningPrefs(bad_wind_sector_deg=(60.0, 120.0))
    rain = WarningPrefs(warn_on_rain=True)
    cool12 = _hours(SAT_8PM, [62.0] * 12)

    cases: list[tuple[str, dict[str, Any]]] = [
        ("open: cool night, home all day", _decide_input(SAT_8PM, 71.0, cool12)),
        ("open: close by tomorrow's leave time",
         _decide_input(MON_8PM, 71.0, _hours(MON_8PM, [62.0] * 12), schedule=_commuter())),
        ("open: close when it warms back up",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [62.0, 62.0, 62.0, 75.0, 80.0]))),
        ("open: starts within the look-ahead",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [78.0, 62.0, 62.0, 62.0]))),
        ("open: comfort floor pulls the close time in",
         _decide_input(SAT_8PM, 75.0, _hours(SAT_8PM, [52.0] * 12), floor=65.0)),
        ("open: humidity ends the window",
         _decide_input(SAT_8PM, 75.0,
                       _hours(SAT_8PM, [65.0] * 8,
                              dew_point_f=[50.0, 50.0, 50.0, 66.5, 66.5, 66.5, 66.5, 66.5]),
                       gating=Gating(max_dew_point_f=60.0))),
        ("open: one window must close early for rain",
         _decide_input(SAT_8PM, 71.0,
                       _hours(SAT_8PM, [62.0] * 8,
                              rain_chance_pct=[0.0, 0.0, 0.0, 80.0, 0.0, 0.0, 0.0, 0.0]),
                       windows=two, warnings=rain)),
        ("open: only the tiled window while it rains",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [62.0] * 6, rain_chance_pct=80.0),
                       windows=two, warnings=rain)),
        ("open: flagged window sits out a bad wind",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [62.0] * 6, wind_direction_deg=90.0),
                       windows=sided, warnings=sector)),
        ("open: already open, inside the hysteresis band",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [70.0] * 6),
                       schedule=_home_all_week(68.0), open_windows=["bedroom"])),
        ("open: already open and below the target, still banking cool",
         _decide_input(SAT_8PM, 66.0, _hours(SAT_8PM, [58.0] * 6),
                       schedule=_home_all_week(68.0), floor=60.0, open_windows=["bedroom"])),
        ("open: only the tiled window, starting in an hour",
         _decide_input(SAT_8PM, 71.0,
                       _hours(SAT_8PM, [78.0, 62.0, 62.0, 62.0], rain_chance_pct=80.0),
                       windows=two, warnings=rain)),
        ("wait: closed up and already at the target",
         _decide_input(SAT_8PM, 64.2, _hours(SAT_8PM, [60.0] * 6),
                       schedule=_home_all_week(68.0), floor=64.0)),
        ("wait: closed up, exactly at the target",
         _decide_input(SAT_8PM, 68.0, _hours(SAT_8PM, [60.0] * 6),
                       schedule=_home_all_week(68.0), floor=60.0)),
        ("open: closed up, a hair over the target",
         _decide_input(SAT_8PM, 68.1, _hours(SAT_8PM, [60.0] * 6),
                       schedule=_home_all_week(68.0), floor=60.0)),
        ("wait: closed up, barely clear of a floor set above the target",
         _decide_input(SAT_8PM, 70.5, _hours(SAT_8PM, [60.0] * 6),
                       schedule=_home_all_week(65.0), floor=70.0)),
        ("wait: at the target, even though the air outside is smoky later",
         _decide_input(SAT_8PM, 66.0,
                       _hours(SAT_8PM, [60.0] * 4, aqi=[40.0, 180.0, 180.0, 180.0]),
                       schedule=_home_all_week(68.0), gating=Gating(max_aqi=100.0))),
        ("wait: no forecast", _decide_input(SAT_8PM, 71.0, [])),
        ("wait: next window is hours away",
         _decide_input(SAT_8PM, 80.0, _hours(SAT_8PM, [72.0, 72.0, 72.0, 72.0, 62.0, 62.0]))),
        ("wait: cooler than inside but well above target",
         _decide_input(SAT_8PM, 80.0, _hours(SAT_8PM, [71.0] * 6))),
        ("wait: no windows configured", _decide_input(SAT_8PM, 71.0, cool12, windows=[])),
        ("wait: rain rules out every window",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [62.0] * 6, rain_chance_pct=80.0),
                       warnings=rain)),
        ("close: too cold outside", _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [45.0] * 6))),
        ("close: warmer outside than in", _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [75.5] * 6))),
        ("close: hysteresis, one degree is not enough",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [70.0] * 6), schedule=_home_all_week(68.0))),
        ("close: indoor at the comfort floor",
         _decide_input(SAT_8PM, 72.0, _hours(SAT_8PM, [55.0] * 6), floor=72.0)),
        ("close: muggy", _decide_input(SAT_8PM, 75.0, _hours(SAT_8PM, [65.0] * 6, dew_point_f=70.5),
                                       gating=Gating(max_dew_point_f=60.0))),
        ("close: AQI 150 over a limit of 100",
         _decide_input(SAT_8PM, 75.0, _hours(SAT_8PM, [62.0] * 6, aqi=150.0),
                       gating=Gating(max_aqi=100.0))),
        ("close: smoke now even though it clears soon",
         _decide_input(SAT_8PM, 75.0,
                       _hours(SAT_8PM, [62.0] * 4, aqi=[180.0, 40.0, 40.0, 40.0]),
                       gating=Gating(max_aqi=100.0))),
        ("close: whole-house wind sector",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [62.0] * 6, wind_direction_deg=90.0),
                       warnings=sector)),
        ("close: wind sector wrapping north",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [62.0] * 6, wind_direction_deg=5.0),
                       warnings=WarningPrefs(bad_wind_sector_deg=(350.0, 10.0)))),
        ("close: just the exposed window, for rain",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [62.0] * 6, rain_chance_pct=80.0),
                       windows=two, warnings=rain, open_windows=["exposed", "bath"])),
        ("close: just the unlatched door, for gusts",
         _decide_input(SAT_8PM, 80.0, _hours(SAT_8PM, [72.0] * 6, wind_gust_mph=30.5),
                       windows=loose, warnings=WarningPrefs(warn_on_gusts=True),
                       open_windows=["loose"])),
        ("close: just the flagged window, for wind",
         _decide_input(SAT_8PM, 71.0, _hours(SAT_8PM, [62.0] * 6, wind_direction_deg=90.0),
                       windows=sided, warnings=sector, open_windows=["east", "west"])),
        ("format: half-to-even rounding in messages",
         _decide_input(SAT_8PM, 72.25, _hours(SAT_8PM, [62.25, 62.75, 60.5, 61.5]),
                       schedule=_home_all_week(66.5))),
    ]
    return [{"name": name, "kind": "decide", "input": data} for name, data in cases]


# ---- seeded random cases ---------------------------------------------------------

def _temp(rng: random.Random, lo: int, hi: int) -> float:
    """A temperature: whole, one-decimal, or a quarter (to exercise ties)."""
    pick = rng.random()
    if pick < 0.5:
        return float(rng.randint(lo, hi))
    if pick < 0.8:
        return round(rng.uniform(lo, hi), 1)
    return rng.randint(lo * 4, hi * 4) / 4


def _rand_time(rng: random.Random) -> time:
    return time(rng.randint(0, 23), rng.choice([0, 15, 30, 45]))


def _rand_schedule(rng: random.Random) -> DailySchedule:
    days = {}
    for key in WEEKDAY_KEYS:
        home = rng.random() < 0.3
        days[key] = DaySchedule(
            target_f=_temp(rng, 62, 76),
            leave_at=None if home or rng.random() < 0.15 else _rand_time(rng),
            home_all_day=home,
        )
    return DailySchedule(**days)


def _rand_prefs(rng: random.Random) -> Prefs:
    return Prefs(
        hysteresis_f=rng.choice([0.0, 1.0, 2.5, 2.5, 4.0]),
        min_tolerable_outdoor_f=float(rng.choice([45, 50, 50, 55, 60])),
        quiet_hours_start=rng.choice([time(22, 30), time(21, 0), time(23, 45), time(1, 0)]),
        quiet_hours_end=rng.choice([time(6, 0), time(7, 15), time(5, 30)]),
    )


def _rand_warnings(rng: random.Random) -> WarningPrefs:
    sector = None
    if rng.random() < 0.4:
        sector = (float(rng.randint(0, 359)), float(rng.randint(0, 359)))
    return WarningPrefs(
        warn_on_rain=rng.random() < 0.5,
        max_rain_chance_pct=float(rng.choice([10, 20, 20, 40])),
        warn_on_gusts=rng.random() < 0.5,
        max_gust_mph=float(rng.choice([12, 18, 18, 25])),
        bad_wind_sector_deg=sector,
    )


def _rand_gating(rng: random.Random) -> Gating:
    return Gating(
        max_dew_point_f=float(rng.choice([58, 62, 65])) if rng.random() < 0.4 else None,
        max_aqi=float(rng.choice([50, 100, 150])) if rng.random() < 0.4 else None,
    )


WINDOW_IDS = ["bedroom", "office", "bath", "porch"]


def _rand_windows(rng: random.Random) -> list[Window]:
    count = rng.choice([0, 1, 1, 2, 3, 4])
    return [
        Window(
            id=WINDOW_IDS[i],
            name=WINDOW_IDS[i].title(),
            exposure=rng.choice(list(Exposure)),
            security=rng.choice(list(Security)),
            on_bad_wind_sector=rng.random() < 0.25,
        )
        for i in range(count)
    ]


def _rand_now(rng: random.Random) -> datetime:
    tz = timezone(timedelta(minutes=rng.choice([-480, -420, -360, -300, -240, 0, 330, 600])))
    start = datetime(2024, 1, 1, tzinfo=tz) + timedelta(
        days=rng.randint(0, 700), hours=rng.randint(0, 23), minutes=rng.choice([0, 7, 15, 30, 45, 59])
    )
    return start


def _rand_outdoor(rng: random.Random, now: datetime, count: int) -> list[HourlyForecast]:
    top = now.replace(minute=0)
    base = _temp(rng, 48, 88)
    drift = rng.choice([-3.0, -2.0, -1.0, 0.0, 1.0, 2.0])
    out = []
    for i in range(count):
        temp = base + drift * i + rng.choice([-1.5, -0.5, 0.0, 0.25, 0.5, 1.75])
        out.append(
            HourlyForecast(
                timestamp=top + timedelta(hours=i),
                temperature_f=round(temp * 4) / 4,
                wind_speed_mph=float(rng.randint(0, 20)),
                wind_gust_mph=float(rng.randint(0, 35)) + rng.choice([0.0, 0.5]),
                wind_direction_deg=float(rng.randint(0, 359)),
                rain_chance_pct=float(rng.choice([0, 0, 0, 5, 15, 30, 55, 70, 90])),
                dew_point_f=None if rng.random() < 0.2 else _temp(rng, 40, 72),
                aqi=None if rng.random() < 0.4 else float(rng.choice([20, 45, 80, 110, 160]))
                + rng.choice([0.0, 0.5]),
            )
        )
    return out


def _random_decide_cases(rng: random.Random, count: int) -> list[dict[str, Any]]:
    cases = []
    for n in range(count):
        now = _rand_now(rng)
        windows = _rand_windows(rng)
        ids = [w.id for w in windows]
        open_windows = [w for w in ids if rng.random() < 0.3]
        data = _decide_input(
            now,
            _temp(rng, 60, 84),
            _rand_outdoor(rng, now, rng.randint(0, 10)),
            schedule=_rand_schedule(rng),
            gating=_rand_gating(rng),
            windows=windows,
            prefs=_rand_prefs(rng),
            floor=float(rng.choice([10, 60, 62, 66, 70])),
            warnings=_rand_warnings(rng),
            open_windows=open_windows,
        )
        cases.append({"name": f"random decide {n}", "kind": "decide", "input": data})
    return cases


def _random_timeline_cases(rng: random.Random, count: int) -> list[dict[str, Any]]:
    cases = []
    for n in range(count):
        now = _rand_now(rng)
        data = _decide_input(
            now,
            _temp(rng, 60, 84),
            _rand_outdoor(rng, now, rng.randint(1, 10)),
            schedule=_rand_schedule(rng),
            gating=_rand_gating(rng),
            windows=_rand_windows(rng),
            prefs=_rand_prefs(rng),
            floor=float(rng.choice([10, 60, 66])),
            warnings=_rand_warnings(rng),
        )
        del data["now"], data["open_windows"]
        data["windows_open_now"] = rng.random() < 0.5
        cases.append({"name": f"random timeline {n}", "kind": "timeline", "input": data})
    return cases


def _random_advance_cases(rng: random.Random, count: int) -> list[dict[str, Any]]:
    cases = []
    for n in range(count):
        now = _rand_now(rng)
        last_action = rng.choice([None, "open", "open", "close"])
        back = timedelta(minutes=rng.choice([5, 45, 180, 600, 900, 1500, 4000, 9000]))
        state = WindowState(
            last_action=last_action,
            last_action_at=None if rng.random() < 0.1 else now - back,
            open_windows=tuple(w for w in WINDOW_IDS if rng.random() < 0.5)
            if last_action == "open" else (),
            away_since=None if rng.random() < 0.75
            else now - timedelta(minutes=rng.choice([10, 200, 470, 490, 900])),
        )
        action = rng.choice(["open", "open", "close", "close", "wait_until", "summary"])
        eligible: list[str] = []
        if action == "open":
            eligible = [w for w in WINDOW_IDS if rng.random() < 0.6] or ["bedroom"]
        elif action == "close" and rng.random() < 0.4:
            eligible = [w for w in WINDOW_IDS if rng.random() < 0.4]
        decision = Decision(
            action, eligible, None, None, "because",
            cause=rng.choice(["cooling", "warmup", None, "rain", "air_quality", "comfort_floor"]),
        )
        cases.append({
            "name": f"random advance {n}",
            "kind": "advance",
            "input": {
                "decision": enc_decision(decision),
                "state": enc_state(state),
                "now": enc_dt(now),
                "schedule": enc_schedule(_rand_schedule(rng)),
                "prefs": enc_prefs(_rand_prefs(rng)),
            },
        })
    return cases


def _format_cases(
    decide_cases: list[dict[str, Any]], clocked: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Notification text for the decisions the decide cases produced.

    `decide_cases` are formatted without a clock (the title is the bare
    verb). Every OPEN among `clocked` is formatted again with the time the
    decision was made, which is what puts "at 21:00" in the title when the
    opening hour is still ahead.
    """
    cases = []
    for case in decide_cases:
        cases.append({
            "name": f"format: {case['name']}",
            "kind": "format",
            "input": {
                "decision": run_case(case), "windows": case["input"]["windows"], "now": None,
            },
        })
    for case in clocked:
        decision = run_case(case)
        if decision["action"] != "open":
            continue
        cases.append({
            "name": f"format with the clock: {case['name']}",
            "kind": "format",
            "input": {
                "decision": decision,
                "windows": case["input"]["windows"],
                "now": case["input"]["now"],
            },
        })
    return cases


def build_corpus() -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    decide_cases = _scenarios() + _random_decide_cases(rng, 140)
    cases = (
        decide_cases
        + _random_timeline_cases(rng, 30)
        + _random_advance_cases(rng, 120)
        + _format_cases(decide_cases[::3], decide_cases)
    )
    for case in cases:
        case["expected"] = run_case(case)
    return cases


def dumps(cases: list[dict[str, Any]]) -> str:
    """One case per line: diffable, and small enough to keep in the repo."""
    lines = [json.dumps(c, separators=(",", ":"), ensure_ascii=False) for c in cases]
    return "[\n" + ",\n".join(lines) + "\n]\n"


def presets_json() -> str:
    """The preset table, for the TypeScript copy to be checked against."""
    from dataclasses import asdict

    from nightcool.presets import PRESETS

    table = {
        key: {**asdict(p), "band_f": list(p.band_f) if p.band_f else None}
        for key, p in PRESETS.items()
    }
    return json.dumps(table, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    files = {CORPUS_PATH: dumps(build_corpus()), PRESETS_PATH: presets_json()}
    if "--write" in argv:
        for path, text in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path} ({len(text) // 1024} KB)")
        return 0
    stale = [
        path for path, text in files.items()
        if not path.exists() or path.read_text(encoding="utf-8") != text
    ]
    if not stale:
        print("fixtures are up to date")
        return 0
    print(f"stale: {', '.join(p.name for p in stale)}; run: python -m tests.corpus --write")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
