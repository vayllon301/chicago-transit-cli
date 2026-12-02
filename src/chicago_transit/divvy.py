"""Divvy bike share station availability from the public GBFS 2.3 feed. No key needed.

Feed index: https://gbfs.lyft.com/gbfs/2.3/chi/gbfs.json (checked 2026-11-30).
"""

from __future__ import annotations

from typing import Any

from chicago_transit import geo, net, timeutil
from chicago_transit.errors import UpstreamError

BASE = "https://gbfs.lyft.com/gbfs/2.3/chi/en"
SERVICE = "Divvy GBFS"


def _feed(name: str, ttl: float) -> list[dict[str, Any]]:
    data = net.get_json(f"{BASE}/{name}.json", ttl=ttl, service=SERVICE)
    stations = (data.get("data") or {}).get("stations") if isinstance(data, dict) else None
    if not isinstance(stations, list):
        raise UpstreamError(SERVICE, f"unexpected {name} shape")
    return [s for s in stations if isinstance(s, dict)]


def stations_near(lat: float, lon: float, radius_m: float = 500, limit: int = 10) -> dict[str, Any]:
    info = _feed("station_information", ttl=3600)
    status = {s.get("station_id"): s for s in _feed("station_status", ttl=30)}
    rows = []
    for st in info:
        slat, slon = geo.to_float(st.get("lat")), geo.to_float(st.get("lon"))
        if slat is None or slon is None:
            continue
        dist = geo.distance_m(lat, lon, slat, slon)
        if dist > radius_m:
            continue
        live = status.get(st.get("station_id")) or {}
        bikes = geo.to_int(live.get("num_bikes_available")) or 0
        ebikes = geo.to_int(live.get("num_ebikes_available")) or 0
        reported = geo.to_int(live.get("last_reported"))
        rows.append(
            {
                "name": st.get("name"),
                "station_id": st.get("short_name") or st.get("station_id"),
                "distance_m": round(dist),
                "classic_bikes": max(0, bikes - ebikes),
                "ebikes": ebikes,
                "scooters": geo.to_int(live.get("num_scooters_available")) or 0,
                "docks": geo.to_int(live.get("num_docks_available")) or 0,
                "capacity": geo.to_int(st.get("capacity")),
                "renting": str(live.get("is_renting", "")) in {"1", "True", "true"},
                "returning": str(live.get("is_returning", "")) in {"1", "True", "true"},
                "last_reported": timeutil.iso(timeutil.from_unix(reported)) if reported else None,
                "lat": slat,
                "lon": slon,
            }
        )
    rows.sort(key=lambda r: r["distance_m"])
    return {
        "center": {"lat": lat, "lon": lon},
        "radius_m": radius_m,
        "count": len(rows[:limit]),
        "stations": rows[:limit],
    }
