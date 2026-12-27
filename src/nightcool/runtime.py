"""Everything between "config and state on disk" and "one engine decision".

The daemon, the web API and the CLI all need the same steps: find the
house, work out its time zone, read the indoor temperature, fetch weather
and air quality, load what the user was last told, and run the engine.
`Runtime.snapshot()` does that once, in one place. The engine itself stays
pure — all the I/O lives here and in `providers/`.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import AppConfig, ConfigStore, IndoorSourceKind, IndoorTempConfig
from .engine import (
    Decision,
    HourlyForecast,
    IndoorEstimate,
    WindowState,
    decide,
    indoor_to_use,
    recent_close_cause,
    target_for,
    track_indoor,
    windows_open_now,
)
from .notifiers import Notifier, make_notifier
from .providers.aqi import (
    AqiProvider,
    AqiReading,
    AqiUnavailable,
    apply_aqi,
    make_aqi_provider,
)
from .providers.geocode import GeocodeError, GeocodeResult, geocode
from .providers.indoor import SourceUnavailable, make_source
from .providers.weather import (
    CachedWeatherProvider,
    NWSProvider,
    WeatherError,
    WeatherProvider,
)
from .state import (
    get_indoor_temp_or_none,
    list_subscriptions,
    read_state,
    remove_subscription,
    update_state,
)


logger = logging.getLogger("nightcool.runtime")

# How much forecast to pull: enough to plan tonight and draw tomorrow.
FORECAST_HOURS = 24

# How long a sensor may be out of reach before its last reading is given up
# for a hand-entered one. A single missed reading shouldn't look like the
# house changing temperature.
KEEP_LAST_READING = timedelta(hours=1)

_AUTO: Any = object()


class SetupRequired(RuntimeError):
    """The install has no location yet — setup hasn't been finished."""


@dataclass(frozen=True)
class Problem:
    """Something that degraded this snapshot without stopping it."""

    source: str   # "weather" | "location" | "air_quality" | "indoor" | "config" | "storage"
    message: str


@dataclass(frozen=True)
class IndoorReading:
    """An indoor temperature, where it came from, and when it was true."""

    temperature_f: float
    source: str                 # The source's class name, or "fallback".
    measured_at: str | None     # ISO 8601.
    problem: str | None = None


@dataclass(frozen=True)
class Snapshot:
    """One consistent look at the house: inputs, and the decision they give.

    `indoor_f` is the reading itself. `decision_indoor_f` is the number the
    decision was made with: the same, unless the reading was typed in a
    while ago (see `IndoorEstimate`).
    """

    now: datetime
    timezone: str | None
    indoor_f: float
    indoor_source: str
    indoor_updated_at: str | None
    forecast: list[HourlyForecast]
    aqi: AqiReading | None
    decision: Decision
    window_state: WindowState
    decision_indoor_f: float
    indoor_estimate: IndoorEstimate | None
    target_f: float
    problems: list[Problem] = field(default_factory=list)


def window_state_from(state: dict[str, Any], cfg: AppConfig) -> WindowState:
    """Rebuild the engine's `WindowState` from state.json."""
    last_action = state.get("last_action")
    if last_action not in ("open", "close"):
        last_action = None
    open_windows = state.get("open_windows")
    if open_windows is None:
        # State written before per-window tracking: "open" meant all of them.
        open_windows = [w.id for w in cfg.windows] if last_action == "open" else []
    return WindowState(
        last_action=last_action,
        last_action_at=_parse_dt(state.get("last_action_time")),
        open_windows=tuple(open_windows),
        away_since=_parse_dt(state.get("away_since")),
        opens_at=_parse_dt(state.get("opens_at")),
        last_close_cause=state.get("last_close_cause"),
        last_close_at=_parse_dt(state.get("last_close_time")),
    )


