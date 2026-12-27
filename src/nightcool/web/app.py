"""FastAPI app: the self-hosted BreezeBot backend.

It serves the web app and implements the same REST contract as the hosted
backend in `workers/` (see docs/API.md), so one frontend runs against
either:

  GET  /api/session                who am I, and has setup been done
  GET  /api/status                 current decision + everything behind it
  GET  /api/preferences            the editable settings document
  PUT  /api/preferences            partial update of that document
  GET  /api/presets                comfort presets
  GET  /api/history?days=30        decision history
  POST /api/location/lookup        address -> coordinates (nothing saved)
  POST /api/indoor-temp            set the manual indoor temperature
  GET  /api/push/public-key        VAPID key for the browser's subscribe step
  POST /api/push/subscribe         register a browser push subscription
  POST /api/push/unsubscribe       remove one
  POST /api/notifications/test     send a test notification
  GET  /api/savings                thermal model + savings estimate
  POST /api/quit                   stop the desktop app (refused elsewhere)

The endpoints the first version of the app used (/api/state, /api/forecast,
/api/schedule, /api/geocode, /api/vapid-public, /api/subscribe,
/api/unsubscribe) are still here for old installs and scripts.

There are no accounts: whoever can reach the port can use the app. It
binds to loopback unless `web.host` says otherwise. `guard.py` keeps other
websites from using it through the visitor's browser.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from .. import __version__, history
from ..config import (
    WEEKDAY_KEYS,
    AppConfig,
    ComfortFloor,
    ConfigFileError,
    ConfigStore,
    DailySchedule,
    DaySchedule,
    EmailConfig,
    GatingConfig,
    Location,
    NotificationConfig,
    Prefs,
    WarningPrefs,
    WebPushConfig,
    Window,
    describe_validation_error,
)
from ..engine import (
    Decision,
    HourlyForecast,
    format_notification,
    project_timeline,
    recent_close_cause,
    windows_open_now,
)
from ..notifiers import generate_vapid_keys, make_notifier, send_to_each
from ..presets import PRESETS, apply_preset, matching_preset
from ..providers.aqi import AqiProvider, aqi_category
from ..providers.geocode import GeocodeError, geocode as do_geocode
from ..providers.weather import NWSProvider, WeatherError, WeatherProvider
from ..runtime import _AUTO, Runtime, SetupRequired, Snapshot
from ..state import (
    add_subscription,
    list_subscriptions,
    remove_subscription,
    set_indoor_temp,
    update_state,
)
from ..thermal import Observation, connect, estimate_savings, fit_model, load_observations
from .guard import Guard


logger = logging.getLogger("nightcool.web")
STATIC_DIR = Path(__file__).parent / "static"

# What ntfy accepts as a topic. A name with a space in it can't be subscribed to.
NTFY_TOPIC_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Hours of AC runtime one night of open windows is assumed to replace.
AC_HOURS_AVOIDED_PER_NIGHT = 6.0


class IndoorTempIn(BaseModel):
    temperature_f: float = Field(..., gt=-50, lt=150)


class GeocodeIn(BaseModel):
    address: str = Field(..., min_length=3)


class DayIn(BaseModel):
    target_f: float | None = Field(default=None, gt=40, lt=100)
    leave_at: str | None = None  # "HH:MM" or null
    home_all_day: bool | None = None


class SubscriptionIn(BaseModel):
    endpoint: str
    keys: dict[str, str]
    expirationTime: int | None = None


class UnsubscribeIn(BaseModel):
    endpoint: str


class PreferencesIn(BaseModel):
    """A partial settings document: only the sections present are changed,
    and within a section only the keys present."""

    location: dict[str, Any] | None = None
    preset: str | None = None
    schedule: dict[str, dict[str, Any]] | None = None
    comfort_floor: dict[str, Any] | None = None
    prefs: dict[str, Any] | None = None
    warnings: dict[str, Any] | None = None
    gating: dict[str, Any] | None = None
    windows: list[dict[str, Any]] | None = None
    notifications: dict[str, Any] | None = None
    onboarded: bool | None = None


# ---- serialization helpers ---------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _hhmm(value: time | None) -> str | None:
    return value.strftime("%H:%M") if value else None


def _hour_json(h: HourlyForecast) -> dict[str, Any]:
    return {
        "ts": h.timestamp.isoformat(),
        "temp_f": h.temperature_f,
        "dew_point_f": h.dew_point_f,
        "wind_mph": h.wind_speed_mph,
        "gust_mph": h.wind_gust_mph,
        "wind_dir_deg": h.wind_direction_deg,
        "rain_pct": h.rain_chance_pct,
        "aqi": h.aqi,
    }


def _decision_json(decision: Decision, cfg: AppConfig) -> dict[str, Any]:
    title, body = format_notification(decision, cfg.windows)
    names = {w.id: w.name for w in cfg.windows}
    return {
        "action": decision.action,
        "cause": decision.cause,
        "title": title,
        "reason": decision.reason,
        "body": body,
        "windows": [{"id": w, "name": names.get(w, w)} for w in decision.eligible_windows],
        "open_at": _iso(decision.open_at),
        "close_at": _iso(decision.close_at),
        "warnings": list(decision.warnings),
        "expected_indoor_f": decision.expected_indoor_f,
    }


def _schedule_json(schedule: DailySchedule) -> dict[str, Any]:
    return {
        key: {
            "target_f": getattr(schedule, key).target_f,
            "leave_at": _hhmm(getattr(schedule, key).leave_at),
            "home_all_day": getattr(schedule, key).home_all_day,
        }
        for key in WEEKDAY_KEYS
    }


def _notifications_json(cfg: AppConfig, state: dict[str, Any]) -> dict[str, Any]:
    n = cfg.notifications
    return {
        "services": list(n.services),
        "available": ["web_push", "ntfy", "pushover", "email", "console"],
        "ntfy_topic": n.ntfy_topic,
        "ntfy_server": n.ntfy_server,
        # Secrets are write-only: say whether they're set, never what they are.
        "pushover_configured": bool(n.pushover_user_key and n.pushover_app_token),
        "email": {
            "to_addr": n.email.to_addr if n.email else None,
            "from_addr": n.email.from_addr if n.email else None,
            "smtp_host": n.email.smtp_host if n.email else None,
            "smtp_port": n.email.smtp_port if n.email else 587,
            "username": n.email.username if n.email else None,
            "starttls": n.email.starttls if n.email else True,
            "password_set": bool(n.email and n.email.password),
        },
        "web_push": {
            "public_key": n.web_push.vapid_public_key if n.web_push else None,
            "subscriptions": len(list_subscriptions(state)),
        },
    }


def preferences_json(rt: Runtime) -> dict[str, Any]:
    """The settings document, as the app sees it."""
    cfg = rt.cfg
    state = rt.state()
    loc = cfg.location
    cached_tz = ((state.get("nws_cache") or {}).get("metadata") or {}).get("timezone")
    return {
        "location": None if loc is None else {
            "address": loc.address,
            "latitude": loc.latitude,
            "longitude": loc.longitude,
            "timezone": loc.timezone or cached_tz,
        },
        "preset": cfg.preset or matching_preset(cfg.schedule, cfg.comfort_floor, cfg.prefs),
        "schedule": _schedule_json(cfg.schedule),
        "comfort_floor": {"min_indoor_f": cfg.comfort_floor.min_indoor_f},
        "prefs": {
            "hysteresis_f": cfg.prefs.hysteresis_f,
            "min_tolerable_outdoor_f": cfg.prefs.min_tolerable_outdoor_f,
            "quiet_hours_start": _hhmm(cfg.prefs.quiet_hours_start),
            "quiet_hours_end": _hhmm(cfg.prefs.quiet_hours_end),
        },
        "warnings": {
            "warn_on_rain": cfg.warnings.warn_on_rain,
            "max_rain_chance_pct": cfg.warnings.max_rain_chance_pct,
            "warn_on_gusts": cfg.warnings.warn_on_gusts,
            "max_gust_mph": cfg.warnings.max_gust_mph,
            "bad_wind_sector_deg": (
                list(cfg.warnings.bad_wind_sector_deg)
                if cfg.warnings.bad_wind_sector_deg is not None else None
            ),
        },
        "gating": {
            "max_dew_point_f": cfg.gating.max_dew_point_f,
            "max_aqi": cfg.gating.max_aqi,
            "aqi_provider": cfg.gating.aqi_provider,
            "airnow_key_set": bool(cfg.gating.airnow_api_key),
            "purpleair_key_set": bool(cfg.gating.purpleair_api_key),
        },
        "windows": [w.model_dump(mode="json") for w in cfg.windows],
        "indoor": {
            "source": cfg.indoor_temp.source.value,
            "temperature_f": state.get("indoor_temp_f"),
            "updated_at": state.get("indoor_temp_time"),
            "default_f": cfg.indoor_temp.manual_default_f,
        },
        "notifications": _notifications_json(cfg, state),
        "onboarded": bool(state.get("onboarded")) or loc is not None,
        "can_save": rt.store.can_persist,
    }


def _merged(model: BaseModel, patch: dict[str, Any], cls: type[BaseModel]) -> Any:
    """`model` with `patch` laid over it, re-validated."""
    return cls.model_validate({**model.model_dump(), **patch})


def apply_preferences(cfg: AppConfig, body: PreferencesIn) -> None:
    """Apply a partial settings document to `cfg` in place.

    Raises ValueError / ValidationError on anything that doesn't validate.
    """
    if body.location is not None:
        patch = body.location
        moved = any(k in patch for k in ("address", "latitude", "longitude"))
        # A new place replaces the old one outright, so stale coordinates or
        # a stale time zone can't outlive the address they belonged to.
        base = {} if moved or cfg.location is None else cfg.location.model_dump()
        cfg.location = Location.model_validate({**base, **patch})
    if body.preset is not None:
        if body.preset not in PRESETS:
            raise ValueError(f"unknown preset {body.preset!r}")
        cfg.schedule, cfg.comfort_floor, cfg.prefs = apply_preset(
            body.preset, cfg.schedule, cfg.comfort_floor, cfg.prefs
        )
        cfg.preset = body.preset
    if body.schedule is not None:
        for day, patch in body.schedule.items():
            if day not in WEEKDAY_KEYS:
                raise ValueError(f"unknown day {day!r}")
            new_day = _merged(getattr(cfg.schedule, day), patch, DaySchedule)
            if new_day.home_all_day:
                new_day = new_day.model_copy(update={"leave_at": None})
            setattr(cfg.schedule, day, new_day)
    if body.comfort_floor is not None:
        cfg.comfort_floor = _merged(cfg.comfort_floor, body.comfort_floor, ComfortFloor)
    if body.prefs is not None:
        cfg.prefs = _merged(cfg.prefs, body.prefs, Prefs)
    if body.warnings is not None:
        cfg.warnings = _merged(cfg.warnings, body.warnings, WarningPrefs)
    if body.gating is not None:
        patch = {k: v for k, v in body.gating.items() if not k.endswith("_key_set")}
        cfg.gating = _merged(cfg.gating, patch, GatingConfig)
    if body.windows is not None:
        cfg.windows = [Window.model_validate(w) for w in body.windows]
    if body.notifications is not None:
        _apply_notifications(cfg, body.notifications)
    # Hand-tuned numbers no longer match the preset they started from.
    if body.preset is None and any(
        section is not None for section in (body.schedule, body.comfort_floor, body.prefs)
    ):
        cfg.preset = matching_preset(cfg.schedule, cfg.comfort_floor, cfg.prefs)


def _apply_notifications(cfg: AppConfig, patch: dict[str, Any]) -> None:
    current = cfg.notifications.model_dump()
    simple = {
        k: patch[k]
        for k in ("services", "ntfy_topic", "ntfy_server", "pushover_user_key", "pushover_app_token")
        if k in patch
    }
    topic = simple.get("ntfy_topic")
    if topic and not (isinstance(topic, str) and NTFY_TOPIC_RE.fullmatch(topic)):
        raise ValueError(
            "notifications.ntfy_topic: use up to 64 letters, digits, hyphens or underscores"
        )
    merged = {**current, **simple}
    if isinstance(patch.get("email"), dict):
        email_patch = {
            k: v for k, v in patch["email"].items()
            if k in EmailConfig.model_fields and not (k == "password" and v in (None, ""))
        }
        merged["email"] = {**(current.get("email") or {}), **email_patch}
    notifications = NotificationConfig.model_validate(merged)
    if "web_push" in notifications.services:
        wp = notifications.web_push or WebPushConfig()
        if not (wp.vapid_public_key and wp.vapid_private_key):
            public, private = generate_vapid_keys()
            wp = wp.model_copy(update={"vapid_public_key": public, "vapid_private_key": private})
        notifications = notifications.model_copy(update={"web_push": wp})
    # Building the notifier checks each chosen channel has what it needs.
    make_notifier(notifications, state_path=Path("unused"))
    cfg.notifications = notifications


def count_open_events(observations: list[Observation]) -> int:
    """How many separate times the recommendation turned to OPEN.

    The log has a row per poll, so a night of open windows is dozens of
    "open" rows; counting rows would overstate the savings by that factor.
    """
    events = 0
    previous: str | None = None
    for obs in observations:
        if obs.action == "open" and previous != "open":
            events += 1
        previous = obs.action
    return events


# ---- the app -------------------------------------------------------------------


class _AppFiles(StaticFiles):
    """The web app's files, which the browser must check for a newer version
    of. Left to itself it keeps running last month's app after an upgrade."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(
    cfg: AppConfig | ConfigStore | Runtime,
    state_path: Path | None = None,
    *,
    config_path: Path | None = None,
    provider: WeatherProvider | None = None,
    aqi_provider: AqiProvider | None = _AUTO,
    on_quit: Callable[[], None] | None = None,
) -> FastAPI:
    """Build the app. `on_quit` stops the program; without it, `/api/quit` is refused."""
    if isinstance(cfg, Runtime):
        rt = cfg
    else:
        if state_path is None:
            raise ValueError("state_path is required")
        store = cfg if isinstance(cfg, ConfigStore) else ConfigStore(cfg, config_path)
        rt = Runtime(store, state_path, provider=provider, aqi_provider=aqi_provider)

    app = FastAPI(title="BreezeBot", version=__version__)
    app.state.runtime = rt

    origins = list(rt.cfg.web.cors_origins)
    if origins:
        # Only needed when the frontend is hosted somewhere other than here.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Content-Type"],
        )
    app.add_middleware(Guard, web=lambda: rt.cfg.web)

    @app.exception_handler(RequestValidationError)
    def bad_input(request: Request, e: RequestValidationError) -> JSONResponse:
        """One readable sentence, like every other error in docs/API.md."""
        found = [
            f"{'.'.join(str(part) for part in error['loc'][1:]) or 'body'}: {error['msg']}"
            for error in e.errors()
        ]
        return JSONResponse({"detail": "; ".join(found)}, 422)

    @app.exception_handler(OSError)
    def could_not_save(request: Request, e: OSError) -> JSONResponse:
        """A full disk, or files that belong to somebody else."""
        logger.error("%s %s failed: %s", request.method, request.url.path, e)
        return JSONResponse(
            {"detail": f"BreezeBot can't read or write its own files: {e.strerror or e}."}, 500
        )

    def save(mutate: Any) -> None:
        """Apply a config change and write it to config.yaml."""
        if not rt.store.can_persist:
            raise HTTPException(409, "Server started without a config path; cannot persist.")
        try:
            rt.store.update(mutate)
        except ValidationError as e:
            raise HTTPException(422, describe_validation_error(e))
        except ConfigFileError as e:
            raise HTTPException(409, str(e))
        except KeyError as e:
            raise HTTPException(422, str(e.args[0]) if e.args else "unknown key")
        except ValueError as e:
            raise HTTPException(422, str(e))

    def snapshot() -> Snapshot:
        try:
            return rt.snapshot()
        except SetupRequired as e:
            raise HTTPException(409, str(e))

    # ---- shared contract ----

    @app.get("/api/session")
    def get_session() -> dict[str, Any]:
        return {
            "mode": "self_hosted",
            "authenticated": True,
            "user": None,
            "needs_onboarding": not rt.is_set_up,
            "version": __version__,
            "auth": {"methods": []},
            "can_quit": on_quit is not None,
        }

    @app.get("/api/status")
    def get_status() -> dict[str, Any]:
        cfg = rt.cfg
        if cfg.location is None:
            return {"needs_onboarding": True, "version": __version__}
        snap = rt.snapshot()
        now = snap.now
        today = cfg.schedule.for_weekday(now.weekday())
        current = snap.forecast[0] if snap.forecast else None
        ws = snap.window_state
        timeline = project_timeline(
            cfg.schedule, snap.decision_indoor_f, snap.forecast, cfg.gating,
            windows=cfg.windows, prefs=cfg.prefs, comfort_floor=cfg.comfort_floor,
            warnings=cfg.warnings, windows_open_now=bool(windows_open_now(ws, now)),
            closed_for=recent_close_cause(ws, now),
        )
        outdoor = None
        if current is not None:
            outdoor = _hour_json(current)
            outdoor["aqi_source"] = snap.aqi.source if snap.aqi else None
            outdoor["aqi_category"] = aqi_category(current.aqi) if current.aqi is not None else None
        estimate = snap.indoor_estimate
        return {
            "needs_onboarding": False,
            "version": __version__,
            "now": now.isoformat(),
            "timezone": snap.timezone,
            "indoor": {
                "temperature_f": snap.indoor_f,
                "estimate_f": round(estimate.temperature_f, 1) if estimate else None,
                "source": snap.indoor_source,
                "updated_at": snap.indoor_updated_at,
            },
            "outdoor": outdoor,
            "today": {
                "weekday": WEEKDAY_KEYS[now.weekday()],
                "target_f": today.target_f,
                "leave_at": _hhmm(today.leave_at),
                "home_all_day": today.home_all_day,
            },
            "target_f": snap.target_f,
            "decision": _decision_json(snap.decision, cfg),
            "windows_state": {
                "last_action": ws.last_action,
                "since": _iso(ws.last_action_at),
                "opens_at": _iso(ws.opens_at),
                "open_windows": list(ws.open_windows),
            },
            "timeline": [
                {
                    "ts": p.timestamp.isoformat(),
                    "outdoor_f": p.outdoor_f,
                    "indoor_f": round(p.indoor_f, 1),
                    "windows_open": p.windows_open,
                }
                for p in timeline
            ],
            "forecast": [_hour_json(h) for h in snap.forecast],
            "problems": [{"source": p.source, "message": p.message} for p in snap.problems],
            "location": {
                "address": cfg.location.address,
                "latitude": cfg.location.latitude,
                "longitude": cfg.location.longitude,
            },
        }

    @app.get("/api/preferences")
    def get_preferences() -> dict[str, Any]:
        return preferences_json(rt)

    @app.put("/api/preferences")
    def put_preferences(body: PreferencesIn) -> dict[str, Any]:
        config_sections = body.model_dump(exclude={"onboarded"}, exclude_none=True)
        if config_sections:
            save(lambda cfg: apply_preferences(cfg, body))
        if body.location is not None:
            # A new place: forget what was cached for the old one — its
            # coordinates, and the gridpoint whose time zone is shown above.
            def forget(st: dict[str, Any]) -> None:
                st.pop("location_cache", None)
                st.pop("nws_cache", None)
                st.pop("aqi_cache", None)

            update_state(rt.state_path, forget)
        if body.onboarded is not None:
            update_state(rt.state_path, lambda st: st.__setitem__("onboarded", body.onboarded))
        return preferences_json(rt)

    @app.get("/api/presets")
    def get_presets() -> dict[str, Any]:
        return {
            "presets": [
                {
                    "key": p.key,
                    "name": p.name,
                    "tagline": p.tagline,
                    "description": p.description,
                    "target_f": p.target_f,
                    "min_indoor_f": p.min_indoor_f,
                    "min_tolerable_outdoor_f": p.min_tolerable_outdoor_f,
                    "band_f": list(p.band_f) if p.band_f else None,
                }
                for p in PRESETS.values()
            ]
        }

    @app.get("/api/history")
    def get_history(days: int = Query(default=30, ge=1, le=365)) -> dict[str, Any]:
        path = rt.data_log_path
        if not path.exists():
            return {"days": days, "events": [], "summary": history.summarize([], days=days)}
        now = rt.now()
        since = now - timedelta(days=days)
        conn = history.connect(path)
        try:
            events = history.load_events(conn, since=since)
            told = history.load_events(conn, since=since, limit=None, notified_only=True)
        finally:
            conn.close()
        return {
            "days": days,
            "events": [
                {
                    "ts": e.ts.isoformat(),
                    "action": e.action,
                    "cause": e.cause,
                    "title": e.title,
                    "reason": e.reason,
                    "windows": list(e.windows),
                    "indoor_f": e.indoor_f,
                    "outdoor_f": e.outdoor_f,
                    "notified": e.notified,
                }
                for e in events
            ],
            "summary": history.summarize(told, days=days, schedule=rt.cfg.schedule, now=now),
        }

    @app.post("/api/location/lookup")
    def post_location_lookup(payload: GeocodeIn) -> dict[str, Any]:
        """Resolve an address and check the forecast covers it. Saves nothing."""
        try:
            result = do_geocode(payload.address)
        except GeocodeError as e:
            raise HTTPException(422, str(e))
        timezone_name: str | None = None
        forecast_available = True
        detail: str | None = None
        if provider is None:
            try:
                timezone_name = NWSProvider(result.latitude, result.longitude).timezone()
            except WeatherError as e:
                forecast_available = False
                detail = str(e)
        return {
            "matched_address": result.matched_address,
            "latitude": result.latitude,
            "longitude": result.longitude,
            "timezone": timezone_name,
            "forecast_available": forecast_available,
            "detail": detail,
        }

    @app.post("/api/indoor-temp")
    def post_indoor_temp(payload: IndoorTempIn) -> dict[str, Any]:
        now = rt.now()
        update_state(rt.state_path, lambda st: set_indoor_temp(st, payload.temperature_f, now))
        return {"ok": True, "indoor_f": payload.temperature_f}

    @app.get("/api/push/public-key")
    @app.get("/api/vapid-public")
    def get_vapid_public() -> dict[str, Any]:
        wp = rt.cfg.notifications.web_push
        if not wp or not wp.vapid_public_key:
            raise HTTPException(status_code=404, detail="web push not configured")
        return {"public_key": wp.vapid_public_key}

    @app.post("/api/push/subscribe")
    @app.post("/api/subscribe")
    def post_subscribe(sub: SubscriptionIn) -> dict[str, Any]:
        def add(st: dict[str, Any]) -> tuple[bool, int]:
            added = add_subscription(st, sub.model_dump(exclude_none=True))
            return added, len(list_subscriptions(st))

        added, total = update_state(rt.state_path, add)
        return {"ok": True, "added": added, "total": total}

    @app.post("/api/push/unsubscribe")
    @app.post("/api/unsubscribe")
    def post_unsubscribe(payload: UnsubscribeIn) -> dict[str, Any]:
        removed = update_state(
            rt.state_path, lambda st: remove_subscription(st, payload.endpoint)
        )
        return {"ok": True, "removed": removed}

    @app.post("/api/notifications/test")
    def post_test_notification() -> dict[str, Any]:
        delivered, problems = send_to_each(
            rt.notifier(), "BreezeBot test", "If you can read this, notifications are working."
        )
        if not delivered:
            raise HTTPException(502, f"Could not send: {'; '.join(problems)}")
        return {"ok": True, "services": delivered, **({"problems": problems} if problems else {})}

    @app.post("/api/quit")
    def post_quit(request: Request) -> dict[str, Any]:
        # Any website can make a browser POST a form to this computer, but
        # not one with a JSON content type, so insist on that.
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise HTTPException(415, "Send this request as JSON.")
        if on_quit is None:
            raise HTTPException(
                409, "This copy of BreezeBot runs as a service. Stop it where it was started."
            )
        logger.info("Quit from the web app")
        on_quit()
        return {"ok": True}

    @app.get("/api/savings")
    def get_savings() -> dict[str, Any]:
        path = rt.data_log_path
        if not path.exists():
            return {"model": None, "reason": "no data yet"}
        conn = connect(path)
        try:
            obs = load_observations(conn)
        finally:
            conn.close()
        open_events = count_open_events(obs)
        model = fit_model(obs)
        if model is None:
            return {
                "model": None,
                "samples": len(obs),
                "open_events_counted": open_events,
                "reason": "insufficient data",
            }
        kwh, dollars = estimate_savings(
            model, hours_avoided=open_events * AC_HOURS_AVOIDED_PER_NIGHT
        )
        return {
            "model": {
                "alpha_ventilation": model.alpha_ventilation,
                "beta_solar": model.beta_solar,
                "gamma_hvac": model.gamma_hvac,
                "r_squared": model.r_squared,
                "sample_count": model.sample_count,
                "duration_hours": model.duration_hours,
            },
            "kwh_saved": kwh,
            "dollars_saved": dollars,
            "open_events_counted": open_events,
        }

    # ---- endpoints from the first version of the app ----

    @app.get("/api/state")
    def get_state() -> dict[str, Any]:
        snap = snapshot()
        cfg = rt.cfg
        now = snap.now
        decision = _decision_json(snap.decision, cfg)
        today = cfg.schedule.for_weekday(now.weekday())
        assert cfg.location is not None
        return {
            "now": now.isoformat(),
            "indoor_f": snap.indoor_f,
            "indoor_source": snap.indoor_source,
            "today": {
                "weekday": WEEKDAY_KEYS[now.weekday()],
                "target_f": today.target_f,
                "leave_at": today.leave_at.isoformat() if today.leave_at else None,
                "home_all_day": today.home_all_day,
            },
            "recommendation": {
                "action": decision["action"],
                "title": decision["title"],
                "body": decision["body"],
                "windows": list(snap.decision.eligible_windows),
                "open_at": decision["open_at"],
                "close_at": decision["close_at"],
                "warnings": decision["warnings"],
            },
            "forecast_head": [
                {
                    "ts": h.timestamp.isoformat(),
                    "temp_f": h.temperature_f,
                    "wind_mph": h.wind_speed_mph,
                    "rain_pct": h.rain_chance_pct,
                }
                for h in snap.forecast[:6]
            ],
            "problems": [{"source": p.source, "message": p.message} for p in snap.problems],
            "location": {
                "address": cfg.location.address,
                "latitude": cfg.location.latitude,
                "longitude": cfg.location.longitude,
            },
        }

    @app.get("/api/forecast")
    def get_forecast() -> dict[str, Any]:
        if not rt.is_set_up:
            raise HTTPException(409, "No location is set yet.")
        hours, _, problems = rt.forecast()
        if not hours and problems:
            raise HTTPException(503, problems[0].message)
        return {"hours": [_hour_json(h) for h in hours]}

    @app.get("/api/schedule")
    def get_schedule() -> dict[str, Any]:
        schedule = rt.cfg.schedule
        return {
            key: {
                "target_f": getattr(schedule, key).target_f,
                "leave_at": (
                    getattr(schedule, key).leave_at.isoformat()
                    if getattr(schedule, key).leave_at else None
                ),
                "home_all_day": getattr(schedule, key).home_all_day,
            }
            for key in WEEKDAY_KEYS
        }

    @app.post("/api/schedule/{day}")
    def post_schedule_day(day: str, payload: DayIn) -> dict[str, Any]:
        if day not in WEEKDAY_KEYS:
            raise HTTPException(400, f"unknown day {day!r}")
        current = getattr(rt.cfg.schedule, day)
        new_target = payload.target_f if payload.target_f is not None else current.target_f
        new_home = payload.home_all_day if payload.home_all_day is not None else current.home_all_day
        if payload.leave_at is None:
            new_leave = current.leave_at if payload.home_all_day is None else None
        elif payload.leave_at == "":
            new_leave = None
        else:
            try:
                new_leave = time.fromisoformat(payload.leave_at)
            except ValueError:
                raise HTTPException(400, f"invalid leave_at {payload.leave_at!r}; expected HH:MM")
        if new_home:
            new_leave = None
        new_day = DaySchedule(target_f=new_target, leave_at=new_leave, home_all_day=new_home)
        save(lambda cfg: setattr(cfg.schedule, day, new_day))
        return {"ok": True, "day": day}

    @app.post("/api/geocode")
    def post_geocode(payload: GeocodeIn) -> dict[str, Any]:
        try:
            result = do_geocode(payload.address)
        except GeocodeError as e:
            raise HTTPException(400, str(e))

        def relocate(cfg: AppConfig) -> None:
            cfg.location = Location(
                address=result.matched_address,
                latitude=result.latitude,
                longitude=result.longitude,
                timezone=cfg.location.timezone if cfg.location else None,
            )

        if rt.store.can_persist:
            save(relocate)
        else:
            rt.store.update(relocate, persist=False)
        # Clear the cache so the next poll re-resolves.
        update_state(rt.state_path, lambda st: st.pop("location_cache", None))
        return {
            "ok": True,
            "matched_address": result.matched_address,
            "latitude": result.latitude,
            "longitude": result.longitude,
        }

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        return JSONResponse({"ok": True, "version": __version__})

    # ---- the web app itself ----

    if STATIC_DIR.exists():

        @app.get("/config.js")
        def config_js() -> Response:
            # Served from here, the app's backend is this same origin.
            return Response(
                'window.BREEZEBOT_API_URL = "";\n',
                media_type="application/javascript",
                headers={"Cache-Control": "no-store"},
            )

        @app.get("/sw.js")
        def service_worker() -> FileResponse:
            return FileResponse(
                STATIC_DIR / "sw.js",
                media_type="application/javascript",
                headers={"Cache-Control": "no-cache"},
            )

        @app.get("/manifest.webmanifest")
        def manifest() -> FileResponse:
            return FileResponse(
                STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json"
            )

        # Old bookmarks and installed copies of the first app asked for /static/*.
        app.mount("/static", _AppFiles(directory=str(STATIC_DIR)), name="static")
        app.mount("/", _AppFiles(directory=str(STATIC_DIR), html=True), name="app")

    return app


def run_server(
    cfg: AppConfig | ConfigStore | Runtime,
    state_path: Path | None = None,
    config_path: Path | None = None,
    *,
    can_quit: bool = False,
) -> None:
    """Serve until stopped: by a signal or, with `can_quit`, from the web app."""
    import uvicorn

    if not can_quit:
        app = create_app(cfg, state_path, config_path=config_path)
        web = app.state.runtime.cfg.web
        uvicorn.run(app, host=web.host, port=web.port, log_level="info")
        return

    def quit_server() -> None:
        # The server notices on its next tick, after this request is answered.
        server.should_exit = True

    app = create_app(cfg, state_path, config_path=config_path, on_quit=quit_server)
    web = app.state.runtime.cfg.web
    # What uvicorn.run does, but keeping hold of the server so it can be stopped.
    server = uvicorn.Server(uvicorn.Config(app, host=web.host, port=web.port, log_level="info"))
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        raise SystemExit(3)  # The same code uvicorn.run gives when it can't start.
