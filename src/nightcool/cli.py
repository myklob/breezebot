"""Typer CLI: init, run, check, forecast, daemon, serve, set-indoor, …"""
from __future__ import annotations

import functools
import logging
from datetime import datetime, time
from pathlib import Path
from typing import Any, Callable, Optional

import typer
from pydantic import ValidationError

from . import __version__
from .config import (
    WEEKDAY_KEYS,
    AppConfig,
    ConfigStore,
    Location,
    describe_validation_error,
    load_config,
)
from .daemon import run_daemon, run_once, start_background_daemon
from .engine import format_notification
from .files import write_atomically
from .models import pad_hour
from .notifiers import generate_vapid_keys, send_to_each
from .paths import default_config_path, default_state_path
from .presets import DEFAULT_PRESET, PRESETS, apply_preset, get_preset
from .providers.geocode import GeocodeError, geocode as do_geocode
from .providers.weather import WeatherError
from .runtime import Runtime, SetupRequired
from .state import set_indoor_temp, update_state


app = typer.Typer(
    help="BreezeBot: tells you when to open the windows for free overnight cooling.",
    no_args_is_help=True,
)

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

ConfigOption = typer.Option(
    None, "--config", "-c", envvar="BREEZEBOT_CONFIG",
    help="Path to config.yaml (default: ./config.yaml, or $BREEZEBOT_HOME/config.yaml).",
)
StateOption = typer.Option(
    None, "--state", "-s", envvar="BREEZEBOT_STATE",
    help="Path to state.json (default: next to the config's default).",
)


def _fail(message: str) -> typer.Exit:
    typer.secho(f"Error: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code=1)


def friendly_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn the failures a user can cause or fix into one-line messages."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ValidationError as e:
            raise _fail(f"config: {describe_validation_error(e)}")
        except (WeatherError, GeocodeError, SetupRequired) as e:
            raise _fail(str(e))
        except KeyError as e:
            raise _fail(str(e.args[0]) if e.args else "unknown key")
        except (ValueError, OSError) as e:
            raise _fail(str(e))

    return wrapper


def _config_path(path: Optional[Path]) -> Path:
    return path if path is not None else default_config_path()


def _state_path(path: Optional[Path]) -> Path:
    return path if path is not None else default_state_path()


def _store(path: Optional[Path]) -> ConfigStore:
    resolved = _config_path(path)
    if not resolved.exists():
        raise _fail(
            f"Config file not found: {resolved}. Create one with `nightcool init`."
        )
    return ConfigStore.from_path(resolved)


def _runtime(config: Optional[Path], state: Optional[Path]) -> Runtime:
    return Runtime(_store(config), _state_path(state))


def _app_runtime(config: Optional[Path], state: Optional[Path]) -> Runtime:
    """The runtime for `run` and `serve`, which are how people start the app.

    There, a missing config is a first run rather than a mistake: write the
    starter file and let the browser ask for the address and the rest.
    """
    path = _config_path(config)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomically(path, render_starter_config(DEFAULT_PRESET))
        typer.echo(f"No config yet, so a starter one was written to {path}.")
        typer.echo("Finish setting up in the browser.")
    return _runtime(config, state)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"BreezeBot (nightcool) {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True,
        help="Show the version and exit.",
    ),
) -> None:
    """BreezeBot command line."""


