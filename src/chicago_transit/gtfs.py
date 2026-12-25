"""Optional static GTFS sync: keyless CTA bus stop search and the 'L' timetable.

The CTA feed is a ~50 MB zip (https://www.transitchicago.com/downloads/sch_data/google_transit.zip,
checked 2026-11-30). `sync()` downloads it, keeps stops.txt, median 'L' run
times and the 'L' timetable (`timetable.py`), and deletes the zip.
"""

from __future__ import annotations

import csv
import io
import json
import statistics
import threading
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from chicago_transit import config, geo, lines, net, stations, timetable, timeutil
from chicago_transit.errors import NotFound, UpstreamError

GTFS_URL = "https://www.transitchicago.com/downloads/sch_data/google_transit.zip"
SERVICE = "CTA GTFS"
KEEP = ("stops.txt",)
RAIL_TIMES_FILE = "rail_times.json"
MAX_MEMBER_BYTES = 64 * 1024 * 1024  # stops.txt is about 1 MB; a bounded read stops a zip bomb
MAX_STOP_TIMES_BYTES = 512 * 1024 * 1024  # CTA stop_times.txt was 368 MB on 2026-12-25; it is streamed


def _csv_rows(zf: zipfile.ZipFile, member: str, max_bytes: int, reader: Callable[..., Any] = csv.DictReader) -> Iterator[Any]:
    """Stream a CSV member, refusing one whose declared size is over the cap (zipfile stops at that size)."""
    if zf.getinfo(member).file_size > max_bytes:
        raise UpstreamError(SERVICE, f"{Path(member).name} in the GTFS zip is too large")
    with zf.open(member) as raw:
        yield from reader(io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline=""))


def _read_rail_trips(
    zf: zipfile.ZipFile, names: dict[str, str]
) -> tuple[dict[str, tuple[str, str]], dict[str, list[timetable.RailStop]]]:
    """'L' trips as {trip_id: (line_code, service_id)} and their stops in order."""
    if "trips.txt" not in names or "stop_times.txt" not in names:
        return {}, {}
    trips: dict[str, tuple[str, str]] = {}
    for r in _csv_rows(zf, names["trips.txt"], MAX_MEMBER_BYTES):
        tid = (r.get("trip_id") or "").strip()
        line_obj = lines.find((r.get("route_id") or "").strip())
        if tid and line_obj is not None:
            trips[tid] = (line_obj.code, (r.get("service_id") or "").strip())
    if not trips:
        return {}, {}

    stop_to_map = {sid: st.map_id for sid, st in stations.index().by_stop_id.items()}
    per_trip: dict[str, list[timetable.RailStop]] = {}
    # Millions of rows, nearly all of them bus: find the trip by position, then build a dict only for 'L' rows.
    rows = _csv_rows(zf, names["stop_times.txt"], MAX_STOP_TIMES_BYTES, csv.reader)
    header = next(rows, [])
    if "trip_id" not in header:
        return trips, {}
    trip_col = header.index("trip_id")
    for row in rows:
        if len(row) <= trip_col or (tid := row[trip_col].strip()) not in trips:
            continue
        r = dict(zip(header, row))
        sid = (r.get("stop_id") or "").strip()
        mid = stop_to_map.get(sid)
        if mid is None:
            continue
        arr = timeutil.parse_gtfs_seconds(r.get("arrival_time"))
        dep = timeutil.parse_gtfs_seconds(r.get("departure_time"))
        arr, dep = (arr if arr is not None else dep), (dep if dep is not None else arr)
        if arr is None or dep is None:
            continue
        try:
            seq = int((r.get("stop_sequence") or "0").strip())
        except ValueError:
            continue
        per_trip.setdefault(tid, []).append(
            timetable.RailStop(seq, mid, sid, arr, dep, (r.get("stop_headsign") or "").strip())
        )
    for stops in per_trip.values():
        stops.sort(key=lambda s: s.seq)
    return trips, per_trip


def _rail_run_times(
    trips: dict[str, tuple[str, str]], per_trip: dict[str, list[timetable.RailStop]]
) -> dict[str, int]:
    """Median inter-station 'L' travel times in seconds, keyed by 'LINE:from_map_id:to_map_id'."""
    samples: dict[str, list[int]] = {}
    for tid, stops in per_trip.items():
        for a, b in zip(stops, stops[1:]):
            delta = b.arr - a.dep
            if a.map_id != b.map_id and 30 <= delta <= 1800:
                samples.setdefault(f"{trips[tid][0]}:{a.map_id}:{b.map_id}", []).append(delta)
    return {k: int(round(statistics.median(vals))) for k, vals in sorted(samples.items())}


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
            rail_trips, rail_stops = _read_rail_trips(zf, names)
            rail_edges = _rail_run_times(rail_trips, rail_stops)
            if rail_edges:
                (target / RAIL_TIMES_FILE).write_text(json.dumps(rail_edges, indent=1), encoding="utf-8")
            calendar, calendar_dates = (
                list(_csv_rows(zf, names[n], MAX_MEMBER_BYTES)) if n in names else []
                for n in ("calendar.txt", "calendar_dates.txt")
            )
            scheduled_trips = timetable.write(rail_trips, rail_stops, calendar, calendar_dates)
    finally:
        zip_path.unlink(missing_ok=True)
    meta = {
        "source": GTFS_URL,
        "last_modified": headers.get("last-modified"),
        "synced_at": timeutil.iso(timeutil.now()),
    }
    (target / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    reset()
    return {
        "path": str(target),
        **meta,
        "bus_stops": len(bus_stops()),
        **({"rail_segments": len(rail_times())} if rail_times() else {}),
        **({"rail_trips": scheduled_trips} if scheduled_trips else {}),
    }


_bus_stops: list[dict[str, Any]] | None = None
_rail_times: dict[str, int] | None = None
_lock = threading.Lock()


def reset() -> None:
    global _bus_stops, _rail_times
    with _lock:
        _bus_stops = None
        _rail_times = None
    timetable.reset()


def rail_times() -> dict[str, int]:
    """Optional median 'L' inter-station run times (seconds) keyed by 'LINE:from_map_id:to_map_id'."""
    global _rail_times
    with _lock:
        if _rail_times is not None:
            return _rail_times
        path = gtfs_dir() / RAIL_TIMES_FILE
        if not path.exists():
            _rail_times = {}
            return _rail_times
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _rail_times = {}
            return _rail_times
        _rail_times = {str(k): int(v) for k, v in raw.items() if isinstance(v, (int, float)) and v > 0} if isinstance(raw, dict) else {}
        return _rail_times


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
