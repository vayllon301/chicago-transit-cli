"""Compact JSON projections used by default on MCP tools (and CLI --compact).

Keys are intentionally short and stable so agents parse reliably while saving tokens.
Every train arrival keeps `live` (and `schedule_fault: true` when set) to preserve the
live-vs-scheduled contract.
"""

from __future__ import annotations

from typing import Any


def arrival(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "line": item.get("line"),
        "dest": item.get("destination"),
        "min": item.get("minutes"),
        "live": bool(item.get("live")),
        "delayed": bool(item.get("delayed")),
    }
    if item.get("schedule_fault"):
        out["schedule_fault"] = True
    return out


def train_arrivals(result: dict[str, Any]) -> dict[str, Any]:
    st = result["station"]
    out: dict[str, Any] = {
        "station": {"map_id": st["map_id"], "name": st["name"], "lines": st["lines"]},
        "as_of": result.get("as_of"),
        "arrivals": [arrival(a) for a in result.get("arrivals", [])],
    }
    if result.get("platform"):
        out["platform"] = result["platform"].get("name")
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out


def divvy_station(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": item.get("name"),
        "dist_m": item.get("distance_m"),
        "bikes": item.get("classic_bikes", 0),
        "ebikes": item.get("ebikes", 0),
        "docks": item.get("docks", 0),
    }
    if item.get("scooters"):
        out["scooters"] = item["scooters"]
    return out


