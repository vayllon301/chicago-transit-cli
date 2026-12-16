"""CTA Train Tracker: arrivals, live train positions and follow-a-train.

Docs: https://www.transitchicago.com/developers/ttdocs/ (checked 2026-11-30).
"""

from __future__ import annotations

from typing import Any

from chicago_transit import (
    config,
    geo,
    lines,
    net,
    places,
    stations,
    timetable,
    timeutil,
)
from chicago_transit.errors import MissingAPIKey, NotFound, UpstreamError
from chicago_transit.geo import to_float, to_int

BASE = "https://lapi.transitchicago.com/api/1.0"
SERVICE = "CTA Train Tracker"
LIVE_TTL = 15.0

_ERRORS = {
    "101": "the API key was rejected; check CTA_TRAIN_API_KEY",
    "102": "the key's daily request limit is used up (it resets at midnight Chicago time)",
    "501": "no train with that run number is in service",
}


def _call(endpoint: str, params: dict[str, Any], ttl: float = LIVE_TTL) -> dict[str, Any]:
    key = config.train_key()
    if not key:
        raise MissingAPIKey(SERVICE, config.TRAIN_KEY_ENV, config.TRAIN_KEY_URL)
    data = net.get_json(
        f"{BASE}/{endpoint}", {**params, "key": key, "outputType": "JSON"}, ttl=ttl, service=SERVICE
    )
    ctatt = data.get("ctatt") if isinstance(data, dict) else None
    if not isinstance(ctatt, dict):
        raise UpstreamError(SERVICE, "unexpected response shape")
    code = str(ctatt.get("errCd") or "0").strip()
    if code != "0":
        message = _ERRORS.get(code) or net.redact(str(ctatt.get("errNm") or "unknown error"), key)
        raise UpstreamError(SERVICE, message, code=net.redact(code, key))
    return ctatt


def _flag(value: Any) -> bool:
    return str(value).strip() == "1"


def _line_for(rt: Any) -> lines.Line | None:
    return lines.find(str(rt)) if rt is not None else None


def _minutes(arr: Any, prdt: Any) -> int | None:
    """Minutes until arrival as CTA recommends: arrival time minus prediction time."""
    a, p = timeutil.parse_cta(arr), timeutil.parse_cta(prdt)
    if a is None or p is None:
        return None
    return max(0, round((a - p).total_seconds() / 60))


def _position(item: dict[str, Any]) -> dict[str, Any] | None:
    lat, lon = to_float(item.get("lat")), to_float(item.get("lon"))
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None
    return {"lat": lat, "lon": lon, "heading": to_int(item.get("heading"))}


def _status(due: bool, delayed: bool, live: bool, minutes: int | None) -> str:
    if delayed:
        text = "Delayed"
    elif due:
        text = "Due"
    elif minutes is not None:
        text = f"{minutes} min"
    else:
        text = "?"
    return text if live else f"{text} (scheduled)"


def normalize_eta(item: dict[str, Any], index: stations.StationIndex | None = None) -> dict[str, Any]:
    line = _line_for(item.get("rt"))
    live = not _flag(item.get("isSch"))
    due = _flag(item.get("isApp"))
    delayed = _flag(item.get("isDly"))
    minutes = _minutes(item.get("arrT"), item.get("prdt"))
    out: dict[str, Any] = {
        "line": line.name if line else item.get("rt"),
        "run": item.get("rn"),
        "destination": item.get("destNm"),
        "direction": line.direction(item.get("trDr")) if line else None,
        "station": item.get("staNm"),
        "map_id": item.get("staId"),
        "stop_id": item.get("stpId"),
        "platform": item.get("stpDe"),
        "arrival": timeutil.iso_cta(item.get("arrT")),
        **({"predicted_at": timeutil.iso_cta(item.get("prdt"))} if item.get("prdt") else {}),
        "minutes": minutes,
        "status": _status(due, delayed, live, minutes),
        "due": due,
        "live": live,
        "delayed": delayed,
        "schedule_fault": _flag(item.get("isFlt")),
    }
    idx = index or stations.index()
    stop = idx.by_stop_id.get(str(item.get("stpId")))
    if stop and stop.loop_track:
        out["track"] = stop.loop_track
    position = _position(item)
    if position:
        out["position"] = position
    return out


def _notes(etas: list[dict[str, Any]]) -> list[str]:
    notes = []
    scheduled = sum(1 for e in etas if not e["live"])
    if scheduled:
        notes.append(
            f"{scheduled} of {len(etas)} predictions come from the timetable, not a tracked train "
            "(live=false); the train may not exist yet."
        )
    faults = sum(1 for e in etas if e["schedule_fault"])
    if faults:
        notes.append(
            f"{faults} scheduled trip(s) are flagged schedule_fault: the scheduled departure did not happen, "
            "so they may not run."
        )
    delayed = sum(1 for e in etas if e["delayed"])
    if delayed:
        notes.append(f"{delayed} train(s) flagged delayed (not moving between track circuits).")
    return notes


def _timetable_arrivals(
    found: stations.Station, stop: stations.Stop | None, wanted: lines.Line | None, max_results: int | None
) -> dict[str, Any]:
    """Keyless fallback: the synced CTA timetable, in the same shape as live arrivals."""
    now = timeutil.now()
    etas = timetable.arrivals(
        found.map_id, stop_id=stop.stop_id if stop else None, line=wanted.code if wanted else None,
        now=now, limit=int(max_results) if max_results else None,
    )
    notes = [f"Timetable only: these are scheduled times, not tracked trains. Set {config.TRAIN_KEY_ENV} for live arrivals."]
    if not etas:
        notes.append("No departures in the timetable for the next hour.")
    return {
        "station": found.summary(),
        **({"platform": {"stop_id": stop.stop_id, "name": stop.name}} if stop else {}),
        "source": "timetable",
        "as_of": timeutil.iso(now),
        "arrivals": etas,
        "notes": notes,
    }


