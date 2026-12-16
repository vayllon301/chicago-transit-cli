"""Settings and saved places read from the environment and config.toml.

API keys are never logged or echoed.
"""

from __future__ import annotations

import json
import math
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


@dataclass(frozen=True)
class SavedTrip:
    """A named journey from [trips.<name>]. None means "not set": plan_trip's defaults apply."""

    name: str
    origin: str
    destination: str
    prefer: str | None = None
    arrive_by: str | None = None
    depart_at: str | None = None
    accessible: bool | None = None
    metra: bool | None = None
    max_walk_minutes: float | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"from": self.origin, "to": self.destination}
        for key in ("prefer", "arrive_by", "depart_at", "accessible", "metra", "max_walk_minutes"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        return out


_TRIP_FIELDS = frozenset({"from", "to", "prefer", "arrive_by", "depart_at", "accessible", "metra", "max_walk_minutes"})


def _parse_trip(alias: str, raw: Any) -> SavedTrip:
    key = alias.strip().lower()
    if not key or not isinstance(raw, dict):
        raise ConfigError(f"Trip {alias!r} must be a table with from and to.")
    if unknown := sorted(set(raw) - _TRIP_FIELDS):
        raise ConfigError(f"Trip {key!r}: unknown setting {unknown[0]!r}. Use: {', '.join(sorted(_TRIP_FIELDS))}.")
    text: dict[str, str | None] = {}
    for field in ("from", "to", "prefer", "arrive_by", "depart_at"):
        value = raw.get(field)
        if value is not None and not isinstance(value, str):
            raise ConfigError(f"Trip {key!r}: {field} must be a string (quote times, as in \"09:00\").")
        text[field] = (value or "").strip() or None
    if not text["from"] or not text["to"]:
        raise ConfigError(f"Trip {key!r} needs both from and to.")
    if text["arrive_by"] and text["depart_at"]:
        raise ConfigError(f"Trip {key!r}: set arrive_by or depart_at, not both.")
    for field in ("accessible", "metra"):
        if raw.get(field) is not None and not isinstance(raw[field], bool):
            raise ConfigError(f"Trip {key!r}: {field} must be a boolean.")
    walk = raw.get("max_walk_minutes")
    if walk is not None and (isinstance(walk, bool) or not isinstance(walk, (int, float)) or not math.isfinite(walk) or walk <= 0):
        raise ConfigError(f"Trip {key!r}: max_walk_minutes must be a positive number.")
    return SavedTrip(
        key, text["from"], text["to"], prefer=text["prefer"], arrive_by=text["arrive_by"], depart_at=text["depart_at"],
        accessible=raw.get("accessible"), metra=raw.get("metra"), max_walk_minutes=walk,
    )


def parse_config(text: str, source: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Could not read {source}: {exc}") from None


def _read_config_file() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Could not read {path}: {exc}") from None
    return parse_config(text, str(path))


def saved_trips() -> dict[str, SavedTrip]:
    """Named journeys from [trips.<name>] in config.toml."""
    raw = _read_config_file().get("trips")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"In {config_path()}, [trips] must be a table of named trips.")
    return {t.name: t for alias, entry in raw.items() for t in [_parse_trip(str(alias), entry)]}


def _load_file_places() -> dict[str, SavedPlace]:
    raw_places = _read_config_file().get("places")
    if raw_places is None:
        return {}
    if not isinstance(raw_places, dict):
        raise ConfigError(f"In {config_path()}, [places] must be a table of named places.")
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
