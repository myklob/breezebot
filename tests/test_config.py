"""The YAML config: loading, validation, migrations, saving, and `ConfigStore`."""
from __future__ import annotations

import os
from datetime import time
from pathlib import Path

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from nightcool.config import (
    AppConfig,
    ConfigFileError,
    ConfigStore,
    DaySchedule,
    EmailConfig,
    Exposure,
    GatingConfig,
    Location,
    NotificationConfig,
    Security,
    WarningPrefs,
    WebPushConfig,
    Window,
    dump_config,
    load_config,
    save_config,
)
from nightcool.models import WEEKDAY_KEYS


VALID_YAML = """
location:
  address: "1600 Pennsylvania Ave NW, Washington DC"
  latitude: 38.8977
  longitude: -77.0365
  timezone: America/New_York

schedule:
  mon: { target_f: 68, leave_at: "07:30" }
  tue: { target_f: 68, leave_at: "07:30" }
  wed: { target_f: 68, leave_at: "07:30" }
  thu: { target_f: 68, leave_at: "07:30" }
  fri: { target_f: 68, leave_at: "07:30" }
  sat: { target_f: 65, home_all_day: true }
  sun: { target_f: 65, home_all_day: true }

comfort_floor:
  min_indoor_f: 60.0

prefs:
  hysteresis_f: 2.5
  min_tolerable_outdoor_f: 50
  quiet_hours_start: "22:30"
  quiet_hours_end: "06:00"

warnings:
  warn_on_rain: true
  bad_wind_sector_deg: [60, 120]

indoor_temp:
  source: manual
  manual_default_f: 71.0

windows:
  - id: br_west
    name: Master Bedroom West
    exposure: exposed
    security: secure
    on_bad_wind_sector: false
  - id: bathroom_upstairs
    name: Upstairs Bathroom
    exposure: tiled
    security: secure

notifications:
  service: ntfy
  ntfy_topic: nightcool-test-topic
"""

MINIMAL_YAML = """
location: {address: "Denver CO", timezone: America/Denver}
windows:
  - {id: w, name: w, exposure: exposed, security: secure}
"""


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _touch_later(path: Path, seconds: int = 5) -> None:
    """Make the file look modified without sleeping (mtime moves forward)."""
    stat = path.stat()
    later = stat.st_mtime_ns + seconds * 1_000_000_000
    os.utime(path, ns=(later, later))


def _edit(path: Path, text: str, seconds: int = 5) -> None:
    """What an editor saving the file looks like to the store."""
    path.write_text(text, encoding="utf-8")
    _touch_later(path, seconds)


# ---- loading ------------------------------------------------------------------


def test_load_full_config(tmp_path):
    cfg = load_config(_write(tmp_path / "config.yaml", VALID_YAML))
    assert cfg.location.latitude == pytest.approx(38.8977)
    assert cfg.location.timezone == "America/New_York"
    assert cfg.schedule.mon.target_f == 68.0
    assert cfg.schedule.mon.leave_at == time(7, 30)
    assert cfg.schedule.sat.home_all_day is True
    assert cfg.warnings.warn_on_rain is True
    assert cfg.warnings.bad_wind_sector_deg == (60.0, 120.0)
    assert cfg.prefs.quiet_hours_start == time(22, 30)
    assert cfg.comfort_floor.min_indoor_f == 60.0
    assert len(cfg.windows) == 2
    assert cfg.windows[0].exposure == Exposure.EXPOSED
    assert cfg.windows[1].exposure == Exposure.TILED
    assert cfg.notifications.service == "ntfy"


def test_defaults_fill_in_missing_sections(tmp_path):
    cfg = load_config(_write(tmp_path / "c.yaml", MINIMAL_YAML))
    assert cfg.schedule.sat.home_all_day is True
    assert cfg.schedule.mon.leave_at == time(7, 30)
    assert cfg.prefs.hysteresis_f == 2.5
    assert cfg.warnings.warn_on_rain is False
    assert cfg.gating.max_dew_point_f is None
    assert cfg.gating.max_aqi is None
    assert cfg.notifications.services == ["console"]
    assert cfg.web.host == "127.0.0.1"
    assert cfg.web.cors_origins == []


