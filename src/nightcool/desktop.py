"""Desktop entry point: what the packaged app runs when you double-click it.

No terminal, no arguments. It keeps its files in the per-user data folder
(see `paths.user_data_dir`), creates a starter config on first run, starts
the polling loop and the web app in one process, and opens the browser —
where first-run setup asks for the address.

Running it a second time just opens the browser on the copy that's
already running. With no window to close, it is stopped from the web app:
Settings > About > Quit BreezeBot.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import webbrowser
from pathlib import Path

from .config import ConfigStore, load_config
from .files import write_atomically
from .paths import CONFIG_NAME, STATE_NAME, user_data_dir
from .presets import DEFAULT_PRESET


LOG_NAME = "breezebot.log"
logger = logging.getLogger("nightcool.desktop")


def ensure_home(home: Path | None = None) -> tuple[Path, Path]:
    """Create the data folder and a starter config if needed.

    Returns (config path, state path).
    """
    from .cli import render_starter_config

    home = Path(home) if home is not None else user_data_dir()
    home.mkdir(parents=True, exist_ok=True)
    config_path = home / CONFIG_NAME
    if not config_path.exists():
        write_atomically(config_path, render_starter_config(DEFAULT_PRESET))
    return config_path, home / STATE_NAME


def _configure_logging(home: Path) -> None:
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(
            home / LOG_NAME, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
    ]
    # A windowed app has no console; only add one when there is somewhere to write.
    if sys.stderr is not None and getattr(sys.stderr, "isatty", lambda: False)():
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def _ensure_streams() -> None:
    """Give a windowed app somewhere for stdout and stderr to go.

    Started without a console (pythonw on Windows, a windowed frozen app),
    `sys.stdout` and `sys.stderr` are None. The web server's log setup calls
    `.isatty()` on them, and `print` writes to them, so both would crash
    the app before it showed anything.
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


def already_running(url: str) -> bool:
    """True if a BreezeBot server is already answering at `url`."""
    import httpx

    try:
        r = httpx.get(f"{url}/healthz", timeout=1.5)
        return r.status_code == 200 and bool(r.json().get("ok"))
    except (httpx.HTTPError, ValueError, AttributeError):
        # AttributeError: some other program answered with JSON that isn't an object.
        return False


def main() -> int:
    _ensure_streams()
    home = user_data_dir()
    config_path, state_path = ensure_home(home)
    _configure_logging(home)
    try:
        cfg = load_config(config_path)
    except Exception as e:  # noqa: BLE001 — say what's wrong with the file and stop.
        logger.error("Cannot read %s: %s", config_path, e)
        print(f"BreezeBot can't read {config_path}:\n  {e}", file=sys.stderr)
        return 1

    host = "127.0.0.1" if cfg.web.host in ("0.0.0.0", "::") else cfg.web.host
    url = f"http://{host}:{cfg.web.port}"
    open_browser = os.environ.get("BREEZEBOT_NO_BROWSER") != "1"

    if already_running(url):
        logger.info("Already running at %s; opening the browser", url)
        if open_browser:
            webbrowser.open(url)
        return 0

    from .cli import _open_browser_later
    from .daemon import start_background_daemon
    from .runtime import Runtime
    from .web import run_server

    rt = Runtime(ConfigStore(cfg, config_path), state_path)
    logger.info("BreezeBot starting; data folder %s", home)
    scheduler = start_background_daemon(rt)
    if open_browser:
        _open_browser_later(url)
    try:
        run_server(rt, can_quit=True)
    finally:
        scheduler.shutdown(wait=False)
    logger.info("BreezeBot stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
