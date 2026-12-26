"""The polling loop.

Every POLL_MINUTES: take a snapshot (indoor temperature, forecast, air
quality), run the engine, and notify if what the user should do has
changed since they were last told.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.blocking import BlockingScheduler

from . import history
from .config import AppConfig, ConfigStore
from .engine import (
    Decision,
    WindowState,
    advance,
    format_notification,
    news_in,
    windows_open_now,
)
from .files import hand_over
from .notifiers import Notifier
from .runtime import Runtime, SetupRequired, Snapshot
from .thermal import Observation, connect, log_observation


POLL_MINUTES = 15

logger = logging.getLogger("nightcool.daemon")

# One poll at a time per process, however it was triggered.
_poll_lock = threading.Lock()


def run_once(
    rt: Runtime,
    *,
    notifier: Notifier | None = None,
) -> Decision:
    """Run one poll cycle. Returns the engine's decision for inspection."""
    with _poll_lock:
        return _run_once(rt, notifier)


def _run_once(rt: Runtime, notifier: Notifier | None) -> Decision:
    rt.save_unsaved()
    try:
        snap = rt.snapshot()
    except SetupRequired as e:
        logger.info("%s", e)
        return Decision("wait_until", [], None, None, str(e), cause="setup_required")

    for problem in snap.problems:
        logger.warning("%s: %s", problem.source, rt.for_log(problem.message))

    cfg = rt.cfg
    decision = snap.decision
    notify, new_state = advance(
        decision, snap.window_state, snap.now, schedule=cfg.schedule, prefs=cfg.prefs
    )
    news = news_in(decision, snap.window_state, new_state) if notify else decision
    title, body = format_notification(news, cfg.windows, snap.now)
    sent = False
    if notify:
        try:
            (notifier or rt.notifier()).send(title, body)
            sent = True
            logger.info("Notified: %s — %s", title, body)
        except Exception as e:  # noqa: BLE001 — a dead channel must not stop the loop.
            # The state is left alone, so the next poll tries again.
            logger.error("Could not send notification (%s): %s", title, e)
            new_state = snap.window_state
    else:
        logger.debug(
            "No notification: action=%s last=%s", decision.action, snap.window_state.last_action
        )
    if new_state != snap.window_state:
        rt.save_window_state(new_state)
    estimate = snap.indoor_estimate
    if estimate is not None and (
        new_state.last_action == "open" or estimate.temperature_f != estimate.typed_f
    ):
        # Until windows have been opened, the typed-in reading says it all.
        rt.save_indoor_estimate(estimate)

    _log_poll(rt, snap, title, sent, new_state)
    return decision


def _log_poll(rt: Runtime, snap: Snapshot, title: str, sent: bool, state: WindowState) -> None:
    """Append this poll to the data log (thermal model + history). Soft-fails."""
    cur = snap.forecast[0] if snap.forecast else None
    decision = snap.decision
    try:
        path = rt.data_log_path
        path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not path.exists()
        conn = connect(path)
        try:
            if is_new:
                hand_over(path)
            log_observation(
                conn,
                Observation(
                    ts=snap.now,
                    indoor_f=snap.indoor_f,
                    outdoor_f=cur.temperature_f if cur else None,
                    wind_mph=cur.wind_speed_mph if cur else None,
                    rain_pct=cur.rain_chance_pct if cur else None,
                    action=decision.action,
                    windows_open=bool(windows_open_now(state, snap.now)),
                    hvac_active=None,
                    indoor_source=snap.indoor_source,
                ),
            )
        finally:
            conn.close()
        if cur is not None or sent:
            # With no forecast there was no real decision to remember,
            # unless it was "close up": the comfort floor needs no forecast.
            hconn = history.connect(path)
            try:
                history.record_event(
                    hconn,
                    history.DecisionEvent(
                        ts=snap.now,
                        action=decision.action,
                        cause=decision.cause,
                        title=title,
                        reason=decision.reason,
                        windows=tuple(decision.eligible_windows),
                        indoor_f=round(snap.decision_indoor_f, 1),
                        outdoor_f=cur.temperature_f if cur else None,
                        notified=sent,
                        open_at=state.opens_at if sent and decision.action == "open" else None,
                    ),
                )
            finally:
                hconn.close()
    except Exception as e:  # noqa: BLE001 — logging must never break the daemon.
        logger.warning("data log write failed: %s", e)


def _poll_job(rt: Runtime) -> None:
    try:
        run_once(rt)
    except Exception:  # noqa: BLE001 — keep the schedule alive whatever happens.
        logger.exception("Poll failed")


def _add_poll_job(scheduler: Any, rt: Runtime) -> None:
    scheduler.add_job(
        _poll_job,
        "interval",
        minutes=POLL_MINUTES,
        args=[rt],
        next_run_time=datetime.now().astimezone(),
        max_instances=1,
        coalesce=True,
    )


def as_runtime(cfg: AppConfig | ConfigStore | Runtime, state_path: Path | None = None) -> Runtime:
    """Accept a config, a store or a ready Runtime."""
    if isinstance(cfg, Runtime):
        return cfg
    if state_path is None:
        raise ValueError("state_path is required")
    return Runtime(cfg, state_path)


def run_daemon(cfg: AppConfig | ConfigStore | Runtime, state_path: Path | None = None) -> None:
    """Block forever, polling every POLL_MINUTES."""
    rt = as_runtime(cfg, state_path)
    scheduler = BlockingScheduler()
    _add_poll_job(scheduler, rt)
    logger.info("Starting daemon: poll every %d minutes", POLL_MINUTES)
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Daemon stopped")


def start_background_daemon(rt: Runtime) -> BackgroundScheduler:
    """Start the polling loop on a background thread (for `nightcool run`,
    where the web server owns the main thread). Returns the scheduler so
    the caller can `shutdown()` it."""
    scheduler = BackgroundScheduler(daemon=True)
    _add_poll_job(scheduler, rt)
    scheduler.start()
    logger.info("Background polling started: every %d minutes", POLL_MINUTES)
    return scheduler