STARTER_TEMPLATE = """\
# BreezeBot configuration. Nearly all of this can also be changed from the
# web app (`nightcool run`, then open http://127.0.0.1:8765). Only where the
# indoor temperature comes from and the `web` section are set just here.
{location_block}
# Comfort preset this file started from: {preset_key} ({preset_name}).
preset: {preset_key}

# Per-day target and routine. `leave_at` is when you usually head out;
# use `home_all_day: true` for days you don't.
schedule:
{schedule_block}

comfort_floor:
  min_indoor_f: {min_indoor_f}      # Close up before the house gets colder than this.

prefs:
  hysteresis_f: 2.5                 # Outdoor must be this much cooler than indoor.
  min_tolerable_outdoor_f: {min_outdoor_f}     # Never ask for air colder than this.
  quiet_hours_start: "22:30"        # No OPEN pings after this...
  quiet_hours_end: "06:00"          # ...until this. CLOSE pings always get through.

# Optional per-window warnings. All off by default.
warnings:
  warn_on_rain: false
  max_rain_chance_pct: 20
  warn_on_gusts: false
  max_gust_mph: 18
  # bad_wind_sector_deg: [225, 315]   # Skip wind from this arc (smoke, a highway...).

# Whole-house gates. Off until you set a number.
gating:
  # max_dew_point_f: 62      # Too muggy above this dew point.
  # max_aqi: 100             # Keep smoky air out above this US AQI.
  aqi_provider: auto         # auto | airnow | purpleair | open_meteo
  # airnow_api_key: ""       # Free: https://docs.airnowapi.org/
  # purpleair_api_key: ""    # https://develop.purpleair.com/

indoor_temp:
  source: manual             # manual | sensor_file | nest | ble
  manual_default_f: 72

# List your windows to get per-window advice (rain on the exposed ones,
# gusts on the ones that don't latch). One entry is fine to start.
windows:
  - {{ id: all, name: "All windows", exposure: exposed, security: secure }}

notifications:
  services: [console]        # any of: web_push, ntfy, pushover, email, console

web:
  host: "127.0.0.1"          # Use 0.0.0.0 to reach the app from your phone (trusted LAN only).
  port: 8765
"""


def render_starter_config(preset_key: str, address: str | None = None) -> str:
    """The commented starter config.yaml for `preset_key`."""
    preset = get_preset(preset_key)
    base = AppConfig()
    schedule, floor, prefs = apply_preset(preset_key, base.schedule, base.comfort_floor, base.prefs)
    lines = []
    for day in WEEKDAY_KEYS:
        d = getattr(schedule, day)
        routine = "home_all_day: true" if d.home_all_day else f'leave_at: "{d.leave_at:%H:%M}"'
        lines.append(f"  {day}: {{ target_f: {d.target_f:g}, {routine} }}")
    if address:
        location_block = (
            "\nlocation:\n"
            f"  address: {_yaml_string(address)}\n"
            "  # latitude/longitude and the time zone are looked up automatically.\n"
        )
    else:
        location_block = (
            "\n# No location yet: the web app asks for your address on first run.\n"
            "# location:\n"
            '#   address: "1234 Main St, Denver CO"\n'
        )
    return STARTER_TEMPLATE.format(
        location_block=location_block,
        preset_key=preset.key,
        preset_name=preset.name,
        schedule_block="\n".join(lines),
        min_indoor_f=f"{floor.min_indoor_f:g}",
        min_outdoor_f=f"{prefs.min_tolerable_outdoor_f:g}",
    )


def _yaml_string(text: str) -> str:
    import json

    return json.dumps(text, ensure_ascii=False)


@app.command()
@friendly_errors
def init(
    preset: str = typer.Option(
        DEFAULT_PRESET, "--preset", "-p",
        help=f"Comfort preset: {', '.join(PRESETS)}.",
    ),
    address: Optional[str] = typer.Option(
        None, "--address", "-a", help='Your street address, e.g. "1234 Main St, Denver CO".'
    ),
    config: Optional[Path] = ConfigOption,
    force: bool = typer.Option(False, "--force", help="Overwrite an existing config file."),
) -> None:
    """Write a starter config.yaml from a comfort preset."""
    path = _config_path(config)
    if preset not in PRESETS:
        raise _fail(f"unknown preset {preset!r}; choose one of {', '.join(PRESETS)}")
    if path.exists() and not force:
        raise _fail(f"{path} already exists. Use --force to overwrite it.")
    text = render_starter_config(preset, address)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomically(path, text)
    load_config(path)  # Fail loudly now if the template ever drifts.
    chosen = get_preset(preset)
    typer.echo(f"Wrote {path} using the {chosen.name!r} preset ({chosen.tagline}).")
    if address:
        typer.echo("Next: `nightcool check` to see tonight's plan, or `nightcool run` for the app.")
    else:
        typer.echo("Next: `nightcool run`, then finish setup in the browser.")


