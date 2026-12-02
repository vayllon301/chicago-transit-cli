"""CTA Bus Tracker API v3: predictions, vehicle locations, routes, directions and stops.

Docs: https://www.transitchicago.com/developers/bustracker/ (v3.0 guide rev. 2025-04-21,
checked 2026-11-30).
"""

from __future__ import annotations

import re
from typing import Any

from chicago_transit import config, net, timeutil
from chicago_transit.errors import MissingAPIKey, NotFound, UpstreamError
from chicago_transit.geo import to_float, to_int

BASE = "https://www.ctabustracker.com/bustime/api/v3"
SERVICE = "CTA Bus Tracker"
LIVE_TTL = 15.0
STATIC_TTL = 6 * 3600.0
MAX_IDS = 10

# Bus Tracker v3 "dyn" codes (guide p.47): 1/18 canceled, 4 drop-off only, 16/17 must not be shown.
_DYN_CANCELED = {1, 18}
_DYN_DROP_OFF_ONLY = {4}
_DYN_HIDDEN = {16, 17}

# Errors that mean "nothing to show", not a failure.
_EMPTY = ("no arrival times", "no service scheduled", "no data found for parameter")
_ID = re.compile(r"^[A-Za-z0-9]{1,8}$")


def parse_ids(values: list[str] | str | None, what: str) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for chunk in values:
        for part in str(chunk).split(","):
            part = part.strip().lstrip("#")
            if not part:
                continue
            if not _ID.match(part):
                raise NotFound(f"{what} {part!r} is not a valid id (letters and digits only).")
            if part not in out:
                if len(out) >= MAX_IDS:
                    raise NotFound(f"Bus Tracker accepts at most {MAX_IDS} {what}s per request.")
                out.append(part)
    return out


_ids = parse_ids


def _call(fn: str, params: dict[str, Any], ttl: float) -> tuple[dict[str, Any], list[str]]:
    key = config.bus_key()
    if not key:
        raise MissingAPIKey(SERVICE, config.BUS_KEY_ENV, config.BUS_KEY_URL)
    data = net.get_json(f"{BASE}/{fn}", {**params, "key": key, "format": "json"}, ttl=ttl, service=SERVICE)
    body = data.get("bustime-response") if isinstance(data, dict) else None
    if not isinstance(body, dict):
        raise UpstreamError(SERVICE, "unexpected response shape")
    errors = []
    for err in net.as_list(body.get("error")):
        if isinstance(err, dict):
            msg = str(err.get("msg") or "unknown error")
            subject = err.get("stpid") or err.get("rt") or err.get("vid")
            errors.append(net.redact(f"{msg} ({subject})" if subject else msg, key))
        elif err:
            errors.append(net.redact(str(err), key))
    return body, errors


def _check(errors: list[str], has_data: bool) -> list[str]:
    """Raise on real errors when nothing came back; otherwise return them as notes."""
    hard = [e for e in errors if not e.lower().startswith(_EMPTY)]
    if hard and not has_data:
        lowered = hard[0].lower()
        if "invalid api access key" in lowered:
            raise UpstreamError(SERVICE, "the API key was rejected; check CTA_BUS_API_KEY")
        if "transaction limit" in lowered:
            raise UpstreamError(SERVICE, "the key's daily request limit is used up")
        raise UpstreamError(SERVICE, hard[0])
    return errors


def _flag(value: Any) -> bool:
    return value is True or str(value).strip().lower() == "true"


