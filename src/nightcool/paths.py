"""Where a per-user install keeps its files.

The CLI works in the current directory (config.yaml, state.json), which is
what you want on a Pi or a server. The desktop app has no "current
directory" worth using, so it keeps everything in the platform's per-user
data folder instead. `BREEZEBOT_HOME` overrides either.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


APP_DIR_NAME = "BreezeBot"
CONFIG_NAME = "config.yaml"
STATE_NAME = "state.json"


def user_data_dir() -> Path:
    """The per-user data directory for the desktop app (not created)."""
    override = os.environ.get("BREEZEBOT_HOME")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_DIR_NAME.lower()


def default_config_path() -> Path:
    """CLI default: `$BREEZEBOT_HOME/config.yaml` if set, else ./config.yaml."""
    home = os.environ.get("BREEZEBOT_HOME")
    return (Path(home).expanduser() / CONFIG_NAME) if home else Path(CONFIG_NAME)


def default_state_path() -> Path:
    """CLI default: `$BREEZEBOT_HOME/state.json` if set, else ./state.json."""
    home = os.environ.get("BREEZEBOT_HOME")
    return (Path(home).expanduser() / STATE_NAME) if home else Path(STATE_NAME)
