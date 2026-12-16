"""Location helpers: resolve LAT,LON, saved places, 'L' stations or addresses; list what is nearby."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from chicago_transit import config, divvy, geo, geocode, gtfs, lines, metra, stations
from chicago_transit.errors import Ambiguous, ChicagoTransitError, NotFound

STATION_LOCATE_MIN_SCORE = 0.8


@dataclass(frozen=True)
class LocatedPlace:
    lat: float
    lon: float
    label: str
    source: Literal["coords", "favorite", "station", "geocode"]
    station: stations.Station | None = None
    stop: stations.Stop | None = None
    saved: config.SavedPlace | None = None


def resolve_pinned_station(
    saved: config.SavedPlace, line: str | None = None
) -> tuple[stations.Station, stations.Stop | None]:
    assert saved.station is not None
    idx = stations.index()
    try:
        return idx.resolve(saved.station, line=line)
    except Ambiguous as exc:
        if line is None and saved.lines:
            wanted = {lines.get(name).code for name in saved.lines}
            matches = [
                idx.by_map_id[c["map_id"]]
                for c in exc.candidates
                if c["map_id"] in idx.by_map_id and wanted & set(idx.by_map_id[c["map_id"]].lines)
            ]
            if len(matches) == 1:
                return matches[0], None
        raise


def list_saved() -> dict[str, Any]:
    entries = config.saved_places()
    trips = config.saved_trips()
    return {
        "count": len(entries),
        "aliases": sorted(entries),
        "places": {name: entries[name].to_dict() for name in sorted(entries)},
        **({"trips": {name: trips[name].to_dict() for name in sorted(trips)}} if trips else {}),
    }


def resolve_location(where: str) -> LocatedPlace:
    """Resolve a location using the cascade: LAT,LON -> saved place -> 'L' station -> Nominatim."""
    text = where.strip()
    if not text:
        raise NotFound("Give a location: LAT,LON, a saved place, an 'L' station, or a street address.")

    # 1. LAT,LON
    if "," in text:
        try:
            lat, lon = geo.parse_latlon(text)
            return LocatedPlace(lat=lat, lon=lon, label=f"{lat:.5f},{lon:.5f}", source="coords")
        except ValueError:
            pass

    # 2. Saved favorite alias
    saved = config.get_place(text)
    if saved is not None:
        pinned_station, pinned_stop = resolve_pinned_station(saved) if saved.station else (None, None)
        if saved.lat is not None and saved.lon is not None:
            lat, lon = saved.lat, saved.lon
            label = f"{saved.name} ({saved.address})" if saved.address else saved.name
        elif saved.address:
            hit = geocode.geocode(saved.address)
            lat, lon, label = hit.lat, hit.lon, f"{saved.name} ({hit.label})"
        elif pinned_station is not None:
            anchor = pinned_stop or pinned_station
            lat, lon, label = anchor.lat, anchor.lon, f"{saved.name} ({pinned_station.name})"
        elif saved.metra_station:
            metra.ensure_static()
            idx_m = metra.index()
            m_route = idx_m.resolve_line(saved.metra_line) if saved.metra_line else None
            m_stop = idx_m.resolve_station(saved.metra_station, m_route)
            lat, lon, label = m_stop.lat, m_stop.lon, f"{saved.name} ({m_stop.name})"
        else:
            raise NotFound(f"Saved place {saved.name!r} has no coordinates, address, or station.")
        return LocatedPlace(lat=lat, lon=lon, label=label, source="favorite", station=pinned_station, stop=pinned_stop, saved=saved)

    # 3. Station ID (4xxxx/3xxxx) or unambiguous 'L' station match
    idx = stations.index()
    if text.isdigit():
        if text in idx.by_map_id:
            st = idx.by_map_id[text]
            return LocatedPlace(lat=st.lat, lon=st.lon, label=st.name, source="station", station=st)
        if text in idx.by_stop_id:
            stop = idx.by_stop_id[text]
            st = idx.by_map_id[stop.map_id]
            return LocatedPlace(lat=stop.lat, lon=stop.lon, label=stop.name, source="station", station=st, stop=stop)
    elif not geocode.looks_like_address(text):
        ranked = idx.search(text, limit=8)
        if ranked and ranked[0][1] >= STATION_LOCATE_MIN_SCORE:
            top_score = ranked[0][1]
            tied = [s for s, score in ranked if score >= top_score - 0.02]
            if len(tied) == 1:
                st = tied[0]
                return LocatedPlace(lat=st.lat, lon=st.lon, label=st.name, source="station", station=st)
            raise Ambiguous(
                f"{text!r} matches {len(tied)} stations; pass a map_id, a street address, or LAT,LON.",
                [s.summary() for s in tied],
            )

    # 4. Geocoder fallback (Nominatim, bounded to Chicagoland + Will County)
    hit = geocode.geocode(text)
    return LocatedPlace(lat=hit.lat, lon=hit.lon, label=hit.label, source="geocode")


def locate(where: str) -> tuple[float, float, str]:
    """Return (lat, lon, label) for LAT,LON, a saved place, an 'L' station, or a street address."""
    loc = resolve_location(where)
    return loc.lat, loc.lon, loc.label


def resolve_station(query: str, line: str | None = None) -> tuple[stations.Station, stations.Stop | None]:
    """Resolve an 'L' station from a favorite alias, station name, map id (4xxxx), or stop id (3xxxx)."""
    saved = config.get_place(query)
    if saved is not None:
        if saved.station:
            return resolve_pinned_station(saved, line=line)
        loc = resolve_location(saved.name)
        idx = stations.index()
        pool = idx.nearest(loc.lat, loc.lon, limit=200)
        if line:
            code = lines.get(line).code
            pool = [(s, d) for s, d in pool if code in s.lines]
        elif saved.lines:
            wanted = {lines.get(name).code for name in saved.lines}
            filtered = [(s, d) for s, d in pool if wanted & set(s.lines)]
            if filtered:
                pool = filtered
        if not pool:
            raise NotFound(f"No 'L' station found near saved place {saved.name!r}.")
        return pool[0][0], None
    return stations.index().resolve(query, line=line)


def nearby(
    lat: float,
    lon: float,
    radius_m: float = 600,
    include_divvy: bool = True,
    include_bus: bool = True,
    limit: int = 5,
    include_metra: bool = True,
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
    if include_metra:
        try:
            out["metra_stations"] = metra.stations_near(lat, lon, radius_m=radius_m, limit=limit)
        except ChicagoTransitError as exc:
            notes.append(f"Metra stations unavailable: {exc}")
    out["notes"] = notes
    return out
