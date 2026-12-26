"""Decision history: what gets recorded, what comes back, and the summary."""
from __future__ import annotations

import sqlite3
from datetime import datetime, time, timedelta, timezone

import pytest

from nightcool import history
from nightcool.config import DailySchedule, DaySchedule
from nightcool.history import DecisionEvent, load_events, record_event, summarize
from nightcool.thermal import Observation, connect as connect_thermal, load_observations, log_observation

from .conftest import DENVER


EVENING = datetime(2024, 6, 15, 21, 0, tzinfo=DENVER)


def event(
    minutes: float = 0,
    action: str = "open",
    cause: str | None = "cooling",
    windows: tuple[str, ...] = ("bedroom",),
    notified: bool = False,
    **extra,
) -> DecisionEvent:
    fields = {
        "ts": EVENING + timedelta(minutes=minutes),
        "action": action,
        "cause": cause,
        "title": f"{action} title",
        "reason": f"{action} because {cause}",
        "windows": windows,
        "notified": notified,
    }
    fields.update(extra)
    return DecisionEvent(**fields)


@pytest.fixture
def conn(tmp_path):
    connection = history.connect(tmp_path / "data_log.sqlite")
    yield connection
    connection.close()


# ---- recording ---------------------------------------------------------------------


def test_empty_history(conn):
    assert history.last_event(conn) is None
    assert load_events(conn) == []


def test_event_round_trips_through_the_database(conn):
    original = event(
        action="open", cause="cooling", windows=("bedroom", "office"), notified=True,
        title="Open the windows", reason="Outdoor 62.0°F — indoor 71.0°F.",
        indoor_f=71.0, outdoor_f=62.0,
    )
    assert record_event(conn, original) is True
    assert load_events(conn) == [original]
    assert history.last_event(conn) == original


def test_event_with_missing_optional_values_round_trips(conn):
    original = event(action="wait_until", cause=None, windows=(), indoor_f=None, outdoor_f=None)
    record_event(conn, original)
    assert load_events(conn) == [original]


def test_repeat_of_the_same_recommendation_is_not_history(conn):
    assert record_event(conn, event(0)) is True
    assert record_event(conn, event(15)) is False
    assert record_event(conn, event(30, reason="worded differently", indoor_f=70.0)) is False
    assert [e.ts for e in load_events(conn)] == [EVENING]


@pytest.mark.parametrize(
    "changed",
    [
        {"action": "close"},
        {"cause": "air_quality"},
        {"windows": ("bedroom", "office")},
        {"windows": ()},
    ],
    ids=["action", "cause", "more windows", "no windows"],
)
def test_a_change_in_the_recommendation_is_recorded(conn, changed):
    record_event(conn, event(0))
    assert record_event(conn, event(15, **changed)) is True
    assert len(load_events(conn)) == 2


def test_window_order_is_not_a_change(conn):
    record_event(conn, event(0, windows=("bedroom", "office")))
    assert record_event(conn, event(15, windows=("office", "bedroom"))) is False


def test_a_notification_is_always_recorded_even_if_nothing_changed(conn):
    """OPEN held back by quiet hours, then sent in the morning: same
    recommendation, but the user was only told the second time."""
    record_event(conn, event(0, notified=False))
    assert record_event(conn, event(480, notified=True)) is True
    assert [e.notified for e in load_events(conn)] == [True, False]


def test_going_back_to_an_earlier_recommendation_is_recorded(conn):
    for minutes, action in [(0, "open"), (15, "wait_until"), (30, "open")]:
        record_event(conn, event(minutes, action=action))
    assert [e.action for e in load_events(conn)] == ["open", "wait_until", "open"]


def test_history_survives_reopening_the_file(tmp_path):
    path = tmp_path / "nested" / "data_log.sqlite"
    first = history.connect(path)       # Creates the folder too.
    record_event(first, event(0))
    first.close()

    second = history.connect(path)
    try:
        assert record_event(second, event(15)) is False      # Still knows the last one.
        assert len(load_events(second)) == 1
    finally:
        second.close()


def test_history_shares_the_file_with_the_thermal_log(tmp_path):
    path = tmp_path / "data_log.sqlite"
    thermal = connect_thermal(path)
    log_observation(
        thermal,
        Observation(ts=EVENING, indoor_f=71.0, outdoor_f=62.0, wind_mph=5.0, rain_pct=0.0,
                    action="open", windows_open=True, hvac_active=None),
    )
    thermal.close()

    conn = history.connect(path)
    record_event(conn, event(0))
    conn.close()

    thermal = connect_thermal(path)
    try:
        assert len(load_observations(thermal)) == 1
    finally:
        thermal.close()
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT count(*) FROM decisions").fetchone() == (1,)
    finally:
        conn.close()