def _load(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if text and text.upper() != "N/A" else None


def predictions(stop_ids: list[str] | str, routes: list[str] | str | None = None, top: int | None = None) -> dict[str, Any]:
    """Arrival predictions at up to 10 bus stops, optionally for given routes."""
    stops = _ids(stop_ids, "stop id")
    if not stops:
        raise NotFound("Give at least one bus stop id.")
    params: dict[str, Any] = {"stpid": ",".join(stops), "tmres": "s"}
    rts = _ids(routes, "route")
    if rts:
        params["rt"] = ",".join(rts)
    if top:
        params["top"] = int(top)
    body, errors = _call("getpredictions", params, LIVE_TTL)
    rows = []
    feed_times = []
    for p in net.as_list(body.get("prd")):
        if not isinstance(p, dict):
            continue
        ts = timeutil.parse_cta(p.get("tmstmp"))
        if ts is not None:
            feed_times.append(ts)
        dyn = to_int(p.get("dyn")) or 0
        if dyn in _DYN_HIDDEN:
            continue
        countdown = str(p.get("prdctdn", "")).strip()
        minutes = 0 if countdown.upper() == "DUE" else to_int(countdown)
        rows.append(
            {
                "route": p.get("rt"),
                "direction": p.get("rtdir"),
                "destination": p.get("des"),
                "stop": p.get("stpnm"),
                "stop_id": p.get("stpid"),
                "vehicle": p.get("vid"),
                "arrival": timeutil.iso_cta(p.get("prdtm")),
                **({"predicted_at": timeutil.iso_cta(p.get("tmstmp"))} if p.get("tmstmp") else {}),
                "minutes": minutes,
                "countdown": countdown or None,
                "kind": "departure" if p.get("typ") == "D" else "arrival",
                "delayed": _flag(p.get("dly")) or countdown.upper() == "DLY",
                "distance_ft": to_int(p.get("dstp")),
                **({"load": _load(p.get("psgld"))} if _load(p.get("psgld")) else {}),
                **({"canceled": True} if dyn in _DYN_CANCELED else {}),
                **({"drop_off_only": True} if dyn in _DYN_DROP_OFF_ONLY else {}),
            }
        )
    notes = _check(errors, bool(rows))
    canceled = sum(1 for r in rows if r.get("canceled"))
    if canceled:
        notes.append(f"{canceled} prediction(s) are canceled; no bus will serve the stop for them.")
    rows.sort(key=lambda r: r["arrival"] or "")
    feed_as_of = timeutil.iso(max(feed_times)) if feed_times else None
    return {
        "stop_ids": stops,
        "routes": rts or None,
        "as_of": timeutil.iso(timeutil.now()),
        "feed_as_of": feed_as_of,
        "predictions": rows,
        "notes": notes,
    }


def vehicles(routes: list[str] | str | None = None, vehicle_ids: list[str] | str | None = None) -> dict[str, Any]:
    """Live GPS positions for all buses on up to 10 routes, or for specific vehicles."""
    rts = _ids(routes, "route")
    vids = _ids(vehicle_ids, "vehicle id")
    if bool(rts) == bool(vids):
        raise NotFound("Give either routes or vehicle ids (not both).")
    params: dict[str, Any] = {"tmres": "s"}
    if rts:
        params["rt"] = ",".join(rts)
    else:
        params["vid"] = ",".join(vids)
    body, errors = _call("getvehicles", params, LIVE_TTL)
    rows = []
    for v in net.as_list(body.get("vehicle")):
        if not isinstance(v, dict):
            continue
        rows.append(
            {
                "vehicle": v.get("vid"),
                "route": v.get("rt"),
                "destination": v.get("des"),
                "lat": to_float(v.get("lat")),
                "lon": to_float(v.get("lon")),
                "heading": to_int(v.get("hdg")),
                "speed_mph": to_int(v.get("spd")),
                "updated": timeutil.iso_cta(v.get("tmstmp")),
                "delayed": _flag(v.get("dly")),
                "pattern_id": v.get("pid"),
                "distance_into_pattern_ft": to_int(v.get("pdist")),
                **({"load": _load(v.get("psgld"))} if _load(v.get("psgld")) else {}),
            }
        )
    notes = _check(errors, bool(rows))
    return {"routes": rts or None, "count": len(rows), "as_of": timeutil.iso(timeutil.now()), "vehicles": rows, "notes": notes}


def routes() -> dict[str, Any]:
    body, errors = _call("getroutes", {}, STATIC_TTL)
    rows = [
        {"route": r.get("rt"), "name": r.get("rtnm"), "color": r.get("rtclr")}
        for r in net.as_list(body.get("routes"))
        if isinstance(r, dict)
    ]
    _check(errors, bool(rows))
    return {"count": len(rows), "routes": rows}


def directions(route: str) -> dict[str, Any]:
    rt = _ids(route, "route")
    if len(rt) != 1:
        raise NotFound("Give exactly one route.")
    body, errors = _call("getdirections", {"rt": rt[0]}, STATIC_TTL)
    names = []
    for d in net.as_list(body.get("directions")):
        if isinstance(d, dict):
            names.append(str(d.get("id") or d.get("dir") or d.get("name") or ""))
        elif d:
            names.append(str(d))
    _check(errors, bool(names))
    return {"route": rt[0], "directions": [n for n in names if n]}


def stops(route: str, direction: str) -> dict[str, Any]:
    rt = _ids(route, "route")
    if len(rt) != 1:
        raise NotFound("Give exactly one route.")
    direction = direction.strip()
    if direction.lower() in {"n", "s", "e", "w"}:
        direction = {"n": "Northbound", "s": "Southbound", "e": "Eastbound", "w": "Westbound"}[direction.lower()]
    elif direction.lower() in {"northbound", "southbound", "eastbound", "westbound"}:
        direction = direction.title()
    body, errors = _call("getstops", {"rt": rt[0], "dir": direction}, STATIC_TTL)
    rows = [
        {
            "stop_id": s.get("stpid"),
            "name": s.get("stpnm"),
            "lat": to_float(s.get("lat")),
            "lon": to_float(s.get("lon")),
            **({"detoured_away": True} if s.get("dtrrem") else {}),
            **({"added_by_detour": True} if s.get("dtradd") else {}),
        }
        for s in net.as_list(body.get("stops"))
        if isinstance(s, dict)
    ]
    _check(errors, bool(rows))
    return {"route": rt[0], "direction": direction, "count": len(rows), "stops": rows}
