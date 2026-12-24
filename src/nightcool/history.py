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
    notified  INTEGER NOT NULL DEFAULT 0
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

    def signature(self) -> tuple[str, str | None, tuple[str, ...]]:
        """What makes two consecutive decisions "the same" for logging."""
        return (self.action, self.cause, tuple(sorted(self.windows)))


def connect(path: Path) -> sqlite3.Connection:
    """Open (and lazily initialize) the history table in the store at `path`."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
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
    )


_COLUMNS = "ts, action, cause, title, reason, windows, indoor_f, outdoor_f, notified"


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
        f"INSERT INTO decisions ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
        ),
    )
    conn.commit()
    return True


def load_events(
    conn: sqlite3.Connection, *, since: datetime | None = None, limit: int = 500
) -> list[DecisionEvent]:
    """Events newest-first, optionally only those at or after `since`."""
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM decisions ORDER BY id DESC LIMIT ?", (int(limit),)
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


def summarize(events: Sequence[DecisionEvent], *, days: int) -> dict[str, float | int]:
    """Roll events (any order) up into the numbers the history screen shows."""
    ordered = sorted(events, key=lambda e: e.ts.timestamp())
    opens = [e for e in ordered if e.action == "open" and e.notified]
    closes = [e for e in ordered if e.action == "close" and e.notified]
    open_hours = 0.0
    opened_at: datetime | None = None
    for event in ordered:
        if not event.notified:
            continue
        if event.action == "open" and opened_at is None:
            opened_at = event.ts
        elif event.action == "close" and opened_at is not None and not event.windows:
            span = event.ts - _comparable(opened_at, event.ts)
            # A "session" longer than a day means a CLOSE went missing.
            open_hours += min(max(span, timedelta(0)), timedelta(hours=24)).total_seconds() / 3600
            opened_at = None
    return {
        "days": days,
        "open_notifications": len(opens),
        "close_notifications": len(closes),
        "nights_with_cooling": len({e.ts.date() for e in opens}),
        "open_hours": round(open_hours, 1),
    }
