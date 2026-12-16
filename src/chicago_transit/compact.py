"""Compact JSON projections used by default on MCP tools (and CLI --compact).

Keys are intentionally short and stable so agents parse reliably while saving tokens.
Every train arrival keeps `live` (and `schedule_fault: true` when set) to preserve the
live-vs-scheduled contract.
"""

from __future__ import annotations

from typing import Any


def _station(st: dict[str, Any], *, dist: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"map_id": st.get("map_id"), "name": st.get("name"), "lines": st.get("lines", [])}
    if dist and st.get("distance_m") is not None:
        out["dist_m"] = st["distance_m"]
    return out


def _with_notes(out: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    if result.get("notes"):
        out["notes"] = result["notes"]
    return out


def _flags(src: dict[str, Any], *keys: str) -> dict[str, bool]:
    return {k: True for k in keys if src.get(k)}


def arrival(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "line": item.get("line"),
        "dest": item.get("destination"),
        "min": item.get("minutes"),
        "live": bool(item.get("live")),
        "delayed": bool(item.get("delayed")),
        **_flags(item, "schedule_fault"),
    }


def train_arrivals(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "station": _station(result["station"]),
        "as_of": result.get("as_of"),
        "arrivals": [arrival(a) for a in result.get("arrivals", [])],
        **({"platform": result["platform"].get("name")} if result.get("platform") else {}),
    }
    return _with_notes(out, result)


def divvy_station(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": item.get("name"),
        "dist_m": item.get("distance_m"),
        "bikes": item.get("classic_bikes", 0),
        "ebikes": item.get("ebikes", 0),
        "docks": item.get("docks", 0),
        **({"scooters": item["scooters"]} if item.get("scooters") else {}),
    }


def divvy_near(result: dict[str, Any]) -> dict[str, Any]:
    return {
        **({"near": result["near"]} if "near" in result else {}),
        "count": result.get("count", 0),
        "stations": [divvy_station(s) for s in result.get("stations", [])],
    }


def alert(item: dict[str, Any], *, include_details: bool = False) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "category": item.get("category"),
        "impact": item.get("impact"),
        "severity": item.get("severity"),
        "headline": item.get("headline"),
        "lines": item.get("lines", []),
        **({"stations": [s["name"] if isinstance(s, dict) else s for s in item["stations"]]} if item.get("stations") else {}),
        **({"bus_routes": item["bus_routes"]} if item.get("bus_routes") else {}),
        **({"details": item["details"]} if include_details and item.get("details") else {}),
    }


def service_alerts(result: dict[str, Any], *, include_details: bool = False) -> dict[str, Any]:
    return {
        "as_of": result.get("as_of"),
        "count": result.get("count", 0),
        "alerts": [alert(a, include_details=include_details) for a in result.get("alerts", [])],
    }


def find_station(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "stations": [
            {
                **_station(s),
                "accessible": bool(s.get("accessible")),
                **({"dist_m": s["distance_m"]} if "distance_m" in s else {}),
                **({"score": s["score"]} if "score" in s else {}),
            }
            for s in result.get("stations", [])
        ]
    }


def train_positions(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "as_of": result.get("as_of"),
        "count": result.get("count", 0),
        "count_by_line": result.get("count_by_line", {}),
        "trains": [
            {
                "line": t.get("line"),
                "run": t.get("run"),
                "dest": t.get("destination"),
                "next": t.get("next_station"),
                "delayed": bool(t.get("delayed")),
                **_flags(t, "due"),
                **({"track": t["track"]} if t.get("track") else {}),
                **({"dist_m": t["distance_m"]} if "distance_m" in t else {}),
            }
            for t in result.get("trains", [])
        ],
    }