@app.command()
def presets() -> None:
    """List the comfort presets."""
    for preset in PRESETS.values():
        typer.echo(f"{preset.key:<14} {preset.name} — {preset.tagline}")
        typer.echo(f"{'':<14} {preset.description}")


@app.command()
@friendly_errors
def check(
    config: Optional[Path] = ConfigOption,
    state: Optional[Path] = StateOption,
) -> None:
    """Run one decision cycle without sending notifications and print the result."""
    rt = _runtime(config, state)
    snap = rt.snapshot()
    cfg = rt.cfg
    decision = snap.decision
    title, body = format_notification(decision, cfg.windows, snap.now)
    today = cfg.schedule.for_weekday(snap.now.weekday())
    typer.echo(f"Indoor: {snap.indoor_f:.1f}°F (source: {snap.indoor_source})")
    if snap.forecast:
        cur = snap.forecast[0]
        extras = []
        if cur.dew_point_f is not None:
            extras.append(f"dew point {cur.dew_point_f:.0f}°F")
        if cur.aqi is not None:
            extras.append(f"AQI {cur.aqi:.0f}")
        typer.echo(
            f"Outdoor: {cur.temperature_f:.1f}°F"
            + (f" ({', '.join(extras)})" if extras else "")
        )
    typer.echo(
        f"Today's target: {today.target_f:.0f}°F"
        f"{', home all day' if today.home_all_day else ''}"
        f"{f', leave at {today.leave_at:%H:%M}' if today.leave_at else ''}"
    )
    typer.echo(f"Action: {decision.action}")
    typer.echo(f"Title:  {title}")
    typer.echo(f"Reason: {body}")
    if decision.eligible_windows:
        typer.echo(f"Windows: {', '.join(decision.eligible_windows)}")
    if decision.open_at:
        typer.echo(f"Open at:  {decision.open_at}")
    if decision.close_at:
        typer.echo(f"Close at: {decision.close_at}")
    for problem in snap.problems:
        typer.secho(f"Problem ({problem.source}): {problem.message}", fg=typer.colors.YELLOW)
    if any(p.source in ("weather", "location") for p in snap.problems):
        raise typer.Exit(code=1)


@app.command()
@friendly_errors
def forecast(
    config: Optional[Path] = ConfigOption,
    state: Optional[Path] = StateOption,
    hours: int = typer.Option(12, "--hours", "-n", min=1, max=48),
) -> None:
    """Print the hourly forecast as a plain table."""
    rt = _runtime(config, state)
    if not rt.is_set_up:
        raise SetupRequired("No location is set yet. Add one with `nightcool geocode`.")
    rows, _, problems = rt.forecast(hours)
    if not rows and problems:
        raise _fail(problems[0].message)
    tz = rt.tzinfo()
    typer.echo(
        f"{'Time':<22} {'Temp°F':>7} {'Dew°F':>6} {'Wind':>6} {'Gust':>6} "
        f"{'Dir°':>5} {'Rain%':>6} {'AQI':>5}"
    )
    for h in rows:
        dew = f"{h.dew_point_f:.0f}" if h.dew_point_f is not None else "-"
        aqi = f"{h.aqi:.0f}" if h.aqi is not None else "-"
        wind_dir = f"{h.wind_direction_deg:.0f}" if h.wind_direction_deg is not None else "-"
        typer.echo(
            f"{h.timestamp.astimezone(tz).strftime('%Y-%m-%d %H:%M %Z'):<22} "
            f"{h.temperature_f:>7.1f} {dew:>6} "
            f"{h.wind_speed_mph:>6.1f} {h.wind_gust_mph:>6.1f} "
            f"{wind_dir:>5} {h.rain_chance_pct:>6.0f} {aqi:>5}"
        )
    for problem in problems:
        typer.secho(f"Problem ({problem.source}): {problem.message}", fg=typer.colors.YELLOW)


