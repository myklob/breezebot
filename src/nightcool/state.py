"""Tiny JSON-backed state store.

Holds what the user was last told (for dedup), the manually-entered indoor
temperature, the list of web-push subscriptions and a few caches. No
database; the file lives next to the config.

The daemon and the web server are usually separate processes writing the
same file, so every read-modify-write goes through `update_state()`, which
holds a lock file for the duration. Plain `read_state()` is always safe:
writes are atomic.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar


logger = logging.getLogger("nightcool.state")
T = TypeVar("T")

# Serializes writers inside one process (threads); the lock file handles
# other processes.
_process_lock = threading.RLock()


def read_state(path: Path) -> dict[str, Any]:
    """Load state from disk; return an empty dict if the file is missing.

    A state file that isn't valid JSON is treated as empty rather than
    fatal: everything in it can be rebuilt, and a daemon that refuses to
    start is worse than one that has forgotten a cache.
    """
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError as e:
        logger.warning("%s is not valid JSON (%s); starting from empty state", p, e)
        return {}
    return data if isinstance(data, dict) else {}


def write_state(path: Path, state: dict[str, Any]) -> None:
    """Atomically overwrite the state file (write-to-temp then rename)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(state, indent=2, default=str)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".state.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold an exclusive cross-process lock for `path` (via `<path>.lock`)."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _process_lock, open(lock_path, "a+b") as handle:
        if os.name == "nt":  # pragma: no cover — exercised on Windows only.
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def update_state(path: Path, mutate: Callable[[dict[str, Any]], T]) -> T:
    """Read the state, apply `mutate` to it, and write it back — all under
    a lock, so two processes can't overwrite each other's changes.

    Returns whatever `mutate` returns.
    """
    p = Path(path)
    with _locked(p):
        state = read_state(p)
        before = json.dumps(state, sort_keys=True, default=str)
        result = mutate(state)
        if json.dumps(state, sort_keys=True, default=str) != before:
            write_state(p, state)
        return result


def get_last_action(state: dict[str, Any]) -> str | None:
    return state.get("last_action")


def set_last_action(state: dict[str, Any], action: str, now: datetime) -> None:
    state["last_action"] = action
    state["last_action_time"] = now.isoformat()


def get_indoor_temp(state: dict[str, Any], default: float) -> float:
    val = state.get("indoor_temp_f")
    return float(val) if val is not None else float(default)


def get_indoor_temp_or_none(state: dict[str, Any]) -> float | None:
    val = state.get("indoor_temp_f")
    return float(val) if val is not None else None


def set_indoor_temp(state: dict[str, Any], temp_f: float, now: datetime) -> None:
    state["indoor_temp_f"] = float(temp_f)
    state["indoor_temp_time"] = now.isoformat()


def list_subscriptions(state: dict[str, Any]) -> list[dict[str, Any]]:
    """All registered web-push subscriptions."""
    return list(state.get("push_subscriptions", []))


def add_subscription(state: dict[str, Any], subscription: dict[str, Any]) -> bool:
    """Append `subscription` if its endpoint isn't already registered.

    Returns True if newly added. A re-subscribe with fresh keys replaces
    the stored copy.
    """
    subs = list(state.get("push_subscriptions", []))
    endpoint = subscription.get("endpoint")
    if not endpoint:
        raise ValueError("subscription missing endpoint")
    for i, existing in enumerate(subs):
        if existing.get("endpoint") == endpoint:
            if existing != subscription:
                subs[i] = subscription
                state["push_subscriptions"] = subs
            return False
    subs.append(subscription)
    state["push_subscriptions"] = subs
    return True


def remove_subscription(state: dict[str, Any], endpoint: str) -> bool:
    """Drop the subscription with the given endpoint. Returns True if removed."""
    subs = list(state.get("push_subscriptions", []))
    kept = [s for s in subs if s.get("endpoint") != endpoint]
    if len(kept) == len(subs):
        return False
    state["push_subscriptions"] = kept
    return True