# ---- loading -------------------------------------------------------------------------


def test_events_come_back_newest_first(conn):
    for minutes, action in [(0, "open"), (60, "close"), (120, "wait_until")]:
        record_event(conn, event(minutes, action=action))
    assert [e.action for e in load_events(conn)] == ["wait_until", "close", "open"]


def test_since_keeps_events_at_or_after_the_cutoff(conn):
    for days_ago in (40, 30, 29, 1):
        record_event(conn, event(-days_ago * 24 * 60, cause=f"day-{days_ago}"))

    recent = load_events(conn, since=EVENING - timedelta(days=30))

    assert [e.cause for e in recent] == ["day-1", "day-29", "day-30"]


def test_since_in_another_time_zone_compares_instants(conn):
    record_event(conn, event(0))                      # 21:00 Denver = 03:00 UTC next day.
    cutoff_utc = datetime(2024, 6, 16, 3, 0, tzinfo=timezone.utc)
    assert len(load_events(conn, since=cutoff_utc)) == 1
    assert load_events(conn, since=cutoff_utc + timedelta(seconds=1)) == []


def test_since_works_when_stored_and_requested_times_differ_in_awareness(conn):
    naive = datetime(2024, 6, 15, 21, 0)
    record_event(conn, event(0, ts=naive))
    record_event(conn, event(0, ts=naive - timedelta(days=3), action="close"))

    aware_cutoff = datetime(2024, 6, 14, 0, 0, tzinfo=DENVER)
    assert [e.action for e in load_events(conn, since=aware_cutoff)] == ["open"]


def test_limit_caps_the_number_of_events(conn):
    for i in range(10):
        record_event(conn, event(i * 15, action="open" if i % 2 else "close"))
    newest_three = load_events(conn, limit=3)
    assert [e.ts for e in newest_three] == [EVENING + timedelta(minutes=m) for m in (135, 120, 105)]


# ---- summary -------------------------------------------------------------------------


def test_summary_of_nothing():
    assert summarize([], days=30) == {
        "days": 30,
        "open_notifications": 0,
        "close_notifications": 0,
        "nights_with_cooling": 0,
        "open_hours": 0.0,
    }


def test_summary_of_two_ordinary_nights():
    night_one = datetime(2024, 6, 15, 21, 0, tzinfo=DENVER)
    night_two = datetime(2024, 6, 16, 20, 30, tzinfo=DENVER)
    events = [
        event(ts=night_one, action="open", notified=True),
        event(ts=night_one + timedelta(hours=9), action="close", cause="warmup", windows=(), notified=True),
        event(ts=night_two, action="open", notified=True),
        event(ts=night_two + timedelta(hours=9, minutes=30), action="close", cause="warmup",
              windows=(), notified=True),
    ]

    assert summarize(events, days=7) == {
        "days": 7,
        "open_notifications": 2,
        "close_notifications": 2,
        "nights_with_cooling": 2,
        "open_hours": 18.5,
    }


def test_summary_does_not_depend_on_the_order_of_events():
    events = [
        event(0, action="open", notified=True),
        event(600, action="close", cause="warmup", windows=(), notified=True),
    ]
    assert summarize(events, days=30) == summarize(list(reversed(events)), days=30)
    assert summarize(events, days=30)["open_hours"] == 10.0


def test_summary_only_counts_what_the_user_was_actually_told():
    events = [
        event(0, action="open", notified=False),           # Quiet hours: never sent.
        event(600, action="close", cause="warmup", windows=(), notified=False),
        event(1440, action="wait_until", cause="not_yet", windows=(), notified=False),
    ]
    summary = summarize(events, days=30)
    assert (summary["open_notifications"], summary["close_notifications"]) == (0, 0)
    assert summary["nights_with_cooling"] == 0
    assert summary["open_hours"] == 0.0


def test_partial_close_does_not_end_the_night():
    """Rain closes the bedroom at midnight; the bathroom stays open until morning."""
    events = [
        event(0, action="open", windows=("bedroom", "bath"), notified=True),
        event(180, action="close", cause="rain", windows=("bedroom",), notified=True),
        event(540, action="close", cause="warmup", windows=(), notified=True),
    ]
    summary = summarize(events, days=30)
    assert summary["open_hours"] == 9.0
    assert summary["close_notifications"] == 2