def test_duplicate_window_ids_rejected(tmp_path):
    bad = """
location: {address: "x", timezone: UTC}
windows:
  - {id: w1, name: a, exposure: exposed, security: secure}
  - {id: w1, name: b, exposure: exposed, security: secure}
"""
    with pytest.raises(ValidationError, match="window ids must be unique"):
        load_config(_write(tmp_path / "config.yaml", bad))


def test_bad_wind_sector_validates_range(tmp_path):
    bad = """
location: {address: "x", timezone: UTC}
warnings:
  bad_wind_sector_deg: [400, 500]
"""
    with pytest.raises(ValidationError, match="bad_wind_sector_deg"):
        load_config(_write(tmp_path / "config.yaml", bad))


def test_wind_sector_may_wrap_through_north():
    assert WarningPrefs(bad_wind_sector_deg=[350, 10]).bad_wind_sector_deg == (350.0, 10.0)


def test_location_without_address_or_coordinates_rejected(tmp_path):
    bad = "location: {timezone: America/Denver}\n"
    with pytest.raises(ValidationError, match="location requires"):
        load_config(_write(tmp_path / "config.yaml", bad))


@pytest.mark.parametrize(
    "location",
    [{"latitude": 39.7}, {"longitude": -105.0}, {"latitude": 91, "longitude": 0},
     {"latitude": 0, "longitude": 181}],
    ids=["latitude only", "longitude only", "latitude out of range", "longitude out of range"],
)
def test_incomplete_or_impossible_coordinates_rejected(location):
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"location": location})


@pytest.mark.parametrize("text", ["", "# only a comment\n", "- a\n- list\n", "just text\n"])
def test_file_that_is_not_a_mapping_is_a_clear_error(tmp_path, text):
    with pytest.raises(ValueError, match="empty or is not a YAML mapping"):
        load_config(_write(tmp_path / "config.yaml", text))


def test_broken_yaml_is_reported_as_a_value_error_naming_the_file(tmp_path):
    path = _write(tmp_path / "config.yaml", "location:\n  address: [unclosed\nprefs: {}\n")
    with pytest.raises(ValueError, match="config.yaml") as excinfo:
        load_config(path)
    assert "\n" not in str(excinfo.value)


# ---- location is optional until setup ---------------------------------------------


def test_config_without_location_is_valid_and_not_set_up(tmp_path):
    assert AppConfig().location is None
    cfg = load_config(_write(tmp_path / "config.yaml", "preset: comfort_first\n"))
    assert cfg.location is None
    # A usable house is still described: a schedule and one stand-in window.
    assert [w.id for w in cfg.windows] == ["all"]
    assert cfg.schedule.mon.target_f == 65.0


def test_location_accepts_address_only_or_coordinates_only():
    assert Location(address="1234 Main St, Denver CO").latitude is None
    assert Location(latitude=39.74, longitude=-104.99).address is None


# ---- time zone ----------------------------------------------------------------------


def test_time_zone_is_optional():
    cfg = AppConfig.model_validate({"location": {"address": "Denver CO"}})
    assert cfg.location.timezone is None


@pytest.mark.parametrize(
    "zone", ["Mars/Olympus_Mons", "Mountain Time", "denver", "", "America/Denver ", "../etc/passwd"]
)
def test_unknown_time_zone_is_rejected_with_a_hint(zone):
    with pytest.raises(ValidationError, match="not a known IANA time zone") as excinfo:
        AppConfig.model_validate({"location": {"address": "Denver CO", "timezone": zone}})
    assert "America/Denver" in str(excinfo.value)


@pytest.mark.parametrize("zone", ["America/Denver", "America/Anchorage", "Pacific/Honolulu", "UTC"])
def test_real_time_zones_are_accepted(zone):
    cfg = AppConfig.model_validate({"location": {"address": "x", "timezone": zone}})
    assert cfg.location.timezone == zone


# ---- the dew point gate moved from warnings: to gating: -----------------------------