def follow_train(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "run": result.get("run"),
        "line": result.get("line"),
        "dest": result.get("destination"),
        "as_of": result.get("as_of"),
        "upcoming": [
            {"station": u.get("station"), "min": u.get("minutes"), "live": bool(u.get("live")), "delayed": bool(u.get("delayed"))}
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
    return _with_notes(out, result)


def line_status(result: dict[str, Any]) -> dict[str, Any]:
    return {"as_of": result.get("as_of"), "status": {r["route"]: r["status"] for r in result.get("routes", [])}}


def bus_prediction(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "route": item.get("route"),
        "dir": item.get("direction"),
        "dest": item.get("destination"),
        "stop": item.get("stop"),
        "min": item.get("minutes"),
        "delayed": bool(item.get("delayed")),
        **_flags(item, "canceled", "drop_off_only"),
    }


def bus_arrivals(result: dict[str, Any]) -> dict[str, Any]:
    return _with_notes(
        {"as_of": result.get("as_of"), "predictions": [bus_prediction(p) for p in result.get("predictions", [])]},
        result,
    )


def bus_vehicles(result: dict[str, Any]) -> dict[str, Any]:
    return _with_notes(
        {
            "as_of": result.get("as_of"),
            "count": result.get("count", 0),
            "vehicles": [
                {
                    "route": v.get("route"), "bus": v.get("vehicle"), "dest": v.get("destination"),
                    "lat": v.get("lat"), "lon": v.get("lon"), "delayed": bool(v.get("delayed")),
                }
                for v in result.get("vehicles", [])
            ],
        },
        result,
    )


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
    return {
        "count": result.get("count", 0),
        "stops": [
            {"id": s.get("stop_id"), "name": s.get("name"), **({"dist_m": s["distance_m"]} if "distance_m" in s else {})}
            for s in result.get("stops", [])
        ],
    }


def nearby(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        **({"near": result["near"]} if "near" in result else {}),
        "l_stations": [{**_station(s), "dist_m": s.get("distance_m")} for s in result.get("l_stations", [])],
    }
    if "divvy" in result:
        out["divvy"] = [divvy_station(d) for d in result["divvy"]]
    if "bus_stops" in result:
        out["bus_stops"] = [{"id": b.get("stop_id"), "name": b.get("name"), "dist_m": b.get("distance_m")} for b in result["bus_stops"]]
    if "metra_stations" in result:
        out["metra_stations"] = [metra_station(s) for s in result["metra_stations"]]
    return _with_notes(out, result)


def _trim_station_and_empty(result: dict[str, Any], *, drop_empty: tuple[str, ...] = ("notes",)) -> dict[str, Any]:
    out = dict(result)
    if isinstance(out.get("station"), dict):
        out["station"] = _station(out["station"])
    for key in drop_empty:
        if not out.get(key):
            out.pop(key, None)
    return out


def ridership_history(result: dict[str, Any]) -> dict[str, Any]:
    return _trim_station_and_empty(result)


def history_summary(result: dict[str, Any]) -> dict[str, Any]:
    return _trim_station_and_empty(result, drop_empty=("outages", "notes"))


def station_headways(result: dict[str, Any]) -> dict[str, Any]:
    return _trim_station_and_empty(result)


def metra_station(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("stop_id"),
        "name": item.get("name"),
        "lines": item.get("lines", []),
        **({"dist_m": item["distance_m"]} if item.get("distance_m") is not None else {}),
    }


def metra_stations(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "stations": [metra_station(s) for s in result.get("stations", [])],
        **({"near": result["near"]} if result.get("near") else {}),
    }
    return _with_notes(out, result)


def metra_departure(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "train": item.get("train"),
        "line": item.get("line"),
        "dest": item.get("destination"),
        "sched": item.get("scheduled"),
        "min": item.get("minutes"),
        "live": bool(item.get("live")),
        "status": item.get("status"),
        **({"delay": item["delay_minutes"]} if item.get("delay_minutes") else {}),
        **_flags(item, "canceled", "skipped", "flag_stop"),
    }


def metra_departures(result: dict[str, Any]) -> dict[str, Any]:
    st = result["station"]
    return _with_notes(
        {
            "station": {"id": st["stop_id"], "name": st["name"], "lines": st["lines"]},
            "as_of": result.get("as_of"),
            "departures": [metra_departure(d) for d in result.get("departures", [])],
        },
        result,
    )


def metra_trains(result: dict[str, Any]) -> dict[str, Any]:
    trains = [
        {
            "train": t.get("train"), "line": t.get("line"), "dest": t.get("destination"),
            "lat": t.get("lat"), "lon": t.get("lon"), "updated": t.get("updated"),
            **({"stop": f"{t.get('stop_status') or 'near'} {t['stop']}"} if t.get("stop") else {}),
        }
        for t in result.get("trains", [])
    ]
    return _with_notes({"as_of": result.get("feed_time"), "trains": trains}, result)


def metra_alerts(result: dict[str, Any], *, include_details: bool = False) -> dict[str, Any]:
    rows = [
        {
            "id": a.get("id"), "effect": a.get("effect"), "headline": a.get("headline"),
            "lines": a.get("lines", []), "stations": a.get("stations", []),
            **({"upcoming": True} if not a.get("active") else {}),
            **({"details": a.get("description"), "url": a.get("url")} if include_details else {}),
        }
        for a in result.get("alerts", [])
    ]
    return _with_notes({"count": len(rows), "alerts": rows}, result)


def commute_snapshot(result: dict[str, Any]) -> dict[str, Any]:
    place_info = result.get("place") or {}
    out: dict[str, Any] = {
        "as_of": result.get("as_of"),
        "place": place_info.get("label") if isinstance(place_info, dict) else place_info,
    }
    if isinstance(result.get("station"), dict):
        out["station"] = _station(result["station"], dist=True)
    if "arrivals" in result:
        out["arrivals"] = [arrival(a) for a in result["arrivals"]]
    for key in ("line_status", "notices_hidden"):
        if key in result:
            out[key] = result[key]
    if "alerts" in result:
        out["alerts"] = [alert(a) for a in result["alerts"]]
    if "divvy" in result:
        out["divvy"] = [divvy_station(d) for d in result["divvy"]]
    if "bus_arrivals" in result:
        out["bus"] = [bus_prediction(p) for p in result["bus_arrivals"]]
    if "metra" in result:
        m = result["metra"]
        m_out: dict[str, Any] = {
            "station": metra_station(m["station"]),
            "source": m.get("source"),
            "departures": [metra_departure(d) for d in m.get("departures", [])],
            **({"to": m["to"]} if m.get("to") else {}),
            **({"alerts": [{"id": a.get("id"), "effect": a.get("effect"), "headline": a.get("headline")} for a in m["alerts"]]} if m.get("alerts") else {}),
        }
        out["metra"] = _with_notes(m_out, m)
    if result.get("warnings"):
        out["warnings"] = result["warnings"]
    return out


def _leave_dep(item: dict[str, Any], mode: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "dest": item.get("destination"),
        "time": item.get("departure") if mode == "metra" else item.get("arrival"),
        "in_min": item.get("departs_in_minutes") if mode == "metra" else item.get("arrives_in_minutes"),
        "leave_at": item.get("leave_at"),
        "leave_in_minutes": item.get("leave_in_minutes"),
        "margin_minutes": item.get("margin_minutes"),
        "live": bool(item.get("live")),
        "delayed": bool(item.get("delayed")),
    }
    if mode == "metra":
        out.update({
            **({"train": item["train"]} if item.get("train") else {}),
            **({"delay_min": item["delay_minutes"]} if item.get("delay_minutes") else {}),
            **_flags(item, "flag_stop"),
        })
    elif mode == "train":
        out.update({k: item[k] for k in ("run", "track") if item.get(k)})
    elif item.get("vehicle"):
        out["bus"] = item["vehicle"]
    return out


def when_to_leave(result: dict[str, Any]) -> dict[str, Any]:
    mode = result.get("mode", "train")
    target = result.get("target") or {}
    if mode == "train":
        t_val: Any = {
            **_station(target.get("station") or {}),
            **({"platform": target["platform"].get("name")} if target.get("platform") else {}),
        }
    elif mode == "metra":
        st = target.get("station") or {}
        t_val = {"id": st.get("stop_id"), "name": st.get("name"), "lines": st.get("lines", [])}
    else:
        t_val = [{"id": s.get("stop_id"), **({"name": s["name"]} if s.get("name") else {})} for s in target.get("stops", [])]

    walk = result.get("walk") or {}
    recs = []
    for g in result.get("recommendations", []):
        grp: dict[str, Any] = (
            {"line": g.get("line"), "direction": g.get("direction")}
            if mode in ("train", "metra")
            else {"route": g.get("route"), "direction": g.get("direction"), "stop_id": g.get("stop_id"), **({"stop": g["stop"]} if g.get("stop") else {})}
        )
        grp["action"] = g.get("action")
        if g.get("confidence") is not None:
            grp["confidence"] = g["confidence"]
        grp["advice"] = g.get("advice")
        if g.get("walk_minutes") is not None:
            grp["walk_min"] = g["walk_minutes"]
        for key in ("recommended", "tight_option"):
            if g.get(key) is not None:
                grp[key] = _leave_dep(g[key], mode)
        if g.get("backup") is not None:
            b = g["backup"]
            grp["backup"] = {
                "time": b.get("departure") if mode == "metra" else b.get("arrival"),
                "in_min": b.get("departs_in_minutes") if mode == "metra" else b.get("arrives_in_minutes"),
                "leave_at": b.get("leave_at"),
                "live": bool(b.get("live")),
                **({"train": b["train"]} if mode == "metra" and b.get("train") else {}),
            }
        if g.get("wait_if_missed_minutes") is not None:
            grp["wait_if_missed_minutes"] = g["wait_if_missed_minutes"]
        recs.append(_with_notes(grp, g))

    out: dict[str, Any] = {
        "mode": mode,
        **({"source": result["source"]} if result.get("source") else {}),
        "as_of": result.get("as_of"),
        "target": t_val,
        **({"walk_min": walk["minutes"]} if walk.get("minutes") is not None else {}),
        "buffer_min": result.get("buffer_minutes"),
        **({"lead_min": result["lead_minutes"]} if result.get("lead_minutes") is not None else {}),
        "recommendations": recs,
        **(
            {
                "alerts": [
                    {
                        "id": a.get("id"), "scope": a.get("scope"), "impact": a.get("impact"), "headline": a.get("headline"),
                        **_flags(a, "elevator"),
                        **({"ttim": True} if a.get("train_tracker_affected") else {}),
                    }
                    for a in result["alerts"]
                ]
            }
            if result.get("alerts")
            else {}
        ),
    }
    return _with_notes(out, result)


def _trip_leg(leg: dict[str, Any]) -> dict[str, Any]:
    mode = leg.get("mode")
    if mode == "walk":
        return {"mode": "walk", "min": leg.get("minutes"), "dist_m": leg.get("distance_m"), **{k: leg[k] for k in ("to", "from") if leg.get(k)}}
    if mode == "transfer":
        where = {"at": leg["station"]} if leg.get("station") else {"from": leg.get("from_station"), "to": leg.get("to_station")}
        return {"mode": "transfer", "walk_min": leg.get("walk_minutes"), "free": bool(leg.get("free")), **where}
    if mode == "metra":
        return {
            "mode": "metra", "line": leg.get("line"), "train": leg.get("train"),
            "from": leg.get("from_station"), "to": leg.get("to_station"), "stops": leg.get("stops"),
            "ride_min": leg.get("ride_minutes"), "board_at": leg.get("board_at"), "arrive_at": leg.get("arrive_at"),
            "live": bool(leg.get("live")),
            **({"delay_min": leg["delay_minutes"]} if leg.get("delay_minutes") else {}),
            **_flags(leg, "flag_stop"),
        }
    return {
        "mode": "train", "line": leg.get("line"), "dir": leg.get("direction"),
        "from": leg.get("from_station"), "to": leg.get("to_station"), "stops": leg.get("stops"),
        "wait_min": leg.get("wait_minutes"), "ride_min": leg.get("ride_minutes"),
        **{k: leg[k] for k in ("board_at", "arrive_at", "next_train_at") if leg.get(k)},
        **({"source": leg["departure_source"]} if leg.get("departure_source") else {}),
        **({"live": bool(leg["live"])} if "live" in leg else {}),
        **_flags(leg, "delayed", "untracked"),
    }


def plan_trip(result: dict[str, Any]) -> dict[str, Any]:
    orig, dest = result.get("origin") or {}, result.get("destination") or {}
    opts = []
    for o in result.get("options", []):
        acc = o.get("accessibility") or {}
        opts.append({
            "total_min": o.get("total_minutes"),
            "transfers": o.get("transfers"),
            "source": o.get("timing_source"),
            "arrive_at": o.get("arrive_at"),
            "summary": o.get("summary"),
            "legs": [_trip_leg(lg) for lg in o.get("legs", [])],
            "accessible": acc.get("all_accessible"),
            **({"accessible_unknown_because": acc["unverified"]} if acc.get("unverified") else {}),
            **({"spare_min": o["spare_minutes"]} if o.get("spare_minutes") is not None else {}),
            **({"leave_at": o["leave_at"], "leave_in_min": o.get("leave_in_minutes")} if o.get("leave_at") is not None else {}),
            **({"accessibility_issues": acc["issues"]} if acc.get("issues") else {}),
            **({"alerts": [{"id": a.get("id"), "impact": a.get("impact"), "headline": a.get("headline")} for a in o["alerts"]]} if o.get("alerts") else {}),
        })
    return _with_notes(
        {
            "as_of": result.get("as_of"),
            "from": orig.get("label") if isinstance(orig, dict) else orig,
            "to": dest.get("label") if isinstance(dest, dict) else dest,
            **{k: result[k] for k in ("trip", "depart_at", "arrive_by") if result.get(k)},
            "count": len(opts),
            "options": opts,
            **_flags(result, "accessible_only"),
        },
        result,
    )