def test_two_opens_on_one_evening_are_one_night():
    events = [
        event(0, action="open", notified=True),
        event(60, action="close", cause="rain", windows=(), notified=True),
        event(120, action="open", notified=True),
        event(180, action="close", cause="warmup", windows=(), notified=True),
    ]
    summary = summarize(events, days=30)
    assert summary["open_notifications"] == 2
    assert summary["nights_with_cooling"] == 1
    assert summary["open_hours"] == 2.0


def test_a_missing_close_cannot_run_up_days_of_open_hours():
    events = [
        event(0, action="open", notified=True),
        event(5 * 24 * 60, action="close", cause="warmup", windows=(), notified=True),
    ]
    assert summarize(events, days=30)["open_hours"] == 24.0


def test_close_without_an_open_counts_no_hours():
    events = [event(0, action="close", cause="warmup", windows=(), notified=True)]
    summary = summarize(events, days=30)
    assert summary["open_hours"] == 0.0
    assert summary["close_notifications"] == 1


def _commuters() -> DailySchedule:
    workday = DaySchedule(target_f=68, leave_at=time(7, 30))
    return DailySchedule(**{day: workday for day in ("mon", "tue", "wed", "thu", "fri")})


def test_a_night_that_ended_with_leaving_the_house_counts_until_then():
    """No close is sent to someone who shuts the windows on the way out, and
    those nights used to add nothing (or run on into the next one)."""
    monday = datetime(2024, 6, 17, 21, 30, tzinfo=DENVER)
    events = [event(ts=monday + timedelta(days=n), notified=True) for n in range(3)]
    summary = summarize(events, days=7, schedule=_commuters(), now=monday + timedelta(days=4))
    assert summary["open_hours"] == 30.0


def test_a_night_starts_at_the_hour_that_was_announced():
    events = [
        event(0, notified=True, open_at=EVENING + timedelta(hours=2)),
        event(600, action="close", cause="warmup", windows=(), notified=True),
    ]
    assert summarize(events, days=7)["open_hours"] == 8.0


def test_closing_the_last_window_by_name_ends_the_night():
    events = [
        event(0, windows=("bath",), notified=True),
        event(60, windows=("bed",), notified=True),
        event(120, action="close", cause="rain", windows=("bed",), notified=True),
        event(300, action="close", cause="rain", windows=("bath",), notified=True),
        event(400, action="close", cause="warmup", windows=(), notified=True),
    ]
    assert summarize(events, days=7)["open_hours"] == 5.0


def test_windows_that_are_open_now_count_up_to_now():
    events = [event(0, notified=True)]
    assert summarize(events, days=7, now=EVENING + timedelta(hours=3))["open_hours"] == 3.0
    ahead = [event(0, notified=True, open_at=EVENING + timedelta(hours=2))]
    assert summarize(ahead, days=7, now=EVENING + timedelta(hours=1))["open_hours"] == 0


def test_a_log_from_an_earlier_version_is_upgraded_in_place(tmp_path):
    path = tmp_path / "data_log.sqlite"
    old = sqlite3.connect(path)
    old.executescript(history.SCHEMA.replace(",\n    open_at   TEXT", ""))
    old.execute(
        "INSERT INTO decisions (ts, action, windows, notified) VALUES (?, 'open', '[\"bedroom\"]', 1)",
        (EVENING.isoformat(),),
    )
    old.commit()
    assert "open_at" not in {row[1] for row in old.execute("PRAGMA table_info(decisions)")}
    old.close()

    for _ in range(2):          # The second time there is nothing left to do.
        conn = history.connect(path)
        try:
            assert load_events(conn)[-1].windows == ("bedroom",)
            record_event(conn, event(60, notified=True, open_at=EVENING + timedelta(hours=2)))
            assert load_events(conn)[0].open_at == EVENING + timedelta(hours=2)
        finally:
            conn.close()


def test_sums_are_not_limited_to_what_fits_in_the_list(conn):
    for n in range(40):
        record_event(conn, event(n * 60, action="open" if n % 2 == 0 else "close", notified=n % 4 < 2))
    assert len(load_events(conn, limit=10)) == 10
    told = load_events(conn, limit=None, notified_only=True)
    assert len(told) == 20 and all(e.notified for e in told)


def test_open_still_in_progress_counts_no_hours_yet():
    assert summarize([event(0, action="open", notified=True)], days=30)["open_hours"] == 0.0


def test_summary_handles_naive_and_aware_timestamps_together():
    events = [
        event(ts=datetime(2024, 6, 15, 21, 0), action="open", notified=True),
        event(ts=datetime(2024, 6, 16, 6, 0, tzinfo=DENVER), action="close", cause="warmup",
              windows=(), notified=True),
    ]
    assert summarize(events, days=30)["open_hours"] == 9.0