def test_legacy_dew_point_setting_moves_to_gating(tmp_path):
    legacy = MINIMAL_YAML + "warnings:\n  warn_on_rain: true\n  max_dew_point_f: 62\n"
    cfg = load_config(_write(tmp_path / "config.yaml", legacy))
    assert cfg.gating.max_dew_point_f == 62.0
    # The rest of the warnings section is untouched.
    assert cfg.warnings.warn_on_rain is True


def test_explicit_gating_value_wins_over_the_legacy_one():
    cfg = AppConfig.model_validate(
        {"warnings": {"max_dew_point_f": 62}, "gating": {"max_dew_point_f": 58, "max_aqi": 100}}
    )
    assert cfg.gating.max_dew_point_f == 58.0
    assert cfg.gating.max_aqi == 100.0


def test_legacy_dew_point_keeps_other_gating_settings():
    cfg = AppConfig.model_validate(
        {"warnings": {"max_dew_point_f": 62}, "gating": {"max_aqi": 100, "aqi_provider": "open_meteo"}}
    )
    assert cfg.gating.max_dew_point_f == 62.0
    assert cfg.gating.max_aqi == 100.0
    assert cfg.gating.aqi_provider == "open_meteo"


def test_legacy_dew_point_disabled_stays_disabled():
    cfg = AppConfig.model_validate({"warnings": {"max_dew_point_f": None}})
    assert cfg.gating.max_dew_point_f is None


def test_migrated_config_saves_in_the_new_shape(tmp_path):
    cfg = AppConfig.model_validate({"warnings": {"max_dew_point_f": 62}})
    save_config(tmp_path / "config.yaml", cfg)
    raw = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert raw["gating"]["max_dew_point_f"] == 62.0
    assert "max_dew_point_f" not in raw["warnings"]


# ---- gating -------------------------------------------------------------------------


@pytest.mark.parametrize("max_aqi", [-1, 501])
def test_aqi_limit_must_be_on_the_aqi_scale(max_aqi):
    with pytest.raises(ValidationError):
        GatingConfig(max_aqi=max_aqi)


def test_unknown_aqi_provider_is_rejected():
    with pytest.raises(ValidationError):
        GatingConfig(aqi_provider="weather_channel")


# ---- notifications --------------------------------------------------------------------


def test_legacy_single_service_becomes_a_one_item_list():
    cfg = NotificationConfig.model_validate({"service": "ntfy", "ntfy_topic": "t"})
    assert cfg.services == ["ntfy"]
    assert cfg.service == "ntfy"


def test_services_list_wins_over_legacy_service():
    cfg = NotificationConfig.model_validate({"service": "ntfy", "services": ["email", "web_push"]})
    assert cfg.services == ["email", "web_push"]
    assert cfg.service == "email"


def test_legacy_service_null_falls_back_to_console():
    assert NotificationConfig.model_validate({"service": None}).services == ["console"]


def test_repeated_services_are_listed_once_in_order():
    cfg = NotificationConfig(services=["ntfy", "web_push", "ntfy"])
    assert cfg.services == ["ntfy", "web_push"]


def test_unknown_service_is_rejected():
    with pytest.raises(ValidationError):
        NotificationConfig(services=["carrier_pigeon"])
    with pytest.raises(ValidationError):
        NotificationConfig.model_validate({"service": "carrier_pigeon"})


def test_legacy_service_is_not_written_back(tmp_path):
    cfg = AppConfig.model_validate({"notifications": {"service": "ntfy", "ntfy_topic": "t"}})
    save_config(tmp_path / "config.yaml", cfg)
    raw = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert raw["notifications"]["services"] == ["ntfy"]
    assert "service" not in raw["notifications"]


# ---- saving ---------------------------------------------------------------------------


