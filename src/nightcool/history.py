"""Decision history: what BreezeBot recommended, and when.

One row per *change* in the recommendation (or per notification sent), kept
in the same SQLite file as the thermal data log but in its own table. The
web UI's history screen and the savings estimate read from here.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Sequence

from .engine import first_leave_between
from .models import DailySchedule


SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT    NOT NULL,
    action    TEXT    NOT NULL,
    cause     TEXT,
    title     TEXT,
    reason    TEXT,
    windows   TEXT,
    indoor_f  REAL,
    outdoor_f REAL,
    notified  INTEGER NOT NULL DEFAULT 0,
    open_at   TEXT
);

CREATE INDEX IF NOT EXISTS decisions_ts_idx ON decisions (ts);
"""


@dataclass(frozen=True)
class DecisionEvent:
    ts: datetime
    action: str
    cause: str | None
    title: str
    reason: str
    windows: tuple[str, ...] = ()
    indoor_f: float | None = None
    outdoor_f: float | None = None
    notified: bool = False
    # The hour an "open" named, when it was sent ahead of time.
    open_at: datetime | None = None

    def signature(self) -> tuple[str, str | None, tuple[str, ...]]:
        """What makes two consecutive decisions "the same" for logging."""
        return (self.action, self.cause, tuple(sorted(self.windows)))


def connect(path: Path) -> sqlite3.Connection:
    """Open (and lazily initialize) the history table in the store at `path`."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(decisions)")}
    if "open_at" not in columns:
        # A log started by an earlier version.
        conn.execute("ALTER TABLE decisions ADD COLUMN open_at TEXT")
        conn.commit()
    return conn


def _row_to_event(row: Sequence) -> DecisionEvent:
    return DecisionEvent(
        ts=datetime.fromisoformat(row[0]),
        action=row[1],
        cause=row[2],
        title=row[3] or "",
        reason=row[4] or "",
        windows=tuple(json.loads(row[5])) if row[5] else (),
        indoor_f=row[6],
        outdoor_f=row[7],
        notified=bool(row[8]),
        open_at=datetime.fromisoformat(row[9]) if row[9] else None,
    )


_COLUMNS = "ts, action, cause, title, reason, windows, indoor_f, outdoor_f, notified, open_at"


def last_event(conn: sqlite3.Connection) -> DecisionEvent | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM decisions ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return _row_to_event(row) if row else None


def record_event(conn: sqlite3.Connection, event: DecisionEvent) -> bool:
    """Append `event` if it differs from the previous one or was notified.

    Returns True if a row was written. Polls that just repeat the last
    recommendation aren't history.
    """
    previous = last_event(conn)
    if (
        previous is not None
        and not event.notified
        and previous.signature() == event.signature()
    ):
        return False
    conn.execute(
        f"INSERT INTO decisions ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            event.ts.isoformat(),
            event.action,
            event.cause,
            event.title,
            event.reason,
            json.dumps(list(event.windows)),
            event.indoor_f,
            event.outdoor_f,
            int(event.notified),
            event.open_at.isoformat() if event.open_at else None,
        ),
    )
    conn.commit()
    return True


def load_events(
    conn: sqlite3.Connection,
    *,
    since: datetime | None = None,
    limit: int | None = 500,
    notified_only: bool = False,
) -> list[DecisionEvent]:
    """Events newest-first, optionally only those at or after `since`.

    `limit` caps the rows read, for showing as a list. Pass None for sums
    over a period, or a busy year silently counts only its newest part.
    """
    where = "WHERE notified = 1" if notified_only else ""
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM decisions {where} ORDER BY id DESC LIMIT ?",
        (-1 if limit is None else int(limit),),
    ).fetchall()
    events = [_row_to_event(r) for r in rows]
    if since is not None:
        events = [e for e in events if _comparable(e.ts, since) >= since]
    return events


def _comparable(ts: datetime, reference: datetime) -> datetime:
    """Make a stored timestamp comparable with `reference` (naive vs aware)."""
    if ts.tzinfo is None and reference.tzinfo is not None:
        return ts.replace(tzinfo=reference.tzinfo)
    if ts.tzinfo is not None and reference.tzinfo is None:
        return ts.replace(tzinfo=None)
    return ts


def _open_hours(
    notified: Sequence[DecisionEvent], schedule: DailySchedule, now: datetime | None
) -> float:
    """Hours the windows were open, if the user did as they were told.

    `notified` is oldest first. Not every opening has a close: someone who
    leaves the house shuts the windows on the way out and isn't sent one.
    """
    total = timedelta(0)
    opened_at: datetime | None = None
    open_windows: set[str] = set()

    def end(at: datetime) -> None:
        nonlocal total, opened_at
        assert opened_at is not None
        span = at - _comparable(opened_at, at)
        # A session longer than a day means a close went missing.
        total += min(max(span, timedelta(0)), timedelta(hours=24))
        opened_at = None

    def left_before(at: datetime) -> datetime | None:
        assert opened_at is not None
        return first_leave_between(_comparable(opened_at, at), at, schedule)

    for event in notified:
        if opened_at is not None:
            left_at = left_before(event.ts)
            if left_at is not None:
                end(left_at)
        if event.action == "open":
            if opened_at is None:
                opened_at = event.open_at or event.ts
                open_windows = set()
            open_windows |= set(event.windows)
        elif event.action == "close" and opened_at is not None:
            open_windows -= set(event.windows)
            if not event.windows or not open_windows:
                end(event.ts)
    if opened_at is not None and now is not None:
        end(left_before(now) or now)
    return total.total_seconds() / 3600


def summarize(
    events: Sequence[DecisionEvent],
    *,
    days: int,
    schedule: DailySchedule | None = None,
    now: datetime | None = None,
) -> dict[str, float | int]:
    """Roll events (any order) up into the numbers the history screen shows.

    `schedule` says when they leave the house (today's schedule stands in
    for past ones), and `now` lets windows that are still open count.
    """
    ordered = sorted((e for e in events if e.notified), key=lambda e: e.ts.timestamp())
    opens = [e for e in ordered if e.action == "open"]
    closes = [e for e in ordered if e.action == "close"]
    return {
        "days": days,
        "open_notifications": len(opens),
        "close_notifications": len(closes),
        "nights_with_cooling": len({e.ts.date() for e in opens}),
        "open_hours": round(_open_hours(ordered, schedule or DailySchedule(), now), 1),
    }
