"""Optional static GTFS sync, used to search CTA bus stops by name or location without a key.

The CTA feed is a ~50 MB zip (https://www.transitchicago.com/downloads/sch_data/google_transit.zip,
checked 2026-11-30). `sync()` downloads it once, keeps only stops.txt, and deletes the zip.
"""

from __future__ import annotations

import csv
import json
import threading
import zipfile
from pathlib import Path
from typing import Any

from chicago_transit import config, geo, net, stations, timeutil
from chicago_transit.errors import NotFound, UpstreamError

GTFS_URL = "https://www.transitchicago.com/downloads/sch_data/google_transit.zip"
SERVICE = "CTA GTFS"
KEEP = ("stops.txt",)
MAX_MEMBER_BYTES = 64 * 1024 * 1024  # stops.txt is about 1 MB; a bounded read stops a zip bomb


def gtfs_dir() -> Path:
    return config.data_dir() / "gtfs"


def sync() -> dict[str, Any]:
    target = gtfs_dir()
    zip_path = config.data_dir() / "google_transit.zip"
    headers = net.download(GTFS_URL, zip_path, service=SERVICE)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = {Path(n).name: n for n in zf.namelist()}
            missing = [n for n in KEEP if n not in names]
            if missing:
                raise NotFound(f"The GTFS zip has no {', '.join(missing)}.")
            target.mkdir(parents=True, exist_ok=True)
            for name in KEEP:
                with zf.open(names[name]) as member:
                    data = member.read(MAX_MEMBER_BYTES + 1)
                if len(data) > MAX_MEMBER_BYTES:
                    raise UpstreamError(SERVICE, f"{name} in the GTFS zip is too large")
                (target / name).write_bytes(data)
    finally:
        zip_path.unlink(missing_ok=True)
    meta = {
        "source": GTFS_URL,
        "last_modified": headers.get("last-modified"),
        "synced_at": timeutil.iso(timeutil.now()),
    }
    (target / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    reset()
    return {"path": str(target), **meta, "bus_stops": len(bus_stops())}


_bus_stops: list[dict[str, Any]] | None = None
_lock = threading.Lock()


def reset() -> None:
    global _bus_stops
    with _lock:
        _bus_stops = None


def available() -> bool:
    return (gtfs_dir() / "stops.txt").exists()


def bus_stops() -> list[dict[str, Any]]:
    """Bus stops (GTFS stop_id below 30000) from the synced feed."""
    global _bus_stops
    with _lock:
        if _bus_stops is not None:
            return _bus_stops
        path = gtfs_dir() / "stops.txt"
        if not path.exists():
            raise NotFound("Bus stop search needs the CTA GTFS feed. Run `chicago-transit sync --gtfs` once (about 50 MB).")
        rows = []
        with path.open(encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                sid = (r.get("stop_id") or "").strip()
                if not sid.isdigit() or int(sid) >= 30000:
                    continue
                if (r.get("location_type") or "0").strip() not in ("", "0"):
                    continue
                lat, lon = geo.to_float(r.get("stop_lat")), geo.to_float(r.get("stop_lon"))
                if lat is None or lon is None:
                    continue
                name = (r.get("stop_name") or "").strip()
                rows.append(
                    {
                        "stop_id": sid,
                        "name": name,
                        "description": (r.get("stop_desc") or "").strip() or None,
                        "lat": lat,
                        "lon": lon,
                        "accessible": (r.get("wheelchair_boarding") or "").strip() == "1",
                        "_tokens": frozenset(stations.normalize_tokens(name)),
                    }
                )
        _bus_stops = rows
        return rows


def _public(row: dict[str, Any], **extra: Any) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if not k.startswith("_") and v is not None}
    out.update(extra)
    return out


def find_bus_stops(
    query: str | None = None, lat: float | None = None, lon: float | None = None, radius_m: float = 400, limit: int = 10
) -> dict[str, Any]:
    stops = bus_stops()
    if query:
        tokens = set(stations.normalize_tokens(query))
        if not tokens:
            raise NotFound("Give a stop name such as 'Michigan & Washington'.")
        scored = []
        for s in stops:
            hit = len(tokens & s["_tokens"])
            if hit:
                score = hit / len(tokens) - 0.01 * len(s["_tokens"] - tokens)
                scored.append((score, s))
        if lat is not None and lon is not None:
            scored = [(sc, s) for sc, s in scored if geo.distance_m(lat, lon, s["lat"], s["lon"]) <= radius_m]
        full = [(sc, s) for sc, s in scored if tokens <= s["_tokens"]]
        if full:
            scored = full
        scored.sort(key=lambda item: (-item[0], item[1]["name"]))
        rows = [_public(s, score=round(sc, 3)) for sc, s in scored[:limit]]
    elif lat is not None and lon is not None:
        near = sorted(((geo.distance_m(lat, lon, s["lat"], s["lon"]), s) for s in stops), key=lambda item: item[0])
        rows = [_public(s, distance_m=round(d)) for d, s in near if d <= radius_m][:limit]
    else:
        raise NotFound("Give a stop name or a location.")
    return {"count": len(rows), "stops": rows, "notes": ["Pass stop_id to bus arrivals. Stops are per direction."]}