def _rich_config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "location": {"address": "12 Zoë's Way #4: Denver, CO", "timezone": "America/Denver"},
            "preset": "custom",
            "schedule": {
                "mon": {"target_f": 68.5, "leave_at": "07:30"},
                "fri": {"target_f": 70, "leave_at": "16:05"},
                "sat": {"target_f": 64, "home_all_day": True},
            },
            "comfort_floor": {"min_indoor_f": 61.5},
            "prefs": {"quiet_hours_start": "22:30", "quiet_hours_end": "06:15"},
            "warnings": {"warn_on_rain": True, "bad_wind_sector_deg": [350, 10]},
            "gating": {"max_dew_point_f": 62, "max_aqi": 100, "airnow_api_key": "airnow-key"},
            "indoor_temp": {"source": "sensor_file", "sensor_file_path": "/var/lib/temp.txt"},
            "windows": [
                {"id": "bed", "name": "Bedroom — west", "exposure": "covered", "security": "unsecure"},
                {"id": "bath", "name": "Bath", "exposure": "tiled", "on_bad_wind_sector": True},
            ],
            "notifications": {
                "services": ["web_push", "email"],
                "web_push": {"vapid_public_key": "pub", "vapid_private_key": "priv"},
                "email": {"smtp_host": "smtp.example.com", "from_addr": "bot@example.com",
                          "to_addr": "me@example.com", "password": "p: #1"},
            },
            "web": {"host": "0.0.0.0", "port": 9000, "cors_origins": ["https://app.example.com"]},
        }
    )


def test_save_then_load_round_trips_a_full_config(tmp_path):
    cfg = _rich_config()
    path = tmp_path / "config.yaml"
    save_config(path, cfg)
    assert load_config(path) == cfg


def test_save_then_load_round_trips_defaults_and_unset_location(tmp_path):
    path = tmp_path / "config.yaml"
    save_config(path, AppConfig())
    loaded = load_config(path)
    assert loaded == AppConfig()
    assert loaded.location is None


def test_saved_file_is_plain_yaml_a_person_can_edit(tmp_path):
    path = tmp_path / "config.yaml"
    save_config(path, _rich_config())
    text = path.read_text(encoding="utf-8")
    raw = yaml.safe_load(text)
    # Sections come out in the order the docs describe them, starting with location.
    assert list(raw)[:3] == ["location", "preset", "schedule"]
    assert raw["schedule"]["mon"] == {"target_f": 68.5, "leave_at": "07:30:00", "home_all_day": False}
    assert raw["windows"][0]["exposure"] == "covered"
    assert "Zoë" in text
    assert "!!python" not in text


def test_save_replaces_the_file_without_leaving_temp_files(tmp_path):
    path = tmp_path / "config.yaml"
    save_config(path, AppConfig())
    save_config(path, _rich_config())
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]
    assert load_config(path).web.port == 9000


