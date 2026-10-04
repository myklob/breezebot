"""Daemon-level integration test: state dedup with a MockWeatherProvider."""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from nightcool.config import (
    AppConfig,
    DailySchedule,
    DaySchedule,
    Exposure,
    IndoorTempConfig,
    Location,
    NotificationConfig,
    Security,
    WebServerConfig,
    Window,
)
from nightcool.daemon import run_once
from nightcool.engine import HourlyForecast
from nightcool.state import set_indoor_temp, write_state
from nightcool.weather import MockWeatherProvider


def _cool_forecast(start: datetime) -> list[HourlyForecast]:
    return [
        HourlyForecast(
            timestamp=start + timedelta(hours=i),
            temperature_f=62.0,
            wind_speed_mph=5.0,
            wind_gust_mph=5.0,
            wind_direction_deg=270.0,
            rain_chance_pct=0.0,
        )
        for i in range(12)
    ]


def _make_cfg(tmp_path: Path) -> AppConfig:
    weekend = DaySchedule(target_f=65.0, home_all_day=True)
    return AppConfig(
        location=Location(latitude=39.0, longitude=-104.0, timezone="America/Denver"),
        schedule=DailySchedule(
            mon=weekend, tue=weekend, wed=weekend, thu=weekend, fri=weekend,
            sat=weekend, sun=weekend,
        ),
        indoor_temp=IndoorTempConfig(source="manual", manual_default_f=71.0),
        windows=[
            Window(id="br_west", name="Master West", exposure=Exposure.EXPOSED, security=Security.SECURE),
        ],
        notifications=NotificationConfig(service="console"),
        web=WebServerConfig(data_log_path=tmp_path / "data.sqlite"),
    )


def test_run_once_dedups_repeated_open(tmp_path, capsys):
    state_path = tmp_path / "state.json"
    cfg = _make_cfg(tmp_path)
    st: dict = {}
    set_indoor_temp(st, 71.0, datetime.now())
    write_state(state_path, st)

    fake_now = datetime(2024, 6, 15, 14, 0, tzinfo=timezone.utc)
    provider = MockWeatherProvider(_cool_forecast(fake_now))

    with patch("nightcool.daemon.datetime") as dt:
        dt.now.return_value = fake_now
        dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        rec1 = run_once(cfg, state_path, provider=provider)
        rec2 = run_once(cfg, state_path, provider=provider)

    assert rec1.action == "open"
    assert rec2.action == "open"

    captured = capsys.readouterr().out
    assert captured.count("OPEN:") == 1

    stored = json.loads(state_path.read_text())
    assert stored["last_action"] == "open"
    assert (tmp_path / "data.sqlite").exists()


def test_notify_write_keeps_state_changes_made_during_send(tmp_path):
    # notifier.send() can rewrite the state file (web-push pruning), and the
    # web UI can add a subscription mid-cycle. run_once must not clobber
    # those with the state it read at the top of the cycle.
    state_path = tmp_path / "state.json"
    cfg = _make_cfg(tmp_path)
    st: dict = {}
    set_indoor_temp(st, 71.0, datetime.now())
    write_state(state_path, st)

    fake_now = datetime(2024, 6, 15, 14, 0, tzinfo=timezone.utc)
    provider = MockWeatherProvider(_cool_forecast(fake_now))

    from nightcool.state import add_subscription, read_state

    class SideEffectNotifier:
        def send(self, title: str, body: str) -> None:
            current = read_state(state_path)
            add_subscription(current, {"endpoint": "https://push/added-during-send"})
            write_state(state_path, current)

    with patch("nightcool.daemon.datetime") as dt, \
         patch("nightcool.daemon.make_notifier", return_value=SideEffectNotifier()):
        dt.now.return_value = fake_now
        dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        rec = run_once(cfg, state_path, provider=provider)

    assert rec.action == "open"
    stored = json.loads(state_path.read_text())
    assert stored["last_action"] == "open"
    endpoints = [s["endpoint"] for s in stored.get("push_subscriptions", [])]
    assert "https://push/added-during-send" in endpoints
