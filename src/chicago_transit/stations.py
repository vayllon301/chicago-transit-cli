"""'L' station index: lookup by id, fuzzy name search, nearest stations and Loop geography.

The list of stops comes from the City of Chicago Data Portal dataset "CTA - System Information -
List of 'L' Stops" (8pix-ypme). A snapshot ships with the package; `chicago-transit sync stations`
stores a fresh copy in the data directory, which then takes precedence.
"""

from __future__ import annotations

import difflib
import json
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from chicago_transit import config, geo, lines, net
from chicago_transit.errors import Ambiguous, NotFound

PORTAL_URL = "https://data.cityofchicago.org/resource/8pix-ypme.json"
FILE_NAME = "l_stops.json"

_LOOP_TRACK = re.compile(r"\((Inner|Outer) Loop\)", re.IGNORECASE)
TRACK_SENSE = {
    "Inner Loop": "clockwise",
    "Outer Loop": "counterclockwise",
}
"""Derived from the CTA stop list: Inner Loop platforms face north on Wells, east on Lake,
south on Wabash and west on Van Buren (clockwise); Outer Loop platforms face the other way."""

_STOPWORDS = frozenset(
    {
        "and", "at", "the", "of", "station", "stop", "stn", "l", "el", "line", "lines", "cta", "train",
        "st", "street", "ave", "avenue", "blvd", "rd", "road", "dr", "drive", "pkwy", "parkway",
    }
)

ALIASES: dict[str, tuple[str, str | None]] = {
    "library": ("Harold Washington Library-State/Van Buren", None),
    "hw library": ("Harold Washington Library-State/Van Buren", None),
    "harold washington library": ("Harold Washington Library-State/Van Buren", None),
    "state van buren": ("Harold Washington Library-State/Van Buren", None),
    "thompson center": ("Clark/Lake", None),
    "merch mart": ("Merchandise Mart", None),
    "the mart": ("Merchandise Mart", None),
    "mccormick place": ("Cermak-McCormick Place", None),
    "chinatown": ("Cermak-Chinatown", None),
    "midway airport": ("Midway", None),
    "ohare airport": ("O'Hare", None),
    "uic": ("UIC-Halsted", None),
    "wrigley field": ("Addison", "Red"),
    "wrigley": ("Addison", "Red"),
    "guaranteed rate field": ("Sox-35th", None),
    "rate field": ("Sox-35th", None),
}
"""Common names for stations: (station name in the CTA list, line that disambiguates it)."""