def test_failed_save_leaves_the_existing_file_intact(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    save_config(path, _rich_config())
    before = path.read_bytes()

    def no_rename(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", no_rename)
    with pytest.raises(OSError, match="disk full"):
        save_config(path, AppConfig())

    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]


_times = st.times().map(lambda t: t.replace(second=0, microsecond=0))
_temps = st.floats(min_value=40, max_value=95).map(lambda f: round(f, 1))
_names = st.text(
    alphabet=st.characters(whitelist_categories=("L", "N", "P", "S", "Zs")), min_size=1, max_size=30
)
_days = st.builds(
    DaySchedule,
    target_f=_temps,
    leave_at=st.none() | _times,
    home_all_day=st.booleans(),
)
_windows = st.lists(
    st.builds(
        Window,
        id=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_0123456789", min_size=1, max_size=12),
        name=_names,
        exposure=st.sampled_from(Exposure),
        security=st.sampled_from(Security),
        on_bad_wind_sector=st.booleans(),
    ),
    max_size=4,
    unique_by=lambda w: w.id,
)
_sectors = st.none() | st.tuples(
    st.integers(0, 359).map(float), st.integers(0, 359).map(float)
)


@settings(max_examples=60, deadline=None)
@given(
    address=_names.filter(lambda s: s.strip()),
    days=st.lists(_days, min_size=7, max_size=7),
    quiet_start=_times,
    quiet_end=_times,
    windows=_windows,
    sector=_sectors,
    max_aqi=st.none() | st.integers(0, 500).map(float),
    topic=st.none() | _names,
)
def test_any_valid_config_survives_save_and_load(
    tmp_path_factory, address, days, quiet_start, quiet_end, windows, sector, max_aqi, topic
):
    cfg = AppConfig(location=Location(address=address))
    for key, day in zip(WEEKDAY_KEYS, days):
        setattr(cfg.schedule, key, day)
    cfg.prefs.quiet_hours_start = quiet_start
    cfg.prefs.quiet_hours_end = quiet_end
    cfg.windows = windows
    cfg.warnings.bad_wind_sector_deg = sector
    cfg.gating.max_aqi = max_aqi
    cfg.notifications.ntfy_topic = topic

    path = tmp_path_factory.mktemp("cfg") / "config.yaml"
    save_config(path, cfg)

    assert load_config(path) == cfg
    assert yaml.safe_load(dump_config(cfg)) == yaml.safe_load(path.read_text(encoding="utf-8"))


# ---- ConfigStore: following the file ------------------------------------------------------


def test_store_loads_from_path(tmp_path):
    store = ConfigStore.from_path(_write(tmp_path / "config.yaml", VALID_YAML))
    assert store.can_persist is True
    assert store.path == tmp_path / "config.yaml"
    assert store.get().location.timezone == "America/New_York"
    assert store.last_error is None


def test_store_picks_up_an_external_edit(tmp_path):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    assert store.get().gating.max_aqi is None

    _edit(path, MINIMAL_YAML + "gating: {max_aqi: 100}\n")

    assert store.get().gating.max_aqi == 100.0


def test_references_handed_out_earlier_see_the_edit(tmp_path):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    held = store.get()

    _edit(path, MINIMAL_YAML + "prefs: {hysteresis_f: 4}\n")
    store.get()

    assert held.prefs.hysteresis_f == 4.0
    assert store.get() is held


def test_store_does_not_reread_an_unchanged_file(tmp_path, monkeypatch):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    reads = []
    real_open = Path.open

    def counting_open(self, *args, **kwargs):
        if self == path:
            reads.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    for _ in range(5):
        store.get()
    assert reads == []


@pytest.mark.parametrize(
    "bad_edit",
    [
        "location: {address: [unclosed\n",
        MINIMAL_YAML + "gating: {max_aqi: 9000}\n",
        "",
        "location: {timezone: America/Denver}\n",
    ],
    ids=["yaml syntax error", "value out of range", "emptied file", "location without address"],
)
def test_bad_edit_keeps_the_last_good_config_and_records_why(tmp_path, bad_edit):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML + "prefs: {hysteresis_f: 3}\n")
    store = ConfigStore.from_path(path)

    _edit(path, bad_edit)
    cfg = store.get()

    assert cfg.prefs.hysteresis_f == 3.0
    assert cfg.location.address == "Denver CO"
    assert store.last_error is not None
    assert "config.yaml" in store.last_error


def test_error_clears_once_the_file_is_fixed(tmp_path):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    _edit(path, "location: {address: [unclosed\n")
    store.get()
    assert store.last_error

    _edit(path, MINIMAL_YAML + "prefs: {hysteresis_f: 5}\n")
    _touch_later(path, seconds=10)

    assert store.get().prefs.hysteresis_f == 5.0
    assert store.last_error is None


def test_deleted_file_keeps_the_last_good_config(tmp_path):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    path.unlink()
    assert store.get().location.address == "Denver CO"


# ---- ConfigStore: update() ----------------------------------------------------------------


def test_update_writes_the_change_and_returns_the_live_config(tmp_path):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    held = store.get()

    returned = store.update(lambda cfg: setattr(cfg.gating, "max_dew_point_f", 62.0))

    assert returned is held
    assert held.gating.max_dew_point_f == 62.0
    assert load_config(path).gating.max_dew_point_f == 62.0
    # Everything that wasn't touched is still there.
    assert load_config(path).location.address == "Denver CO"
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]


