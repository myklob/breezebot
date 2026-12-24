"""The annotated example in the repository root has to stay loadable."""

from pathlib import Path

from nightcool.config import load_config
from nightcool.presets import PRESETS, apply_preset
from nightcool.config import AppConfig

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.yaml"


def test_example_config_loads():
    cfg = load_config(EXAMPLE)
    assert cfg.location is not None and cfg.location.address
    assert cfg.preset in PRESETS
    assert [w.id for w in cfg.windows] == ["bedroom", "bath", "office"]
    assert cfg.notifications.services == ["console"]
    # Everything optional is shown switched off.
    assert cfg.gating.max_dew_point_f is None
    assert cfg.gating.max_aqi is None
    assert cfg.warnings.warn_on_rain is False
    assert cfg.warnings.warn_on_gusts is False
    assert cfg.warnings.bad_wind_sector_deg is None


def test_example_config_matches_the_preset_it_names():
    cfg = load_config(EXAMPLE)
    base = AppConfig()
    schedule, floor, prefs = apply_preset(cfg.preset, base.schedule, base.comfort_floor, base.prefs)
    assert cfg.schedule == schedule
    assert cfg.comfort_floor == floor
    assert cfg.prefs.min_tolerable_outdoor_f == prefs.min_tolerable_outdoor_f
