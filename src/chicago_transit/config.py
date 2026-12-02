"""Settings read from the environment. API keys are never logged or echoed."""

from __future__ import annotations

import os
from pathlib import Path

TRAIN_KEY_ENV = "CTA_TRAIN_API_KEY"
BUS_KEY_ENV = "CTA_BUS_API_KEY"
HOME_ENV = "CHICAGO_TRANSIT_HOME"

TRAIN_KEY_URL = "https://www.transitchicago.com/developers/traintrackerapply/"
BUS_KEY_URL = "https://www.transitchicago.com/developers/bustracker/"


def _env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def train_key() -> str | None:
    return _env(TRAIN_KEY_ENV)


def bus_key() -> str | None:
    return _env(BUS_KEY_ENV)


def data_dir() -> Path:
    """Where synced data and the history database live. Not created here."""
    override = _env(HOME_ENV)
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = _env("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = _env("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "chicago-transit"


def history_db_path() -> Path:
    return data_dir() / "history.sqlite"