def test_update_is_visible_to_a_second_store_on_the_same_file(tmp_path):
    """The web server saves; the daemon (another process) sees it on its next poll."""
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    web, daemon = ConfigStore.from_path(path), ConfigStore.from_path(path)

    web.update(lambda cfg: setattr(cfg.comfort_floor, "min_indoor_f", 63.0))
    _touch_later(path)

    assert daemon.get().comfort_floor.min_indoor_f == 63.0


def test_update_does_not_trigger_a_spurious_reload_of_its_own_write(tmp_path):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    store.update(lambda cfg: setattr(cfg.prefs, "hysteresis_f", 4.0))
    # A change made only in memory would be lost if get() re-read the file now.
    store.update(lambda cfg: setattr(cfg.prefs, "hysteresis_f", 5.0), persist=False)
    assert store.get().prefs.hysteresis_f == 5.0


def test_update_starts_from_what_is_on_disk_now(tmp_path):
    """An edit made by hand just before a save from the app must not be lost."""
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    _edit(path, MINIMAL_YAML + "gating: {max_aqi: 100}\n")

    store.update(lambda cfg: setattr(cfg.prefs, "hysteresis_f", 4.0))

    saved = load_config(path)
    assert saved.gating.max_aqi == 100.0
    assert saved.prefs.hysteresis_f == 4.0


@pytest.mark.parametrize(
    "bad_change",
    [
        lambda cfg: setattr(cfg.gating, "max_aqi", 9000),
        lambda cfg: cfg.windows.append(Window(id="w", name="duplicate")),
        lambda cfg: setattr(cfg.location, "timezone", "Mars/Olympus_Mons"),
        lambda cfg: setattr(cfg.prefs, "hysteresis_f", -1.0),
    ],
    ids=["out of range", "duplicate window", "unknown time zone", "negative hysteresis"],
)
def test_invalid_update_changes_nothing(tmp_path, bad_change):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    before_file = path.read_bytes()
    before_cfg = store.get().model_copy(deep=True)

    with pytest.raises(ValidationError):
        store.update(bad_change)

    assert path.read_bytes() == before_file
    assert store.get() == before_cfg


def test_update_whose_mutate_raises_changes_nothing(tmp_path):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    before_file = path.read_bytes()

    def half_done(cfg: AppConfig) -> None:
        cfg.prefs.hysteresis_f = 9.0
        raise KeyError("unknown preset")

    with pytest.raises(KeyError):
        store.update(half_done)

    assert path.read_bytes() == before_file
    assert store.get().prefs.hysteresis_f == 2.5


def test_update_that_cannot_be_written_is_not_adopted(tmp_path, monkeypatch):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    before_file = path.read_bytes()

    def no_rename(src, dst):
        raise OSError("read-only file system")

    monkeypatch.setattr(os, "replace", no_rename)
    with pytest.raises(OSError):
        store.update(lambda cfg: setattr(cfg.prefs, "hysteresis_f", 4.0))

    assert path.read_bytes() == before_file
    assert store.get().prefs.hysteresis_f == 2.5
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]


def test_update_never_writes_over_an_edit_with_a_mistake_in_it(tmp_path):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    half_done = MINIMAL_YAML + """
notifications: {services: [ntfy], ntfy_topic: an-hour-of-typing}
comfort_floor: {min_indoor_f: 7O}
"""
    _edit(path, half_done)

    with pytest.raises(ConfigFileError, match="comfort_floor.min_indoor_f"):
        store.update(lambda cfg: setattr(cfg.prefs, "hysteresis_f", 4.0))
    assert path.read_text(encoding="utf-8") == half_done
    assert store.get().prefs.hysteresis_f == 2.5

    _edit(path, half_done.replace("7O", "70"), seconds=10)
    store.update(lambda cfg: setattr(cfg.prefs, "hysteresis_f", 4.0))
    saved = load_config(path)
    assert (saved.prefs.hysteresis_f, saved.comfort_floor.min_indoor_f) == (4.0, 70.0)
    assert saved.notifications.ntfy_topic == "an-hour-of-typing"
    assert store.last_error is None