def normalize_tokens(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("'", "").replace("’", "").replace("&", " and ")
    return [t for t in re.split(r"[^a-z0-9]+", text) if t and t not in _STOPWORDS]


@dataclass(frozen=True)
class Stop:
    stop_id: str
    map_id: str
    name: str
    direction: str
    lines: tuple[str, ...]
    ada: bool
    lat: float
    lon: float

    @property
    def loop_track(self) -> str | None:
        match = _LOOP_TRACK.search(self.name)
        return f"{match.group(1).title()} Loop" if match else None


@dataclass
class Station:
    map_id: str
    name: str
    descriptive_name: str
    stops: list[Stop] = field(default_factory=list)

    @property
    def lines(self) -> tuple[str, ...]:
        present = {code for stop in self.stops for code in stop.lines}
        return tuple(line.code for line in lines.LINES if line.code in present)

    @property
    def line_names(self) -> list[str]:
        return [lines.get(code).name for code in self.lines]

    @property
    def ada(self) -> bool:
        return bool(self.stops) and all(stop.ada for stop in self.stops)

    @property
    def lat(self) -> float:
        return sum(s.lat for s in self.stops) / len(self.stops)

    @property
    def lon(self) -> float:
        return sum(s.lon for s in self.stops) / len(self.stops)

    @property
    def on_loop_elevated(self) -> bool:
        return any(stop.loop_track for stop in self.stops)

    def summary(self) -> dict[str, Any]:
        return {
            "map_id": self.map_id,
            "name": self.name,
            "descriptive_name": self.descriptive_name,
            "lines": self.line_names,
        }

    def to_dict(self, with_stops: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            **self.summary(),
            "accessible": self.ada,
            "lat": round(self.lat, 6),
            "lon": round(self.lon, 6),
            "loop_elevated": self.on_loop_elevated,
        }
        if with_stops:
            out["platforms"] = [
                {
                    "stop_id": s.stop_id,
                    "name": s.name,
                    "direction": s.direction,
                    "lines": [lines.get(c).name for c in s.lines],
                    "accessible": s.ada,
                    **({"track": s.loop_track, "sense": TRACK_SENSE[s.loop_track]} if s.loop_track else {}),
                }
                for s in self.stops
            ]
        return out


def rows_from_portal(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Trim Data Portal rows to what the index needs."""
    rows = []
    for item in raw:
        location = item.get("location") or {}
        lat = geo.to_float(location.get("latitude"))
        lon = geo.to_float(location.get("longitude"))
        stop_id = str(item.get("stop_id", "")).strip()
        map_id = str(item.get("map_id", "")).strip()
        if not stop_id or not map_id or lat is None or lon is None:
            continue
        codes = [line.code for line in lines.LINES if _truthy(item.get(line.portal_column))]
        if _truthy(item.get("pexp")) and "P" not in codes:
            codes.append("P")
        rows.append(
            {
                "stop_id": stop_id,
                "map_id": map_id,
                "stop_name": item.get("stop_name", ""),
                "station_name": item.get("station_name", ""),
                "station_descriptive_name": item.get("station_descriptive_name", ""),
                "direction_id": item.get("direction_id", ""),
                "ada": _truthy(item.get("ada")),
                "lines": codes,
                "lat": lat,
                "lon": lon,
            }
        )
    rows.sort(key=lambda r: (r["map_id"], r["stop_id"]))
    return rows


def _token_match(token: str, vocabulary: set[str]) -> float:
    if token in vocabulary:
        return 1.0
    best = 0.0
    for word in vocabulary:
        if len(token) >= 3 and word.startswith(token):
            best = max(best, 0.9)
        elif len(token) >= 4 and len(word) >= 4:
            ratio = difflib.SequenceMatcher(None, token, word).ratio()
            if ratio >= 0.8:
                best = max(best, 0.85 * ratio)
    return best


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "1", "y", "yes"}


class StationIndex:
    def __init__(self, rows: list[dict[str, Any]], source: str = "bundled"):
        self.source = source
        self.by_map_id: dict[str, Station] = {}
        self.by_stop_id: dict[str, Stop] = {}
        for row in rows:
            stop = Stop(
                stop_id=str(row["stop_id"]),
                map_id=str(row["map_id"]),
                name=row.get("stop_name", ""),
                direction=row.get("direction_id", ""),
                lines=tuple(row.get("lines", [])),
                ada=bool(row.get("ada")),
                lat=float(row["lat"]),
                lon=float(row["lon"]),
            )
            station = self.by_map_id.get(stop.map_id)
            if station is None:
                station = Station(stop.map_id, row.get("station_name", ""), row.get("station_descriptive_name", ""))
                self.by_map_id[stop.map_id] = station
            station.stops.append(stop)
            self.by_stop_id[stop.stop_id] = stop
        self._tokens = {
            mid: (normalize_tokens(s.name), normalize_tokens(s.descriptive_name))
            for mid, s in self.by_map_id.items()
        }

    @property
    def stations(self) -> list[Station]:
        return list(self.by_map_id.values())

    # -- search -----------------------------------------------------------------------------

    def search(self, query: str, line: str | None = None, limit: int = 5) -> list[tuple[Station, float]]:
        """Rank stations for a free-text query. Scores run from 0 to 1."""
        wanted = lines.get(line) if line else None
        tokens = normalize_tokens(query)
        hinted: list[lines.Line] = []
        if wanted is None:
            rest = []
            for tok in tokens:
                hint = lines.find(tok) if tok in lines.LINE_WORDS else None
                if hint:
                    hinted.append(hint)
                else:
                    rest.append(tok)
            if rest and hinted:
                tokens = rest
            else:
                hinted = []
        joined = " ".join(tokens)
        filters = [wanted] if wanted else hinted
        alias = ALIASES.get(joined)
        if alias:
            tokens = normalize_tokens(alias[0])
            joined = " ".join(tokens)
            if alias[1] and not filters:
                filters = [lines.get(alias[1])]
        if not tokens:
            return []
        results = []
        for station in self.by_map_id.values():
            if filters and not any(f.code in station.lines for f in filters):
                continue
            score = self._score(station, tokens, joined)
            if score > 0:
                results.append((station, round(score, 3)))
        results.sort(key=lambda item: (-item[1], item[0].name, item[0].map_id))
        return results[:limit]

    def _score(self, station: Station, tokens: list[str], joined: str) -> float:
        name_tokens, desc_tokens = self._tokens[station.map_id]
        if joined == " ".join(name_tokens):
            return 1.0
        vocabulary = set(name_tokens) | set(desc_tokens)
        matched = 0.0
        for tok in tokens:
            matched += _token_match(tok, vocabulary)
        coverage = matched / len(tokens)
        if coverage >= 0.5:
            covered = sum(1 for nt in name_tokens if any(_token_match(t, {nt}) > 0 for t in tokens))
            name_cov = covered / len(name_tokens) if name_tokens else 0.0
            return min(0.95, 0.75 * coverage + 0.2 * name_cov)
        ratio = difflib.SequenceMatcher(None, joined, " ".join(name_tokens)).ratio()
        return 0.6 * ratio if ratio >= 0.75 else 0.0

    def resolve(self, query: str, line: str | None = None) -> tuple[Station, Stop | None]:
        """Turn a name, map id (4xxxx) or stop id (3xxxx) into one station.

        Raises NotFound, or Ambiguous with candidates when several stations fit equally well.
        """
        text = str(query).strip()
        if text.isdigit():
            if text in self.by_map_id:
                return self.by_map_id[text], None
            if text in self.by_stop_id:
                stop = self.by_stop_id[text]
                return self.by_map_id[stop.map_id], stop
            raise NotFound(f"No 'L' station or platform has id {text}.")
        ranked = self.search(text, line=line, limit=8)
        if not ranked or ranked[0][1] < 0.5:
            hint = ", ".join(s.name for s, _ in ranked[:3])
            raise NotFound(
                f"No 'L' station matches {text!r}." + (f" Closest: {hint}." if hint else "")
            )
        top_score = ranked[0][1]
        tied = [s for s, score in ranked if score >= top_score - 0.02]
        if len(tied) > 1:
            raise Ambiguous(
                f"{text!r} matches {len(tied)} stations; pass a map_id or a line.",
                [s.summary() for s in tied],
            )
        return ranked[0][0], None

    def nearest(self, lat: float, lon: float, limit: int = 5, radius_m: float | None = None) -> list[tuple[Station, float]]:
        scored = [(s, geo.distance_m(lat, lon, s.lat, s.lon)) for s in self.by_map_id.values()]
        if radius_m is not None:
            scored = [item for item in scored if item[1] <= radius_m]
        scored.sort(key=lambda item: item[1])
        return scored[:limit]

    # -- Loop geography -----------------------------------------------------------------------

    def loop_elevated(self) -> list[Station]:
        return [s for s in self.by_map_id.values() if s.on_loop_elevated]

    def downtown_subway(self) -> list[Station]:
        """Red and Blue Line stations inside the box drawn by the Loop elevated stations."""
        loop = self.loop_elevated()
        if not loop:
            return []
        lat_min = min(s.lat for s in loop) - 0.0025
        lat_max = max(s.lat for s in loop) + 0.0025
        lon_min = min(s.lon for s in loop) - 0.0025
        lon_max = max(s.lon for s in loop) + 0.0025
        out = []
        for station in self.by_map_id.values():
            if not (set(station.lines) & lines.SUBWAY_LINES):
                continue
            if lat_min <= station.lat <= lat_max and lon_min <= station.lon <= lon_max:
                out.append(station)
        return out


_index: StationIndex | None = None
_index_lock = threading.Lock()


def synced_path() -> Path:
    return config.data_dir() / FILE_NAME


def load_rows() -> tuple[list[dict[str, Any]], str]:
    path = synced_path()
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8")), f"synced ({path})"
        except (OSError, json.JSONDecodeError):
            pass
    text = resources.files("chicago_transit.data").joinpath(FILE_NAME).read_text(encoding="utf-8")
    return json.loads(text), "bundled"


def index() -> StationIndex:
    global _index
    with _index_lock:
        if _index is None:
            rows, source = load_rows()
            _index = StationIndex(rows, source)
        return _index


def reset_index() -> None:
    global _index
    with _index_lock:
        _index = None


def fetch_portal_rows() -> list[dict[str, Any]]:
    raw = net.get_json(PORTAL_URL, {"$limit": 5000}, service="Chicago Data Portal")
    if not isinstance(raw, list):
        raise NotFound("The Data Portal returned no 'L' stops.")
    rows = rows_from_portal(raw)
    if len(rows) < 100:
        raise NotFound(f"The Data Portal returned only {len(rows)} 'L' stops; keeping the current list.")
    return rows


def sync() -> dict[str, Any]:
    """Download the current 'L' stop list into the data directory."""
    rows = fetch_portal_rows()
    path = synced_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    reset_index()
    idx = index()
    return {"path": str(path), "stops": len(rows), "stations": len(idx.by_map_id)}
