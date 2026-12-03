"""Combined commute snapshot: parallel 'L' arrivals, line status, disruptions, Divvy and optional bus."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from chicago_transit import alerts, bus, config, divvy, geo, gtfs, lines, places, stations, timeutil, train
from chicago_transit.errors import ChicagoTransitError, NotFound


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
            st, stop = places._resolve_pinned_station(saved)
            lat = stop.lat if stop else st.lat
            lon = stop.lon if stop else st.lon
            warnings.append(f"Address lookup failed ({exc}); using pinned station {st.name}.")
            return (
                places.LocatedPlace(
                    lat=lat,
                    lon=lon,
                    label=f"{saved.name} ({st.name})",
                    source="favorite",
                    station=st,
                    stop=stop,
                    saved=saved,
                ),
                warnings,
            )
        raise


def _pick_station(loc: places.LocatedPlace) -> tuple[stations.Station | None, stations.Stop | None, bool]:
    if loc.station is not None:
        pinned = loc.saved is not None and bool(loc.saved.station)
        return loc.station, loc.stop, pinned
    idx = stations.index()
    pool = idx.nearest(loc.lat, loc.lon, limit=200)
    if loc.saved and loc.saved.lines:
        wanted = {lines.get(name).code for name in loc.saved.lines}
        filtered = [(s, d) for s, d in pool if wanted & set(s.lines)]
        if filtered:
            pool = filtered
    if not pool:
        return None, None, False
    return pool[0][0], None, False


def commute_snapshot(
    place: str | None = None,
    *,
    include_divvy: bool = True,
    include_bus: bool = False,
    disruptions_only: bool = True,
    divvy_radius_m: float = 500,
    bus_radius_m: float = 400,
    max_arrivals: int = 8,
) -> dict[str, Any]:
    """One-call commute picture: next 'L' trains, line status, filtered alerts, Divvy, optional bus."""
    loc, warnings = _resolve_snapshot_place(place)
    station, stop, station_pinned = _pick_station(loc)

    target_line_objs: list[lines.Line] = []
    if loc.saved and loc.saved.lines:
        for name in loc.saved.lines:
            line_obj = lines.get(name)
            if line_obj not in target_line_objs:
                target_line_objs.append(line_obj)
    elif station is not None:
        target_line_objs = [lines.get(code) for code in station.lines]

    target_line_names = [line_obj.name for line_obj in target_line_objs]
    target_alert_ids = {aid for line_obj in target_line_objs for aid in line_obj.alert_ids}
    saved_bus_routes = list(loc.saved.bus_routes) if loc.saved and loc.saved.bus_routes else []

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
        res = alerts.route_status(rail_only=True)
        wanted = set(target_line_names)
        return {r["route"]: r["status"] for r in res["routes"] if not wanted or r["route"] in wanted}

    def fetch_alerts() -> tuple[list[dict[str, Any]], int]:
        raw = alerts.fetch_raw(active_only=True)
        bus_route_set = {r.lower() for r in saved_bus_routes}
        matched: list[dict[str, Any]] = []
        for raw_alert in raw:
            svcs = alerts._services(raw_alert)
            hit = False
            if station is not None and alerts.affects_station(raw_alert, station):
                hit = True
            elif target_alert_ids and any(k == "R" and sid in target_alert_ids for k, sid in svcs):
                hit = True
            elif include_bus and bus_route_set and any(k == "B" and sid.lower() in bus_route_set for k, sid in svcs):
                hit = True
            if hit:
                matched.append(alerts.normalize(raw_alert))
        matched.sort(key=lambda a: (-(a["severity"] or 0), a["start"] or ""))
        if disruptions_only:
            shown = [a for a in matched if a["category"] == "disruption"]
            return shown, len(matched) - len(shown)
        return matched, 0

    def fetch_divvy() -> list[dict[str, Any]]:
        return divvy.stations_near(loc.lat, loc.lon, radius_m=divvy_radius_m, limit=5)["stations"]

    def fetch_bus() -> tuple[list[dict[str, Any]] | None, str | None]:
        stop_ids: list[str] = []
        if loc.saved and loc.saved.bus_stops:
            stop_ids = list(loc.saved.bus_stops)
        elif gtfs.available():
            found = gtfs.find_bus_stops(lat=loc.lat, lon=loc.lon, radius_m=bus_radius_m, limit=5)["stops"]
            stop_ids = [s["stop_id"] for s in found]
            if not stop_ids:
                return [], f"No CTA bus stops found within {bus_radius_m:.0f} m."
        else:
            return None, "Bus arrivals unavailable: configure bus_stops for this place or run `chicago-transit sync --gtfs`."
        res = bus.predictions(stop_ids, routes=saved_bus_routes or None, top=8)
        return res["predictions"], None

    futures: dict[str, Future[Any]] = {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        if station is not None:
            futures["trains"] = pool.submit(fetch_trains)
        futures["line_status"] = pool.submit(fetch_line_status)
        futures["alerts"] = pool.submit(fetch_alerts)
        if include_divvy:
            futures["divvy"] = pool.submit(fetch_divvy)
        if include_bus:
            futures["bus"] = pool.submit(fetch_bus)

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
        dist_m = round(geo.distance_m(loc.lat, loc.lon, station.lat, station.lon))
        out["station"] = {
            **station.summary(),
            "distance_m": dist_m,
            **({"pinned": True} if station_pinned else {}),
        }

    if "trains" in futures:
        try:
            tr = futures["trains"].result()
            out["arrivals_as_of"] = tr["as_of"]
            out["arrivals"] = tr["arrivals"]
        except ChicagoTransitError as exc:
            warnings.append(f"Train arrivals unavailable: {exc}")

    if "line_status" in futures:
        try:
            out["line_status"] = futures["line_status"].result()
        except ChicagoTransitError as exc:
            warnings.append(f"Line status unavailable: {exc}")

    if "alerts" in futures:
        try:
            shown_alerts, hidden = futures["alerts"].result()
            out["alerts"] = shown_alerts
            out["notices_hidden"] = hidden
        except ChicagoTransitError as exc:
            warnings.append(f"Alerts unavailable: {exc}")

    if "divvy" in futures:
        try:
            out["divvy"] = futures["divvy"].result()
        except ChicagoTransitError as exc:
            warnings.append(f"Divvy unavailable: {exc}")

    if "bus" in futures:
        try:
            preds, note = futures["bus"].result()
            if preds is not None:
                out["bus_arrivals"] = preds
            if note:
                warnings.append(note)
        except ChicagoTransitError as exc:
            warnings.append(f"Bus arrivals unavailable: {exc}")

    out["warnings"] = warnings
    return out
