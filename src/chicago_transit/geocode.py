"""Address and place geocoding via OpenStreetMap Nominatim, bounded to Chicagoland.

Uses net.get_json (with the package's compliant User-Agent), enforces Nominatim's 1 req/s
rate limit on live lookups, and persists results in data_dir()/geocode_cache.json for 30 days.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chicago_transit import config, geo, net
from chicago_transit.errors import NotFound, UpstreamError

ENDPOINT = "https://nominatim.openstreetmap.org/search"
SERVICE = "OpenStreetMap Nominatim"

# Chicagoland + Will County (Joliet, Aurora, Waukegan, Lake/DuPage/Cook/Will/Kane/McHenry).
# Nominatim viewbox order: left (min_lon), top (max_lat), right (max_lon), bottom (min_lat).
LAT_MIN, LAT_MAX = 41.2, 42.5
LON_MIN, LON_MAX = -88.6, -87.4
VIEWBOX = f"{LON_MIN},{LAT_MAX},{LON_MAX},{LAT_MIN}"

CACHE_FILE = "geocode_cache.json"
CACHE_TTL = 30 * 86400  # 30 days
CACHE_MAX_ENTRIES = 1000
MIN_INTERVAL = 1.0  # Nominatim usage policy: max 1 request per second

_STREET_NUMBER = re.compile(r"^\d{1,6}[A-Za-z]?\s+\S")
_ORDINAL_START = re.compile(r"^\d+(?:st|nd|rd|th)\b", re.IGNORECASE)
_STREET_SUFFIX = re.compile(
    r"\b(?:st|street|ave|avenue|dr|drive|blvd|boulevard|rd|road|ln|lane|ct|court|"
    r"pkwy|parkway|ter|terrace|way|cir|circle|hwy|highway|trl|trail|pl)\b\.?",
    re.IGNORECASE,
)
_STATE_OR_ZIP = re.compile(r"\b(?:il|illinois)\b|\b\d{5}(?:-\d{4})?\b", re.IGNORECASE)
_INTERSECTION = re.compile(r"[&/]|\band\b", re.IGNORECASE)

_STATE_ABBR = {"illinois": "IL", "indiana": "IN", "wisconsin": "WI"}

_rate_lock = threading.Lock()
_last_request_at = 0.0
_cache_lock = threading.Lock()


@dataclass(frozen=True)
class GeocodeResult:
    lat: float
    lon: float
    label: str
    cached: bool = False


def has_street_number(text: str) -> bool:
    """True when text starts with a street number (excluding ordinal street names like '54th')."""
    s = text.strip()
    return bool(_STREET_NUMBER.match(s)) and not bool(_ORDINAL_START.match(s))


def looks_like_address(text: str) -> bool:
    """True when text looks like a street address or city/state query rather than an 'L' station."""
    s = text.strip()
    if not s:
        return False
    if has_street_number(s):
        return True
    if "," in s:
        return True
    if _STATE_OR_ZIP.search(s):
        return True
    if _STREET_SUFFIX.search(s) and not _INTERSECTION.search(s):
        return True
    return False


def cache_path() -> Path:
    return config.data_dir() / CACHE_FILE


def _norm_key(query: str) -> str:
    return re.sub(r"\s+", " ", query.strip().lower())


def _read_cache(now: float) -> dict[str, dict[str, Any]]:
    path = cache_path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    valid: dict[str, dict[str, Any]] = {}
    for k, entry in raw.items():
        if not isinstance(k, str) or not isinstance(entry, dict):
            continue
        lat = geo.to_float(entry.get("lat"))
        lon = geo.to_float(entry.get("lon"))
        label = entry.get("label")
        cached_at = geo.to_float(entry.get("cached_at"))
        if (
            lat is None
            or lon is None
            or not (-90 <= lat <= 90 and -180 <= lon <= 180)
            or not isinstance(label, str)
            or not label.strip()
            or cached_at is None
            or now - cached_at > CACHE_TTL
        ):
            continue
        valid[k] = {"lat": lat, "lon": lon, "label": label.strip(), "cached_at": cached_at}
    return valid


def _write_cache(entries: dict[str, dict[str, Any]]) -> None:
    if len(entries) > CACHE_MAX_ENTRIES:
        ordered = sorted(entries.items(), key=lambda item: item[1]["cached_at"], reverse=True)
        entries = dict(ordered[:CACHE_MAX_ENTRIES])
    path = cache_path()
    tmp = path.with_suffix(".json.part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(entries, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)


def _format_label(item: dict[str, Any], fallback: str) -> str:
    addr = item.get("address") if isinstance(item.get("address"), dict) else {}
    name = str(item.get("name") or "").strip()
    house = str(addr.get("house_number") or "").strip()
    road = str(addr.get("road") or "").strip()
    city = str(addr.get("city") or addr.get("town") or addr.get("village") or addr.get("municipality") or "").strip()
    state_raw = str(addr.get("state") or "").strip()
    state = _STATE_ABBR.get(state_raw.lower(), state_raw)

    parts: list[str] = []
    if house and road:
        parts.append(f"{house} {road}")
    elif name:
        parts.append(name)
    elif road:
        parts.append(road)

    if parts:
        if city and city.lower() not in parts[0].lower():
            parts.append(city)
        if state:
            parts.append(state)
        return ", ".join(parts)

    display = str(item.get("display_name") or "").strip()
    if display:
        chunks = [c.strip() for c in display.split(",") if c.strip()]
        return ", ".join(chunks[:3]) if len(chunks) > 3 else display
    return fallback


def _wait_rate_limit() -> None:
    global _last_request_at
    with _rate_lock:
        if MIN_INTERVAL > 0 and _last_request_at > 0:
            elapsed = time.monotonic() - _last_request_at
            if elapsed < MIN_INTERVAL:
                time.sleep(MIN_INTERVAL - elapsed)
        _last_request_at = time.monotonic()


def reset_rate_limit() -> None:
    """Reset the in-process rate limiter (for tests)."""
    global _last_request_at
    with _rate_lock:
        _last_request_at = 0.0


def geocode(query: str) -> GeocodeResult:
    """Resolve an address or Chicagoland place name to coordinates + display label."""
    text = query.strip()
    if not text:
        raise NotFound("Give a location, address, station name, or LAT,LON.")
    key = _norm_key(text)
    now = time.time()

    with _cache_lock:
        cached = _read_cache(now).get(key)
        if cached is not None:
            return GeocodeResult(lat=cached["lat"], lon=cached["lon"], label=cached["label"], cached=True)

    _wait_rate_limit()
    params = {
        "q": text,
        "format": "jsonv2",
        "addressdetails": "1",
        "limit": "3",
        "countrycodes": "us",
        "viewbox": VIEWBOX,
        "bounded": "1",
    }
    data = net.get_json(ENDPOINT, params, ttl=0, service=SERVICE)
    if not isinstance(data, list):
        raise UpstreamError(SERVICE, "unexpected response shape")

    hit: tuple[float, float, str] | None = None
    for item in data:
        if not isinstance(item, dict):
            continue
        lat, lon = geo.to_float(item.get("lat")), geo.to_float(item.get("lon"))
        if lat is None or lon is None:
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        hit = (lat, lon, _format_label(item, text))
        break

    if hit is None:
        raise NotFound(f"Could not find {text!r} in Chicagoland. Try a fuller street address, station name, or LAT,LON.")

    lat, lon, label = hit
    with _cache_lock:
        entries = _read_cache(now)
        entries[key] = {"lat": lat, "lon": lon, "label": label, "cached_at": now}
        _write_cache(entries)

    return GeocodeResult(lat=lat, lon=lon, label=label, cached=False)