def divvy_near(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "near" in result:
        out["near"] = result["near"]
    out["count"] = result.get("count", 0)
    out["stations"] = [divvy_station(s) for s in result.get("stations", [])]
    return out


def alert(item: dict[str, Any], *, include_details: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": item.get("id"),
        "category": item.get("category"),
        "impact": item.get("impact"),
        "severity": item.get("severity"),
        "headline": item.get("headline"),
        "lines": item.get("lines", []),
    }
    if item.get("stations"):
        out["stations"] = [s["name"] if isinstance(s, dict) else s for s in item["stations"]]
    if item.get("bus_routes"):
        out["bus_routes"] = item["bus_routes"]
    if include_details and item.get("details"):
        out["details"] = item["details"]
    return out


def service_alerts(result: dict[str, Any], *, include_details: bool = False) -> dict[str, Any]:
    return {
        "as_of": result.get("as_of"),
        "count": result.get("count", 0),
        "alerts": [alert(a, include_details=include_details) for a in result.get("alerts", [])],
    }


def find_station(result: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for s in result.get("stations", []):
        row: dict[str, Any] = {
            "map_id": s.get("map_id"),
            "name": s.get("name"),
            "lines": s.get("lines", []),
            "accessible": bool(s.get("accessible")),
        }
        if "distance_m" in s:
            row["dist_m"] = s["distance_m"]
        if "score" in s:
            row["score"] = s["score"]
        rows.append(row)
    return {"stations": rows}


def train_positions(result: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for t in result.get("trains", []):
        row: dict[str, Any] = {
            "line": t.get("line"),
            "run": t.get("run"),
            "dest": t.get("destination"),
            "next": t.get("next_station"),
            "delayed": bool(t.get("delayed")),
        }
        if t.get("due"):
            row["due"] = True
        if t.get("track"):
            row["track"] = t["track"]
        if "distance_m" in t:
            row["dist_m"] = t["distance_m"]
        rows.append(row)
    return {
        "as_of": result.get("as_of"),
        "count": result.get("count", 0),
        "count_by_line": result.get("count_by_line", {}),
        "trains": rows,
    }


def follow_train(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "run": result.get("run"),
        "line": result.get("line"),
        "dest": result.get("destination"),
        "as_of": result.get("as_of"),
        "upcoming": [
            {
                "station": u.get("station"),
                "min": u.get("minutes"),
                "live": bool(u.get("live")),
                "delayed": bool(u.get("delayed")),
            }
            for u in result.get("upcoming", [])
        ],
    }


def loop_status(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"as_of": result.get("as_of")}
    if "line_status" in result:
        out["line_status"] = result["line_status"]
    if "elevated_loop" in result:
        el = result["elevated_loop"]
        out["elevated_loop"] = {"trains": el["trains"], "by_line": el["by_line"]}
    if "downtown_subway" in result:
        out["downtown_subway"] = result["downtown_subway"]
    station_alerts = {s["name"]: s["alerts"] for s in result.get("stations", []) if s.get("alerts")}
    if station_alerts:
        out["station_alerts"] = station_alerts
    out["alerts"] = [alert(a) for a in result.get("alerts", [])]
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out


def line_status(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "as_of": result.get("as_of"),
        "status": {r["route"]: r["status"] for r in result.get("routes", [])},
    }


def bus_prediction(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "route": item.get("route"),
        "dir": item.get("direction"),
        "dest": item.get("destination"),
        "stop": item.get("stop"),
        "min": item.get("minutes"),
        "delayed": bool(item.get("delayed")),
    }
    if item.get("canceled"):
        out["canceled"] = True
    if item.get("drop_off_only"):
        out["drop_off_only"] = True
    return out


def bus_arrivals(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "as_of": result.get("as_of"),
        "predictions": [bus_prediction(p) for p in result.get("predictions", [])],
    }
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out


def bus_vehicles(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "as_of": result.get("as_of"),
        "count": result.get("count", 0),
        "vehicles": [
            {
                "route": v.get("route"),
                "bus": v.get("vehicle"),
                "dest": v.get("destination"),
                "lat": v.get("lat"),
                "lon": v.get("lon"),
                "delayed": bool(v.get("delayed")),
            }
            for v in result.get("vehicles", [])
        ],
    }
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out


def bus_route_info(result: dict[str, Any]) -> dict[str, Any]:
    if "stops" not in result:
        return result
    return {
        "route": result.get("route"),
        "direction": result.get("direction"),
        "count": result.get("count", 0),
        "stops": [{"id": s.get("stop_id"), "name": s.get("name")} for s in result.get("stops", [])],
    }


def find_bus_stops(result: dict[str, Any]) -> dict[str, Any]:
    stops = []
    for s in result.get("stops", []):
        row: dict[str, Any] = {"id": s.get("stop_id"), "name": s.get("name")}
        if "distance_m" in s:
            row["dist_m"] = s["distance_m"]
        stops.append(row)
    return {"count": result.get("count", 0), "stops": stops}


def nearby(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "near" in result:
        out["near"] = result["near"]
    out["l_stations"] = [
        {
            "map_id": s.get("map_id"),
            "name": s.get("name"),
            "lines": s.get("lines", []),
            "dist_m": s.get("distance_m"),
        }
        for s in result.get("l_stations", [])
    ]
    if "divvy" in result:
        out["divvy"] = [divvy_station(d) for d in result["divvy"]]
    if "bus_stops" in result:
        out["bus_stops"] = [
            {"id": b.get("stop_id"), "name": b.get("name"), "dist_m": b.get("distance_m")}
            for b in result["bus_stops"]
        ]
    if "metra_stations" in result:
        out["metra_stations"] = [metra_station(s) for s in result["metra_stations"]]
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out


def ridership_history(result: dict[str, Any]) -> dict[str, Any]:
    out = dict(result)
    if isinstance(out.get("station"), dict):
        st = out["station"]
        out["station"] = {"map_id": st.get("map_id"), "name": st.get("name"), "lines": st.get("lines", [])}
    if not out.get("notes"):
        out.pop("notes", None)
    return out


def history_summary(result: dict[str, Any]) -> dict[str, Any]:
    out = dict(result)
    if not out.get("outages"):
        out.pop("outages", None)
    if not out.get("notes"):
        out.pop("notes", None)
    return out


def station_headways(result: dict[str, Any]) -> dict[str, Any]:
    out = dict(result)
    if isinstance(out.get("station"), dict):
        st = out["station"]
        out["station"] = {"map_id": st.get("map_id"), "name": st.get("name"), "lines": st.get("lines", [])}
    if not out.get("notes"):
        out.pop("notes", None)
    return out


def commute_snapshot(result: dict[str, Any]) -> dict[str, Any]:
    place_info = result.get("place") or {}
    out: dict[str, Any] = {
        "as_of": result.get("as_of"),
        "place": place_info.get("label") if isinstance(place_info, dict) else place_info,
    }
    st = result.get("station")
    if isinstance(st, dict):
        st_out: dict[str, Any] = {
            "map_id": st.get("map_id"),
            "name": st.get("name"),
            "lines": st.get("lines", []),
        }
        if st.get("distance_m") is not None:
            st_out["dist_m"] = st["distance_m"]
        out["station"] = st_out
    if "arrivals" in result:
        out["arrivals"] = [arrival(a) for a in result["arrivals"]]
    if "line_status" in result:
        out["line_status"] = result["line_status"]
    if "alerts" in result:
        out["alerts"] = [alert(a) for a in result["alerts"]]
    if "notices_hidden" in result:
        out["notices_hidden"] = result["notices_hidden"]
    if "divvy" in result:
        out["divvy"] = [divvy_station(d) for d in result["divvy"]]
    if "bus_arrivals" in result:
        out["bus"] = [bus_prediction(p) for p in result["bus_arrivals"]]
    if result.get("warnings"):
        out["warnings"] = result["warnings"]
    return out


def metra_station(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"id": item.get("stop_id"), "name": item.get("name"), "lines": item.get("lines", [])}
    if item.get("distance_m") is not None:
        out["dist_m"] = item["distance_m"]
    return out


def metra_stations(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"stations": [metra_station(s) for s in result.get("stations", [])]}
    if result.get("near"):
        out["near"] = result["near"]
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out


def metra_departure(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "train": item.get("train"),
        "line": item.get("line"),
        "dest": item.get("destination"),
        "sched": item.get("scheduled"),
        "min": item.get("minutes"),
        "live": bool(item.get("live")),
        "status": item.get("status"),
    }
    if item.get("delay_minutes"):
        out["delay"] = item["delay_minutes"]
    for flag in ("canceled", "skipped", "flag_stop"):
        if item.get(flag):
            out[flag] = True
    return out


def metra_departures(result: dict[str, Any]) -> dict[str, Any]:
    st = result["station"]
    out: dict[str, Any] = {
        "station": {"id": st["stop_id"], "name": st["name"], "lines": st["lines"]},
        "as_of": result.get("as_of"),
        "departures": [metra_departure(d) for d in result.get("departures", [])],
    }
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out


def metra_trains(result: dict[str, Any]) -> dict[str, Any]:
    trains = []
    for t in result.get("trains", []):
        row = {k: t.get(src) for k, src in (("train", "train"), ("line", "line"), ("dest", "destination"),
                                            ("lat", "lat"), ("lon", "lon"), ("updated", "updated"))}
        if t.get("stop"):
            row["stop"] = f"{t.get('stop_status') or 'near'} {t['stop']}"
        trains.append(row)
    out: dict[str, Any] = {"as_of": result.get("feed_time"), "trains": trains}
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out


def metra_alerts(result: dict[str, Any], *, include_details: bool = False) -> dict[str, Any]:
    rows = []
    for a in result.get("alerts", []):
        row = {"id": a.get("id"), "effect": a.get("effect"), "headline": a.get("headline"),
               "lines": a.get("lines", []), "stations": a.get("stations", [])}
        if not a.get("active"):
            row["upcoming"] = True
        if include_details:
            row["details"] = a.get("description")
            row["url"] = a.get("url")
        rows.append(row)
    out: dict[str, Any] = {"count": len(rows), "alerts": rows}
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out