def window_state_into(state: dict[str, Any], ws: WindowState) -> None:
    """Write a `WindowState` into the state dict."""
    state["last_action"] = ws.last_action
    state["last_action_time"] = ws.last_action_at.isoformat() if ws.last_action_at else None
    state["open_windows"] = list(ws.open_windows)
    state["away_since"] = ws.away_since.isoformat() if ws.away_since else None
    state["opens_at"] = ws.opens_at.isoformat() if ws.opens_at else None
    state["last_close_cause"] = ws.last_close_cause
    state["last_close_time"] = ws.last_close_at.isoformat() if ws.last_close_at else None


def indoor_estimate_from(state: dict[str, Any]) -> IndoorEstimate | None:
    """The saved indoor estimate, or None if there isn't a usable one."""
    saved = state.get("indoor_estimate")
    if not isinstance(saved, dict):
        return None
    at = _parse_dt(saved.get("time"))
    try:
        temperature_f, typed_f = float(saved["temperature_f"]), float(saved["typed_f"])
    except (KeyError, TypeError, ValueError):
        return None
    return IndoorEstimate(temperature_f, at, typed_f, saved.get("typed_time")) if at else None


def indoor_estimate_into(state: dict[str, Any], estimate: IndoorEstimate) -> None:
    state["indoor_estimate"] = {
        "temperature_f": round(estimate.temperature_f, 3),
        "time": estimate.at.isoformat(),
        "typed_f": estimate.typed_f,
        "typed_time": estimate.typed_at,
    }


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


