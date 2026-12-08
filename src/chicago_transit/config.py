"""Settings and saved places read from the environment and config.toml.

API keys are never logged or echoed.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

from chicago_transit import geo
from chicago_transit.errors import ConfigError

TRAIN_KEY_ENV = "CTA_TRAIN_API_KEY"
BUS_KEY_ENV = "CTA_BUS_API_KEY"
METRA_KEY_ENV = "METRA_API_KEY"
HOME_ENV = "CHICAGO_TRANSIT_HOME"
CONFIG_ENV = "CHICAGO_TRANSIT_CONFIG"
PLACES_ENV = "CHICAGO_TRANSIT_PLACES"

TRAIN_KEY_URL = "https://www.transitchicago.com/developers/traintrackerapply/"
BUS_KEY_URL = "https://www.transitchicago.com/developers/bustracker/"
METRA_KEY_URL = "https://metra.com/developers"


def _env(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def train_key() -> str | None:
    return _env(TRAIN_KEY_ENV)


def bus_key() -> str | None:
    return _env(BUS_KEY_ENV)


def metra_key() -> str | None:
    return _env(METRA_KEY_ENV)


def data_dir() -> Path:
    """Where synced data, caches and the history database live. Not created here."""
    override = _env(HOME_ENV)
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = _env("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = _env("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    current = Path(base) / "chicago-transit"
    legacy = Path(base) / "chitransit"  # pre-2026-12-02 name: keep existing history and synced data
    if not current.exists() and legacy.is_dir():
        return legacy
    return current


def history_db_path() -> Path:
    return data_dir() / "history.sqlite"


def config_path() -> Path:
    """Path to config.toml (override with CHICAGO_TRANSIT_CONFIG). Not created here."""
    override = _env(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = _env("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    else:
        base = _env("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "chicago-transit" / "config.toml"


@dataclass(frozen=True)
class SavedPlace:
    name: str
    address: str | None = None
    lat: float | None = None
    lon: float | None = None
    station: str | None = None
    bus_stops: tuple[str, ...] = ()
    bus_routes: tuple[str, ...] = ()
    lines: tuple[str, ...] = ()
    metra_station: str | None = None
    metra_line: str | None = None
    metra_to: str | None = None
    accessible: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.address:
            out["address"] = self.address
        if self.lat is not None and self.lon is not None:
            out["lat"] = self.lat
            out["lon"] = self.lon
        if self.station:
            out["station"] = self.station
        if self.lines:
            out["lines"] = list(self.lines)
        if self.bus_stops:
            out["bus_stops"] = list(self.bus_stops)
        if self.bus_routes:
            out["bus_routes"] = list(self.bus_routes)
        if self.metra_station:
            out["metra_station"] = self.metra_station
        if self.metra_line:
            out["metra_line"] = self.metra_line
        if self.metra_to:
            out["metra_to"] = self.metra_to
        if self.accessible:
            out["accessible"] = True
        return out


def _as_bool(value: Any, field: str, alias: str) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise ConfigError(f"Place {alias!r}: {field} must be a boolean.")


def _as_str(value: Any, field: str, alias: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ConfigError(f"Place {alias!r}: {field} must be a string.")
    text = str(value).strip()
    return text or None


def _as_str_tuple(value: Any, field: str, alias: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        return (text,) if text else ()
    if not isinstance(value, (list, tuple)):
        raise ConfigError(f"Place {alias!r}: {field} must be a list of strings.")
    out: list[str] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise ConfigError(f"Place {alias!r}: {field} entries must be strings.")
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _parse_place(alias: str, raw: Any) -> SavedPlace:
    if not isinstance(raw, dict):
        raise ConfigError(f"Place {alias!r} must be a table/object.")
    key = alias.strip().lower()
    if not key:
        raise ConfigError("Saved place alias cannot be empty.")
    lat_raw, lon_raw = raw.get("lat"), raw.get("lon")
    lat = lon = None
    if lat_raw is not None or lon_raw is not None:
        if isinstance(lat_raw, bool) or isinstance(lon_raw, bool):
            raise ConfigError(f"Place {key!r}: lat and lon must be numbers.")
        lat, lon = geo.to_float(lat_raw), geo.to_float(lon_raw)
        if lat is None or lon is None or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
            raise ConfigError(f"Place {key!r}: both lat and lon must be valid coordinates.")
    return SavedPlace(
        name=key,
        address=_as_str(raw.get("address"), "address", key),
        lat=lat,
        lon=lon,
        station=_as_str(raw.get("station"), "station", key),
        bus_stops=_as_str_tuple(raw.get("bus_stops"), "bus_stops", key),
        bus_routes=_as_str_tuple(raw.get("bus_routes"), "bus_routes", key),
        lines=_as_str_tuple(raw.get("lines"), "lines", key),
        metra_station=_as_str(raw.get("metra_station"), "metra_station", key),
        metra_line=_as_str(raw.get("metra_line"), "metra_line", key),
        metra_to=_as_str(raw.get("metra_to"), "metra_to", key),
        accessible=_as_bool(raw.get("accessible"), "accessible", key),
    )


def _load_file_places() -> dict[str, SavedPlace]:
    path = config_path()
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Could not read {path}: {exc}") from None
    raw_places = data.get("places")
    if raw_places is None:
        return {}
    if not isinstance(raw_places, dict):
        raise ConfigError(f"In {path}, [places] must be a table of named places.")
    return {p.name: p for alias, entry in raw_places.items() for p in [_parse_place(str(alias), entry)]}


def _load_env_places() -> dict[str, SavedPlace]:
    raw = _env(PLACES_ENV)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{PLACES_ENV} is not valid JSON: {exc.msg}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{PLACES_ENV} must be a JSON object mapping place aliases to definitions.")
    return {p.name: p for alias, entry in data.items() for p in [_parse_place(str(alias), entry)]}


def saved_places() -> dict[str, SavedPlace]:
    """Load saved places from config.toml, overridden/extended by CHICAGO_TRANSIT_PLACES."""
    places = _load_file_places()
    places.update(_load_env_places())
    return places


def get_place(alias: str) -> SavedPlace | None:
    key = alias.strip().lower()
    if not key:
        return None
    return saved_places().get(key)