def arrivals(station: str, line: str | None = None, max_results: int | None = None) -> dict[str, Any]:
    """Upcoming trains at a station (saved place, name, map id 4xxxx or platform stop id 3xxxx)."""
    idx = stations.index()
    found, stop = places.resolve_station(station, line=line)
    params: dict[str, Any] = {"stpid": stop.stop_id} if stop else {"mapid": found.map_id}
    wanted = lines.get(line) if line else None
    if wanted:
        if wanted.code not in found.lines:
            raise NotFound(f"{found.name} is not served by the {wanted.name} Line (it has {', '.join(found.line_names)}).")
        params["rt"] = wanted.code
    if max_results:
        params["max"] = int(max_results)
    if not config.train_key() and timetable.covers(timeutil.now()):
        return _timetable_arrivals(found, stop, wanted, max_results)
    ctatt = _call("ttarrivals.aspx", params)
    etas = [normalize_eta(item, idx) for item in net.as_list(ctatt.get("eta"))]
    etas.sort(key=lambda e: e["arrival"] or "")
    notes = _notes(etas)
    if not etas:
        notes.append("No predictions right now. Service may be suspended or ended for the night; check alerts.")
    return {
        "station": found.summary(),
        **({"platform": {"stop_id": stop.stop_id, "name": stop.name}} if stop else {}),
        "as_of": timeutil.iso_cta(ctatt.get("tmst")),
        "arrivals": etas,
        "notes": notes,
    }


def normalize_train(item: dict[str, Any], line: lines.Line | None, index: stations.StationIndex) -> dict[str, Any]:
    next_stop = index.by_stop_id.get(str(item.get("nextStpId")))
    out: dict[str, Any] = {
        "line": line.name if line else None,
        "run": item.get("rn"),
        "destination": item.get("destNm"),
        "direction": line.direction(item.get("trDr")) if line else None,
        "next_station": item.get("nextStaNm"),
        "next_map_id": item.get("nextStaId"),
        "next_stop_id": item.get("nextStpId"),
        "next_arrival": timeutil.iso_cta(item.get("arrT")),
        "due": _flag(item.get("isApp")),
        "delayed": _flag(item.get("isDly")),
    }
    if next_stop and next_stop.loop_track:
        out["track"] = next_stop.loop_track
    position = _position(item)
    if position:
        out.update(position)
    return out


def positions(
    line_filter: list[str] | str | None = None,
    ttl: float = LIVE_TTL,
    *,
    loop_only: bool = False,
    near: str | None = None,
    radius_m: float = 1000,
) -> dict[str, Any]:
    """Every in-service train on the chosen lines (default all eight), in one request."""
    chosen = lines.parse_many(line_filter)
    ctatt = _call("ttpositions.aspx", {"rt": ",".join(line.positions_id for line in chosen)}, ttl=ttl)
    idx = stations.index()
    trains = []
    for route in net.as_list(ctatt.get("route")):
        if not isinstance(route, dict):
            continue
        line = _line_for(route.get("@name"))
        for item in net.as_list(route.get("train")):
            if isinstance(item, dict):
                trains.append(normalize_train(item, line, idx))
    if loop_only:
        loop_ids = {s.map_id for s in idx.loop_elevated()}
        trains = [
            t for t in trains
            if t.get("next_map_id") in loop_ids
            and (ln := _line_for(t.get("line"))) is not None
            and ln.code in lines.LOOP_LINES
        ]
    if near:
        lat, lon, _ = places.locate(near)
        nearby_trains = []
        for t in trains:
            if t.get("lat") is None or t.get("lon") is None:
                continue
            dist = geo.distance_m(lat, lon, t["lat"], t["lon"])
            if dist <= radius_m:
                nearby_trains.append({**t, "distance_m": round(dist)})
        nearby_trains.sort(key=lambda t: t["distance_m"])
        trains = nearby_trains
    counts: dict[str, int] = {line.name: 0 for line in chosen}
    for t in trains:
        if t["line"] in counts:
            counts[t["line"]] += 1
    return {
        "as_of": timeutil.iso_cta(ctatt.get("tmst")),
        "lines": [line.name for line in chosen],
        "count": len(trains),
        "count_by_line": counts,
        "trains": trains,
        "notes": [
            "Positions come from track-circuit detection, not GPS; they snap to the track.",
        ],
    }


def follow(run: str | int) -> dict[str, Any]:
    """Where one train (by run number) is and its predicted arrivals at upcoming stations."""
    run_text = str(run).strip().lstrip("#")
    if not run_text.isdigit():
        raise NotFound(f"Run numbers are digits, got {run!r}.")
    ctatt = _call("ttfollow.aspx", {"runnumber": run_text})
    idx = stations.index()
    etas = [normalize_eta(item, idx) for item in net.as_list(ctatt.get("eta"))]
    etas.sort(key=lambda e: e["arrival"] or "")
    first = etas[0] if etas else {}
    position = ctatt.get("position") if isinstance(ctatt.get("position"), dict) else {}
    return {
        "run": run_text,
        "line": first.get("line"),
        "destination": first.get("destination"),
        "direction": first.get("direction"),
        "as_of": timeutil.iso_cta(ctatt.get("tmst")),
        "position": _position(position) if position else None,
        "upcoming": [
            {k: e[k] for k in ("station", "map_id", "stop_id", "arrival", "minutes", "status", "due", "live", "delayed")}
            for e in etas
        ],
    }