class Runtime:
    """Live access to one install: its config, its state, and its providers.

    Providers are built lazily and rebuilt when the config they depend on
    changes (a new address, the gust warning switched on, a different AQI
    source), so a long-running process follows edits without a restart.
    Pass `provider` / `aqi_provider` to pin fakes in tests.
    """

    def __init__(
        self,
        store: ConfigStore | AppConfig,
        state_path: Path,
        *,
        provider: WeatherProvider | None = None,
        aqi_provider: AqiProvider | None = _AUTO,
        clock: Callable[[], datetime] | None = None,
        geocoder: Callable[[str], GeocodeResult] = geocode,
    ) -> None:
        self.store = store if isinstance(store, ConfigStore) else ConfigStore(store)
        self.state_path = Path(state_path)
        self._fixed_provider = provider
        self._fixed_aqi = aqi_provider
        self._clock = clock
        self._geocode = geocoder
        self._weather: WeatherProvider | None = None
        self._weather_key: tuple[Any, ...] | None = None
        self._nws: NWSProvider | None = None
        self._aqi: AqiProvider | None = None
        self._aqi_key: tuple[Any, ...] | None = None
        self._aqi_cache: dict[str, Any] = {}
        self._last_indoor: tuple[IndoorTempConfig, datetime, IndoorReading] | None = None
        self._unsaved: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._unsaved_lock = threading.RLock()
        self._save_problem: str | None = None

    # ---- config + state ------------------------------------------------

    @property
    def cfg(self) -> AppConfig:
        return self.store.get()

    def state(self) -> dict[str, Any]:
        """state.json, plus whatever couldn't be written to it yet."""
        state = read_state(self.state_path)
        with self._unsaved_lock:
            for change in self._unsaved.values():
                change(state)
        return state

    def _save(self, what: str, change: Callable[[dict[str, Any]], None]) -> None:
        """Make a change to state.json.

        On a full disk, or an SD card that has gone read-only, the change is
        kept in memory instead and tried again at every poll. Forgetting it
        would mean sending the same message every 15 minutes.
        """
        with self._unsaved_lock:
            self._unsaved[what] = change
        self.save_unsaved()

    def save_unsaved(self) -> None:
        """Try again to write what couldn't be written before."""
        with self._unsaved_lock:
            if not self._unsaved:
                return

            def apply(state: dict[str, Any]) -> None:
                for change in self._unsaved.values():
                    change(state)

            try:
                update_state(self.state_path, apply)
            except OSError as e:
                if self._save_problem is None:
                    logger.error("Could not write %s: %s", self.state_path, e)
                self._save_problem = (
                    f"BreezeBot can't write to {self.state_path.parent}: {e.strerror or e}. "
                    "It keeps going, but a restart will lose track of what you were last told."
                )
                return
            self._unsaved.clear()
            if self._save_problem is not None:
                logger.info("%s can be written again", self.state_path)
                self._save_problem = None

    def for_log(self, message: str) -> str:
        """`message` without the street address, which error texts quote."""
        address = self.cfg.location.address if self.cfg.location else None
        return message.replace(address, "(your address)") if address else message

    @property
    def is_set_up(self) -> bool:
        return self.cfg.location is not None

    @property
    def data_log_path(self) -> Path:
        """Where the SQLite log lives; relative paths sit next to the state file."""
        path = Path(self.cfg.web.data_log_path)
        return path if path.is_absolute() else self.state_path.parent / path

    # ---- location + time ------------------------------------------------

    def coordinates(self) -> tuple[float, float]:
        """(lat, lon) of the house, geocoding the address on first use.

        Raises SetupRequired with no location, GeocodeError if the address
        can't be resolved.
        """
        loc = self.cfg.location
        if loc is None:
            raise SetupRequired("No location is set yet. Finish setup in the app.")
        if loc.latitude is not None and loc.longitude is not None:
            return loc.latitude, loc.longitude
        cache = self.state().get("location_cache") or {}
        if cache.get("address") == loc.address and "latitude" in cache:
            return float(cache["latitude"]), float(cache["longitude"])
        result = self._geocode(loc.address or "")

        def remember(state: dict[str, Any]) -> None:
            state["location_cache"] = {
                "address": loc.address,
                "latitude": result.latitude,
                "longitude": result.longitude,
                "matched_address": result.matched_address,
            }

        self._save("location_cache", remember)
        return result.latitude, result.longitude

    def _point_key(self) -> str | None:
        try:
            lat, lon = self.coordinates()
        except (SetupRequired, GeocodeError):
            return None
        return f"{lat:.4f},{lon:.4f}"

    def timezone_name(self) -> str | None:
        """The house's IANA time zone: from config, else from the weather
        service for these coordinates (remembered in state), else None."""
        loc = self.cfg.location
        if loc is not None and loc.timezone:
            return loc.timezone
        key = self._point_key()
        if key is None:
            return None
        cache = self.state().get("nws_cache") or {}
        if cache.get("point") == key and (cache.get("metadata") or {}).get("timezone"):
            return cache["metadata"]["timezone"]
        try:
            name = self.weather().timezone()
        except (WeatherError, GeocodeError, SetupRequired) as e:
            logger.warning("Could not look up the time zone: %s", self.for_log(str(e)))
            return None
        self._remember_nws_metadata()
        return name

    def tzinfo(self) -> tzinfo:
        """The zone to keep time in; falls back to this machine's own."""
        name = self.timezone_name()
        if name:
            try:
                return ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                logger.warning("Unknown time zone %r; using the system zone", name)
        local = datetime.now().astimezone().tzinfo
        assert local is not None
        return local

    def now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now(self.tzinfo())

    # ---- providers -------------------------------------------------------

    def weather(self) -> WeatherProvider:
        if self._fixed_provider is not None:
            return self._fixed_provider
        lat, lon = self.coordinates()
        gusts = self.cfg.warnings.warn_on_gusts
        key = (round(lat, 4), round(lon, 4), gusts)
        if self._weather is None or self._weather_key != key:
            cache = self.state().get("nws_cache") or {}
            metadata = cache.get("metadata") if cache.get("point") == f"{lat:.4f},{lon:.4f}" else None
            self._nws = NWSProvider(lat, lon, include_gusts=gusts, metadata=metadata)
            self._weather = CachedWeatherProvider(self._nws)
            self._weather_key = key
        return self._weather

    def _remember_nws_metadata(self) -> None:
        """Keep the resolved NWS gridpoint so later runs skip that lookup."""
        if self._nws is None or self._nws.metadata is None:
            return
        point = f"{self._nws.latitude:.4f},{self._nws.longitude:.4f}"
        metadata = self._nws.metadata

        def remember(state: dict[str, Any]) -> None:
            state["nws_cache"] = {"point": point, "metadata": metadata}

        cached = self.state().get("nws_cache") or {}
        if cached.get("point") != point or cached.get("metadata") != metadata:
            self._save("nws_cache", remember)

    def aqi_provider(self) -> AqiProvider | None:
        if self._fixed_aqi is not _AUTO:
            return self._fixed_aqi
        gating = self.cfg.gating
        key = (gating.max_aqi is None, gating.aqi_provider,
               gating.airnow_api_key, gating.purpleair_api_key)
        if self._aqi_key != key:
            if not self._aqi_cache:
                saved = self.state().get("aqi_cache")
                if isinstance(saved, dict):
                    self._aqi_cache.update(
                        (place, entry) for place, entry in saved.items()
                        if isinstance(entry, dict) and isinstance(entry.get("fetched_at"), int | float)
                    )
            self._aqi = make_aqi_provider(gating, store=self._aqi_cache)
            self._aqi_key = key
        return self._aqi

    def _remember_aqi(self) -> None:
        """Keep the latest reading for the next run. `nightcool poll-once`
        under cron starts from nothing each time, and would otherwise ask the
        air-quality service twice as often as it needs to."""
        if not self._aqi_cache:
            return
        place, entry = max(self._aqi_cache.items(), key=lambda item: item[1]["fetched_at"])
        latest = {place: dict(entry)}

        def remember(state: dict[str, Any]) -> None:
            state["aqi_cache"] = latest

        if self.state().get("aqi_cache") != latest:
            self._save("aqi_cache", remember)

    def notifier(self) -> Notifier:
        """The configured notification channel(s), wired to this state file."""
        path = self.state_path

        def prune(endpoint: str) -> None:
            update_state(path, lambda st: remove_subscription(st, endpoint))

        return make_notifier(
            self.cfg.notifications,
            state_path=path,
            subscription_loader=lambda: list_subscriptions(read_state(path)),
            prune_subscription=prune,
            strict=False,
        )

    # ---- readings ----------------------------------------------------------

    def indoor(self, state: dict[str, Any] | None = None) -> IndoorReading:
        """The indoor temperature from the configured source.

        If that can't be read: its last reading if that was just now, else
        the last temperature entered by hand, else the default.
        """
        state = self.state() if state is None else state
        cfg = self.cfg.indoor_temp
        typed_f = get_indoor_temp_or_none(state)
        typed_at = state.get("indoor_temp_time")
        if cfg.source == IndoorSourceKind.MANUAL:
            value = cfg.manual_default_f if typed_f is None else typed_f
            return IndoorReading(value, "ManualSource", typed_at)

        now = self._clock() if self._clock is not None else datetime.now(timezone.utc)
        try:
            source = make_source(cfg, lambda: typed_f)
            value = source.current_temperature()
        except (SourceUnavailable, ValueError) as e:    # ValueError: a setting is missing.
            trouble = f"Could not read the indoor temperature: {e}."
            if self._last_indoor is not None:
                used_cfg, at, last = self._last_indoor
                if used_cfg == cfg and now - at < KEEP_LAST_READING:
                    return replace(
                        last, problem=f"{trouble} Using the last reading, {last.temperature_f:.1f}°F."
                    )
            if typed_f is not None:
                return IndoorReading(
                    typed_f, "fallback", typed_at,
                    f"{trouble} Using the last temperature entered by hand, {typed_f:.1f}°F.",
                )
            return IndoorReading(
                cfg.manual_default_f, "fallback", None,
                f"{trouble} Using the default, {cfg.manual_default_f:.1f}°F.",
            )
        reading = IndoorReading(
            value,
            type(source).__name__,
            source.measured_at.isoformat() if source.measured_at else None,
            source.concern,
        )
        self._last_indoor = (cfg, now, reading)
        return reading

    def forecast(
        self, hours: int = FORECAST_HOURS
    ) -> tuple[list[HourlyForecast], AqiReading | None, list[Problem]]:
        """The hourly forecast with air quality stamped on, plus anything
        that went wrong getting it. Weather failing is not an exception
        here: the caller gets an empty forecast and a Problem."""
        problems: list[Problem] = []
        try:
            weather = self.weather()
            hourly = weather.hourly_forecast(hours=hours)
        except GeocodeError as e:
            return [], None, [Problem("location", str(e))]
        except WeatherError as e:
            return [], None, [Problem("weather", str(e))]
        if isinstance(weather, CachedWeatherProvider) and weather.stale_reason:
            problems.append(Problem("weather", weather.stale_reason))
        self._remember_nws_metadata()

        reading: AqiReading | None = None
        provider = self.aqi_provider()
        if provider is not None:
            try:
                lat, lon = self.coordinates()
                reading = provider.current(lat, lon)
            except (AqiUnavailable, GeocodeError) as e:
                # Unknown air quality passes the gate (see HourlyForecast).
                problems.append(Problem("air_quality", str(e)))
            self._remember_aqi()
        # The engine writes clock times into its messages straight from these
        # timestamps, so put them on the house's clock whatever the provider sent.
        tz = self.tzinfo()
        hourly = [
            replace(h, timestamp=h.timestamp.astimezone(tz)) if h.timestamp.tzinfo else h
            for h in hourly
        ]
        return apply_aqi(hourly, reading), reading, problems

    def window_state(self, state: dict[str, Any] | None = None) -> WindowState:
        return window_state_from(self.state() if state is None else state, self.cfg)

    def save_window_state(self, ws: WindowState) -> None:
        self._save("window_state", lambda st: window_state_into(st, ws))

    def save_indoor_estimate(self, estimate: IndoorEstimate) -> None:
        self._save("indoor_estimate", lambda st: indoor_estimate_into(st, estimate))

    # ---- the whole picture -------------------------------------------------

    def snapshot(self, *, hours: int = FORECAST_HOURS) -> Snapshot:
        """Gather every input and run the engine once.

        Raises SetupRequired if there's no location yet. Weather or air
        quality being unreachable does not raise — see `Snapshot.problems`.
        """
        cfg = self.cfg
        if cfg.location is None:
            raise SetupRequired("No location is set yet. Finish setup in the app.")
        problems: list[Problem] = []
        if self.store.last_error:
            problems.append(Problem("config", self.store.last_error))
        state = self.state()
        indoor = self.indoor(state)
        indoor_f = indoor.temperature_f
        if indoor.problem:
            problems.append(Problem("indoor", indoor.problem))
        forecast, reading, forecast_problems = self.forecast(hours)
        problems.extend(forecast_problems)
        now = self.now()
        window_state = self.window_state(state)
        estimate: IndoorEstimate | None = None
        decision_indoor_f, is_estimate = indoor_f, False
        if cfg.indoor_temp.source == "manual":
            # Nobody types a new reading every 15 minutes, so work out where
            # the house has got to since the last one.
            estimate = track_indoor(
                indoor_estimate_from(state), indoor_f, state.get("indoor_temp_time"),
                window_state, now, forecast[0].temperature_f if forecast else None,
            )
            decision_indoor_f, is_estimate = indoor_to_use(estimate)
        decision = decide(
            now,
            cfg.schedule,
            decision_indoor_f,
            forecast,
            cfg.gating,
            windows=cfg.windows,
            prefs=cfg.prefs,
            comfort_floor=cfg.comfort_floor,
            warnings=cfg.warnings,
            open_windows=windows_open_now(window_state, now),
            closed_for=recent_close_cause(window_state, now),
            indoor_is_estimate=is_estimate,
        )
        if self._save_problem is not None:
            problems.append(Problem("storage", self._save_problem))
        return Snapshot(
            now=now,
            timezone=self.timezone_name(),
            indoor_f=indoor_f,
            indoor_source=indoor.source,
            indoor_updated_at=indoor.measured_at,
            forecast=forecast,
            aqi=reading,
            decision=decision,
            window_state=window_state,
            decision_indoor_f=decision_indoor_f,
            indoor_estimate=estimate,
            target_f=target_for(now, cfg.schedule),
            problems=problems,
        )