@app.command()
@friendly_errors
def daemon(
    config: Optional[Path] = ConfigOption,
    state: Optional[Path] = StateOption,
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run the polling loop until interrupted."""
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format=LOG_FORMAT)
    run_daemon(_runtime(config, state))


@app.command("poll-once")
@friendly_errors
def poll_once(
    config: Optional[Path] = ConfigOption,
    state: Optional[Path] = StateOption,
) -> None:
    """Run a single poll cycle (including notification) and exit. Useful for cron."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    decision = run_once(_runtime(config, state))
    typer.echo(f"Action: {decision.action}")


@app.command("set-indoor")
@friendly_errors
def set_indoor(
    temp: float = typer.Argument(..., help="Indoor temperature in °F"),
    state: Optional[Path] = StateOption,
) -> None:
    """Record the current indoor temperature."""
    if not -50 < temp < 150:
        raise _fail(f"{temp}°F is not a plausible indoor temperature")
    now = datetime.now().astimezone()
    update_state(_state_path(state), lambda st: set_indoor_temp(st, temp, now))
    typer.echo(f"Indoor temp set to {temp:.1f}°F")


@app.command("test-notify")
@friendly_errors
def test_notify(
    config: Optional[Path] = ConfigOption,
    state: Optional[Path] = StateOption,
) -> None:
    """Send a test notification through the configured channel(s)."""
    rt = _runtime(config, state)
    delivered, problems = send_to_each(
        rt.notifier(), "BreezeBot test", "If you can read this, notifications are working."
    )
    if delivered:
        typer.echo(f"Sent via {', '.join(delivered)}.")
    if problems:
        raise _fail(f"Could not send: {'; '.join(problems)}")


def _open_browser_later(url: str) -> None:
    import threading
    import time as _time
    import webbrowser

    def _later() -> None:
        _time.sleep(1.0)
        webbrowser.open(url)

    threading.Thread(target=_later, daemon=True).start()


def _browser_url(rt: Runtime) -> str:
    web = rt.cfg.web
    host = "127.0.0.1" if web.host in ("0.0.0.0", "::") else web.host
    return f"http://{host}:{web.port}"


@app.command()
@friendly_errors
def serve(
    config: Optional[Path] = ConfigOption,
    state: Optional[Path] = StateOption,
    open_browser: bool = typer.Option(
        False, "--open-browser", help="Open the app in the default browser after start."
    ),
) -> None:
    """Run only the web app + API. Pair with `daemon`, or use `run` for both."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    rt = _app_runtime(config, state)
    from .web import run_server

    if open_browser:
        _open_browser_later(_browser_url(rt))
    run_server(rt)


@app.command()
@friendly_errors
def run(
    config: Optional[Path] = ConfigOption,
    state: Optional[Path] = StateOption,
    open_browser: bool = typer.Option(
        False, "--open-browser", help="Open the app in the default browser after start."
    ),
) -> None:
    """Run everything in one process: the polling loop and the web app."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    rt = _app_runtime(config, state)
    from .web import run_server

    scheduler = start_background_daemon(rt)
    if open_browser:
        _open_browser_later(_browser_url(rt))
    try:
        run_server(rt)
    finally:
        scheduler.shutdown(wait=False)


@app.command()
@friendly_errors
def geocode(
    address: str = typer.Argument(..., help='Street address, e.g. "1234 Main St, Denver CO"'),
    config: Optional[Path] = typer.Option(
        None, "--config", "-c", help="If set, save the result as this config's location."
    ),
) -> None:
    """Resolve an address to latitude/longitude via the US Census Geocoder.

    With --config, updates that config's location section.
    """
    result = do_geocode(address)
    typer.echo(f"Matched: {result.matched_address}")
    typer.echo(f"Latitude:  {result.latitude}")
    typer.echo(f"Longitude: {result.longitude}")
    if config is not None:
        store = _store(config)

        def relocate(cfg: AppConfig) -> None:
            cfg.location = Location(
                address=result.matched_address,
                latitude=result.latitude,
                longitude=result.longitude,
            )

        store.update(relocate)
        typer.echo(f"Wrote the location into {config}.")


def _days(day: str) -> tuple[str, ...]:
    """The days meant by `mon`, `weekdays` or `all`."""
    days = {"weekdays": WEEKDAY_KEYS[:5], "all": WEEKDAY_KEYS}.get(day, (day,))
    if days[0] not in WEEKDAY_KEYS:
        raise typer.BadParameter(
            f"unknown day {day!r}; pick from {', '.join(WEEKDAY_KEYS)}, 'weekdays' or 'all'"
        )
    return days


@app.command("set-target")
@friendly_errors
def set_target(
    day: str = typer.Argument(..., help="mon/tue/wed/thu/fri/sat/sun, 'weekdays' or 'all'"),
    target_f: float = typer.Argument(..., help="Desired indoor temperature in °F"),
    config: Optional[Path] = ConfigOption,
) -> None:
    """Set the target indoor temperature for a day, the weekdays or all days."""
    days = _days(day)

    def change(cfg: AppConfig) -> None:
        for d in days:
            current = getattr(cfg.schedule, d)
            setattr(cfg.schedule, d, current.model_copy(update={"target_f": target_f}))
        cfg.preset = "custom"

    _store(config).update(change)
    typer.echo(f"Set target_f={target_f:g} for {', '.join(days)}.")


@app.command("set-leave-time")
@friendly_errors
def set_leave_time(
    day: str = typer.Argument(..., help="mon/tue/wed/thu/fri/sat/sun, 'weekdays' or 'all'"),
    leave_at: str = typer.Argument(..., help='"HH:MM", or "home" for home all day'),
    config: Optional[Path] = ConfigOption,
) -> None:
    """Set your typical departure time for a day so CLOSE pings know when to back off."""
    days = _days(day)
    at_home = leave_at.lower() == "home"
    if not at_home:
        try:
            leave = time.fromisoformat(pad_hour(leave_at))
        except ValueError:
            raise typer.BadParameter(f'invalid time {leave_at!r}; expected "HH:MM" or "home"')

    def change(cfg: AppConfig) -> None:
        for d in days:
            current = getattr(cfg.schedule, d)
            update = (
                {"home_all_day": True, "leave_at": None}
                if at_home else {"home_all_day": False, "leave_at": leave}
            )
            setattr(cfg.schedule, d, current.model_copy(update=update))

    _store(config).update(change)
    typer.echo(f"Updated leave time for {', '.join(days)}.")


@app.command("web-push-keys")
@friendly_errors
def web_push_keys(
    config: Optional[Path] = typer.Option(
        None, "--config", "-c",
        help="Save the keys into this config and turn on the web_push channel.",
    ),
) -> None:
    """Generate a fresh VAPID keypair for browser push notifications."""
    public, private = generate_vapid_keys()
    if config is not None:
        store = _store(config)

        def enable(cfg: AppConfig) -> None:
            from .config import WebPushConfig

            current = cfg.notifications.web_push or WebPushConfig()
            cfg.notifications.web_push = current.model_copy(
                update={"vapid_public_key": public, "vapid_private_key": private}
            )
            if "web_push" not in cfg.notifications.services:
                cfg.notifications.services = [
                    s for s in cfg.notifications.services if s != "console"
                ] + ["web_push"]

        store.update(enable)
        typer.echo(f"Saved new keys into {config} and enabled web_push.")
        typer.echo("Browsers that subscribed with the old keys need to re-enable notifications.")
        return
    typer.echo("Paste into config.yaml:")
    typer.echo("")
    typer.echo("notifications:")
    typer.echo("  services: [web_push]")
    typer.echo("  web_push:")
    typer.echo(f'    vapid_public_key: "{public}"')
    typer.echo(f'    vapid_private_key: "{private}"')
    typer.echo('    vapid_subject: "mailto:you@example.com"')


if __name__ == "__main__":
    app()
