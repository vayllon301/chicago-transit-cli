"""Combined commute snapshot: parallel 'L' arrivals, Metra, line status, disruptions, Divvy and optional bus."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from chicago_transit import alerts, bus, config, divvy, geo, gtfs, lines, metra, places, stations, timeutil, train
from chicago_transit.errors import ChicagoTransitError, NotFound

_MAX_AUTO_L_DISTANCE_M = 5000.0


def _resolve_snapshot_place(place: str | None) -> tuple[places.LocatedPlace, list[str]]:
    warnings: list[str] = []
    target = (place or "").strip()
    if not target:
        if config.get_place("home") is None:
            raise NotFound(
                "No place given and no 'home' favorite is configured. "
                "Pass a station, address, LAT,LON, or add [places.home] to config.toml."
            )
        target = "home"

    saved = config.get_place(target)
    try:
        return places.resolve_location(target), warnings
    except ChicagoTransitError as exc:
        if saved is not None and saved.station:
            st, stop = places.resolve_pinned_station(saved)
            anchor = stop or st
            warnings.append(f"Address lookup failed ({exc}); using pinned station {st.name}.")
            return (
                places.LocatedPlace(
                    lat=anchor.lat, lon=anchor.lon, label=f"{saved.name} ({st.name})",
                    source="favorite", station=st, stop=stop, saved=saved,
                ),
                warnings,
            )
        raise


def _pick_station(
    loc: places.LocatedPlace, *, allow_far_l: bool = True
) -> tuple[stations.Station | None, stations.Stop | None, bool]:
    if loc.station is not None:
        return loc.station, loc.stop, bool(loc.saved and loc.saved.station)
    pool = stations.index().nearest(loc.lat, loc.lon, limit=200)
    if loc.saved and loc.saved.lines:
        wanted = {lines.get(name).code for name in loc.saved.lines}
        pool = [(s, d) for s, d in pool if wanted & set(s.lines)] or pool
    if not pool or (not allow_far_l and pool[0][1] > _MAX_AUTO_L_DISTANCE_M):
        return None, None, False
    return pool[0][0], None, False


def commute_snapshot(
    place: str | None = None,
    *,
    include_divvy: bool = True,
    include_bus: bool = False,
    include_metra: bool | None = None,
    metra_line: str | None = None,
    metra_to: str | None = None,
    include_accessibility: bool | None = None,
    disruptions_only: bool = True,
    divvy_radius_m: float = 500,
    bus_radius_m: float = 400,
    metra_radius_m: float = 1500,
    max_arrivals: int = 8,
) -> dict[str, Any]:
    """One-call commute picture: next 'L' trains, optional Metra, line status, filtered alerts, Divvy, optional bus."""
    loc, warnings = _resolve_snapshot_place(place)
    want_metra = include_metra if include_metra is not None else bool(loc.saved and loc.saved.metra_station)
    want_accessibility = include_accessibility if include_accessibility is not None else bool(loc.saved and loc.saved.accessible)
    allow_far_l = not (want_metra and loc.station is None and not (loc.saved and loc.saved.lines))
    station, stop, station_pinned = _pick_station(loc, allow_far_l=allow_far_l)

    if loc.saved and loc.saved.lines:
        target_line_objs = list(dict.fromkeys(lines.get(name) for name in loc.saved.lines))
    elif station is not None:
        target_line_objs = [lines.get(code) for code in station.lines]
    else:
        target_line_objs = []

    target_line_names = [lo.name for lo in target_line_objs]
    target_alert_ids = {aid for lo in target_line_objs for aid in lo.alert_ids}
    saved_bus_routes = list(loc.saved.bus_routes) if loc.saved and loc.saved.bus_routes else []
    eff_metra_line = metra_line or (loc.saved.metra_line if loc.saved else None)
    eff_metra_to = metra_to or (loc.saved.metra_to if loc.saved else None)

    def fetch_trains() -> dict[str, Any]:
        assert station is not None
        target_id = stop.stop_id if stop else station.map_id
        if loc.saved and loc.saved.lines:
            if len(target_line_objs) == 1 and target_line_objs[0].code in station.lines:
                return train.arrivals(target_id, line=target_line_objs[0].name, max_results=max_arrivals)
            res = train.arrivals(target_id)
            wanted_names = set(target_line_names)
            res["arrivals"] = [a for a in res["arrivals"] if a["line"] in wanted_names][:max_arrivals]
            return res
        return train.arrivals(target_id, max_results=max_arrivals)

    def fetch_line_status() -> dict[str, str]:
        wanted = set(target_line_names)
        return {r["route"]: r["status"] for r in alerts.route_status(rail_only=True)["routes"] if not wanted or r["route"] in wanted}

    def fetch_alerts() -> tuple[list[dict[str, Any]], int]:
        bus_route_set = {r.lower() for r in saved_bus_routes}
        matched: list[tuple[dict[str, Any], bool]] = []
        for raw_alert in alerts.fetch_raw(active_only=True):
            svcs = alerts.services(raw_alert)
            is_station_hit = station is not None and alerts.affects_station(raw_alert, station)
            hit = (
                is_station_hit
                or (bool(target_alert_ids) and any(k == "R" and sid in target_alert_ids for k, sid in svcs))
                or (include_bus and bool(bus_route_set) and any(k == "B" and sid.lower() in bus_route_set for k, sid in svcs))
            )
            if hit:
                matched.append((alerts.normalize(raw_alert), is_station_hit))
        matched.sort(key=lambda pair: (-(pair[0]["severity"] or 0), pair[0]["start"] or ""))
        if not disruptions_only:
            return [a for a, _ in matched], 0
        shown = [
            a for a, is_st in matched
            if a["category"] == "disruption" or (want_accessibility and is_st and a["category"] == "accessibility")
        ]
        return shown, len(matched) - len(shown)

    def fetch_divvy() -> list[dict[str, Any]]:
        return divvy.stations_near(loc.lat, loc.lon, radius_m=divvy_radius_m, limit=5)["stations"]

    def fetch_bus() -> tuple[list[dict[str, Any]] | None, str | None]:
        if loc.saved and loc.saved.bus_stops:
            stop_ids = list(loc.saved.bus_stops)
        elif gtfs.available():
            found = gtfs.find_bus_stops(lat=loc.lat, lon=loc.lon, radius_m=bus_radius_m, limit=5)["stops"]
            stop_ids = [s["stop_id"] for s in found]
            if not stop_ids:
                return [], f"No CTA bus stops found within {bus_radius_m:.0f} m."
        else:
            return None, "Bus arrivals unavailable: configure bus_stops for this place or run `chicago-transit sync --gtfs`."
        return bus.predictions(stop_ids, routes=saved_bus_routes or None, top=8)["predictions"], None

    def fetch_metra() -> tuple[dict[str, Any] | None, str | None]:
        m_notes = list(metra.ensure_static())
        midx = metra.index()
        route = midx.resolve_line(eff_metra_line) if eff_metra_line else None
        if loc.saved and loc.saved.metra_station:
            m_stop, pinned_m = midx.resolve_station(loc.saved.metra_station, route), True
        else:
            hits = midx.nearest(loc.lat, loc.lon, route=route, radius_m=metra_radius_m, limit=1)
            if not hits:
                return None, f"No Metra station found within {metra_radius_m:.0f} m."
            m_stop, pinned_m = hits[0][0], False

        deps = metra.departures(m_stop.stop_id, line=route, to=eff_metra_to, limit=4, window_minutes=180)
        for n in deps.get("notes") or []:
            if n not in m_notes:
                m_notes.append(n)
        m_alerts: list[dict[str, Any]] = []
        if config.metra_key():
            try:
                m_alerts = metra.alerts(line=route, station=m_stop.stop_id).get("alerts") or []
            except ChicagoTransitError as exc:
                m_notes.append(f"Metra alerts unavailable: {exc}")
        return (
            {
                "station": {
                    **m_stop.summary(),
                    "distance_m": round(geo.distance_m(loc.lat, loc.lon, m_stop.lat, m_stop.lon)),
                    **({"pinned": True} if pinned_m else {}),
                },
                "source": "live" if deps.get("feed_time") else "timetable",
                "as_of": deps["as_of"],
                **({"feed_time": deps["feed_time"]} if deps.get("feed_time") else {}),
                **({"to": eff_metra_to} if eff_metra_to else {}),
                "departures": deps["departures"],
                "alerts": m_alerts,
                "notes": m_notes,
            },
            None,
        )

    futures: dict[str, Future[Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        if station is not None:
            futures["trains"] = pool.submit(fetch_trains)
        if station is not None or target_line_names:
            futures["line_status"] = pool.submit(fetch_line_status)
        if station is not None or target_alert_ids or (include_bus and saved_bus_routes):
            futures["alerts"] = pool.submit(fetch_alerts)
        if include_divvy:
            futures["divvy"] = pool.submit(fetch_divvy)
        if include_bus:
            futures["bus"] = pool.submit(fetch_bus)
        if want_metra:
            futures["metra"] = pool.submit(fetch_metra)

    out: dict[str, Any] = {
        "as_of": timeutil.iso(timeutil.now()),
        "place": {
            "query": (place or "home").strip() or "home",
            "label": loc.label,
            "source": loc.source,
            "lat": round(loc.lat, 6),
            "lon": round(loc.lon, 6),
            **({"alias": loc.saved.name} if loc.saved else {}),
        },
    }
    if station is not None:
        out["station"] = {
            **station.summary(),
            "accessible": station.ada,
            "distance_m": round(geo.distance_m(loc.lat, loc.lon, station.lat, station.lon)),
            **({"pinned": True} if station_pinned else {}),
        }

    def collect(key: str, label: str) -> tuple[bool, Any]:
        if key not in futures:
            return False, None
        try:
            return True, futures[key].result()
        except ChicagoTransitError as exc:
            warnings.append(f"{label} unavailable: {exc}")
            return False, None

    ok, tr = collect("trains", "Train arrivals")
    if ok:
        out["arrivals_as_of"], out["arrivals"] = tr["as_of"], tr["arrivals"]
    ok, ls = collect("line_status", "Line status")
    if ok:
        out["line_status"] = ls
    ok, al = collect("alerts", "Alerts")
    if ok:
        out["alerts"], out["notices_hidden"] = al
    ok, dv = collect("divvy", "Divvy")
    if ok:
        out["divvy"] = dv
    for key, out_key, label in (("bus", "bus_arrivals", "Bus arrivals"), ("metra", "metra", "Metra")):
        ok, res = collect(key, label)
        if ok:
            val, note = res
            if val is not None:
                out[out_key] = val
            if note:
                warnings.append(note)

    out["warnings"] = warnings
    return out
