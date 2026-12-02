"""Location helpers: turn "41.88,-87.63" or a station name into coordinates; list what is nearby."""

from __future__ import annotations

from typing import Any

from chicago_transit import divvy, geo, gtfs, stations
from chicago_transit.errors import ChicagoTransitError


def locate(where: str) -> tuple[float, float, str]:
    """Return (lat, lon, label) for "LAT,LON" or an 'L' station name or id."""
    text = where.strip()
    if "," in text:
        try:
            lat, lon = geo.parse_latlon(text)
            return lat, lon, f"{lat:.5f},{lon:.5f}"
        except ValueError:
            pass
    station, stop = stations.index().resolve(text)
    if stop:
        return stop.lat, stop.lon, stop.name
    return station.lat, station.lon, station.name


def nearby(
    lat: float,
    lon: float,
    radius_m: float = 600,
    include_divvy: bool = True,
    include_bus: bool = True,
    limit: int = 5,
) -> dict[str, Any]:
    idx = stations.index()
    out: dict[str, Any] = {
        "center": {"lat": lat, "lon": lon},
        "radius_m": radius_m,
        "l_stations": [
            {**s.summary(), "accessible": s.ada, "distance_m": round(d)}
            for s, d in idx.nearest(lat, lon, limit=limit, radius_m=radius_m)
        ],
    }
    notes: list[str] = []
    if not out["l_stations"]:
        closest = idx.nearest(lat, lon, limit=1)
        if closest:
            s, d = closest[0]
            notes.append(f"No 'L' station within {radius_m:.0f} m; the closest is {s.name} at {d:.0f} m.")
    if include_divvy:
        try:
            out["divvy"] = divvy.stations_near(lat, lon, radius_m=radius_m, limit=limit)["stations"]
        except ChicagoTransitError as exc:
            notes.append(f"Divvy unavailable: {exc}")
    if include_bus:
        if gtfs.available():
            out["bus_stops"] = gtfs.find_bus_stops(lat=lat, lon=lon, radius_m=radius_m, limit=limit)["stops"]
        else:
            notes.append("Bus stops omitted: run `chicago-transit sync --gtfs` once to enable bus stop search.")
    out["notes"] = notes
    return out