# ---- times and secrets in a hand-edited file ----------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ("7:30", time(7, 30)), ("07:30", time(7, 30)), ("16:30", time(16, 30)),
    ("22:45", time(22, 45)), ("16:30:00", time(16, 30)), ("0:15", time(0, 15)),
    ('"7:30"', time(7, 30)), ('"16:30"', time(16, 30)),
    # What earlier versions wrote back after misreading 22:45.
    ("00:22:45Z", time(0, 22, 45)),
])
def test_times_mean_what_they_look_like_with_or_without_quotes(tmp_path, text, expected):
    path = _write(tmp_path / "config.yaml", f"""
schedule: {{mon: {{leave_at: {text}}}}}
prefs: {{quiet_hours_start: {text}, quiet_hours_end: {text}}}
""")
    cfg = load_config(path)
    assert cfg.schedule.mon.leave_at == expected
    assert (cfg.prefs.quiet_hours_start, cfg.prefs.quiet_hours_end) == (expected, expected)
    assert cfg.prefs.quiet_hours_start.tzinfo is None


@pytest.mark.parametrize("text", ["730", "8", "7.5", "true"])
def test_a_number_is_not_a_time(tmp_path, text):
    path = _write(tmp_path / "config.yaml", f"prefs: {{quiet_hours_start: {text}}}")
    with pytest.raises(ValidationError, match="07:30"):
        load_config(path)


def test_other_numbers_are_read_as_before(tmp_path):
    path = _write(tmp_path / "config.yaml", """
web: {port: 8_765}
prefs: {hysteresis_f: 3, min_tolerable_outdoor_f: -5}
warnings: {bad_wind_sector_deg: [0, 0x5A]}
indoor_temp: {source: ble, ble: {mac: 10:20:30:40:50:51}}
""")
    cfg = load_config(path)
    assert cfg.web.port == 8765
    assert (cfg.prefs.hysteresis_f, cfg.prefs.min_tolerable_outdoor_f) == (3.0, -5.0)
    assert cfg.warnings.bad_wind_sector_deg == (0.0, 90.0)
    assert cfg.indoor_temp.ble.mac == "10:20:30:40:50:51"      # Not a number either.


def test_a_mistake_is_described_without_quoting_the_value(tmp_path):
    path = _write(tmp_path / "config.yaml", MINIMAL_YAML)
    store = ConfigStore.from_path(path)
    _edit(path, MINIMAL_YAML + "\nnotifications: {email: {password: 83920174}, ntfy_topic: 5551234}\n")
    store.get()
    assert "notifications.email.password: Input should be a valid string" in store.last_error
    assert "notifications.ntfy_topic" in store.last_error       # Every mistake, not just the first.
    assert "83920174" not in store.last_error and "5551234" not in store.last_error


# ---- ConfigStore without a file -----------------------------------------------------------


def test_in_memory_store_holds_the_object_it_was_given():
    cfg = AppConfig()
    store = ConfigStore(cfg)
    assert store.get() is cfg
    assert store.can_persist is False
    assert store.path is None


def test_in_memory_store_refuses_to_persist():
    store = ConfigStore(AppConfig())
    with pytest.raises(RuntimeError, match="no config file"):
        store.update(lambda cfg: setattr(cfg.prefs, "hysteresis_f", 4.0))
    assert store.get().prefs.hysteresis_f == 2.5


def test_in_memory_store_can_update_without_persisting():
    store = ConfigStore(AppConfig())
    store.update(lambda cfg: setattr(cfg.prefs, "hysteresis_f", 4.0), persist=False)
    assert store.get().prefs.hysteresis_f == 4.0


def test_in_memory_update_still_validates():
    store = ConfigStore(AppConfig())
    with pytest.raises(ValidationError):
        store.update(lambda cfg: setattr(cfg.gating, "max_aqi", -5), persist=False)
    assert store.get().gating.max_aqi is None


# ---- small models ---------------------------------------------------------------------------


def test_web_push_and_email_sections_have_safe_defaults():
    assert WebPushConfig().vapid_private_key is None
    assert WebPushConfig().vapid_subject.startswith("mailto:")
    email = EmailConfig()
    assert (email.smtp_port, email.starttls) == (587, True)
