"""Door-to-door Chicago rail trip planner (CTA 'L' and Metra).

Combines the CTA 'L' rail network topology (with optional synced GTFS median run times),
Metra's static schedule, live CTA Train Tracker / Metra GTFS-Realtime departures when API keys
are set, walking estimates, and per-route disruption, station closure, and elevator accessibility
checks into ranked door-to-door itineraries.
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from chicago_transit import (
    alerts,
    config,
    geo,
    geocode,
    gtfs,
    leave,
    lines,
    metra,
    places,
    rail_graph,
    stations,
    timetable,
    timeutil,
    train,
)
from chicago_transit.errors import Ambiguous, ChicagoTransitError, NotFound

_METRA_TRANSFER_BUFFER_MIN = 3.0
_CTA_TRANSFER_FRICTION_MIN = 2.0
_MAX_L_TRANSFERS = 2
_DEFAULT_MAX_WALK_MIN = 20.0
_MAX_METRA_WALK_M = 2500.0  # applies only when the caller sets no walking limit
_TRANSFER_PENALTY_MIN = 1.5  # an extra transfer has to save at least this much to rank first

PREFERENCES = ("earliest", "fewest-transfers", "least-walking")

_LIVE_HORIZON = timedelta(minutes=45)  # live predictions say nothing about trips that start later
_TRACKED_HORIZON = timedelta(minutes=15)  # Train Tracker should already list trains this close
_ELEVATOR_HORIZON = timedelta(hours=3)  # today's elevator status is not evidence for a later trip


@dataclass
class _Endpoint:
    query: str
    label: str
    lat: float
    lon: float
    source: str
    l_station: stations.Station | None = None
    metra_stop: metra.Stop | None = None
    saved: config.SavedPlace | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "label": self.label,
            "source": self.source,
            "lat": round(self.lat, 6),
            "lon": round(self.lon, 6),
        }


@dataclass
class _AlertContext:
    closed_l_ids: set[str]
    elevator_outages: dict[str, list[dict[str, Any]]]
    station_disruptions: dict[str, list[dict[str, Any]]]
    line_disruptions: dict[str, list[dict[str, Any]]]
    elevators_unknown: str | None = None  # why outages could not be checked


@dataclass(frozen=True)
class _Clock:
    """When the rider asks, when the trip may start, and which timing data applies to it."""

    now_utc: datetime
    ref_utc: datetime
    live: bool
    timetable: bool
    planned: bool  # depart_at or arrive_by was given
    strict: bool = False  # arrive_by: keep the platform buffer and allow a full headway of waiting

    @property
    def ref_local(self) -> datetime:
        return self.ref_utc.astimezone(timeutil.CHICAGO)


def _walk_minutes(distance_m: float, speed_mps: float) -> float:
    if distance_m <= 15.0:
        return 0.0
    return round(math.ceil(((distance_m * leave.WALK_DETOUR_FACTOR) / speed_mps) / 6.0) / 10.0, 1)


def _append_unique(notes: list[str], items: list[str] | str) -> None:
    for msg in ([items] if isinstance(items, str) else items):
        if msg not in notes:
            notes.append(msg)


def _leg_minutes(lg: dict[str, Any]) -> float:
    mode = lg["mode"]
    if mode == "walk":
        return float(lg["minutes"])
    if mode == "transfer":
        return float(lg.get("walk_minutes") or 0.0)
    return float(lg.get("wait_minutes") or 0.0) + float(lg["ride_minutes"])


def _walk_leg(
    direction: str, name: str, stop_id: str, distance_m: float, minutes: float, *, id_key: str
) -> dict[str, Any]:
    return {"mode": "walk", id_key: stop_id, direction: name, "distance_m": round(distance_m), "minutes": minutes}


def _leave_for(dep_utc: datetime, ref_utc: datetime, walk_min: float, buffer_min: float) -> tuple[datetime, float]:
    """(when to leave, minutes waiting at the station) to board at dep_utc with the buffer to spare."""
    leave_utc = max(ref_utc, dep_utc - timedelta(seconds=math.ceil((walk_min + buffer_min) * 60.0)))
    wait_s = (dep_utc - leave_utc).total_seconds() - walk_min * 60.0
    return leave_utc, round(max(0.0, wait_s / 60.0), 1)


def _local_iso(dt: datetime) -> str:
    return dt.astimezone(timeutil.CHICAGO).isoformat(timespec="seconds")


def _utc(iso: str) -> datetime:
    return datetime.fromisoformat(iso).astimezone(timezone.utc)


# -- endpoint & alert loading -----------------------------------------------------------------


def _try_metra_match(text: str, *, allow_download: bool, notes: list[str]) -> metra.Stop | None:
    if allow_download:
        try:
            _append_unique(notes, metra.ensure_static())
        except ChicagoTransitError:
            return None
    if not metra.available():
        return None
    try:
        matches = metra.index().match_stations(text)
    except ChicagoTransitError:
        return None
    return matches[0] if len(matches) == 1 else None


def _resolve_endpoint(query: str, *, include_metra: bool, notes: list[str]) -> _Endpoint:
    text = (query or "").strip()
    if not text:
        raise NotFound("Give a location: saved place, station, street address, or LAT,LON.")

    # Saved places can pin both an 'L' station and a Metra station.
    saved = config.get_place(text)
    if saved is not None:
        loc = places.resolve_location(text)
        m_stop: metra.Stop | None = None
        if include_metra and saved.metra_station:
            try:
                _append_unique(notes, metra.ensure_static())
                midx = metra.index()
                m_route = midx.resolve_line(saved.metra_line) if saved.metra_line else None
                m_stop = midx.resolve_station(saved.metra_station, m_route)
            except ChicagoTransitError as exc:
                notes.append(f"Saved Metra station for {saved.name!r} unavailable: {exc}")
        return _Endpoint(text, loc.label, loc.lat, loc.lon, "favorite", l_station=loc.station, metra_stop=m_stop, saved=saved)

    # Explicit downtown Metra terminal aliases take priority over street/geocoder lookup.
    if include_metra and metra.is_terminal_alias(text):
        m_stop = _try_metra_match(text, allow_download=True, notes=notes)
        if m_stop is not None:
            return _Endpoint(text, f"{m_stop.name} (Metra)", m_stop.lat, m_stop.lon, "metra_station", metra_stop=m_stop)

    # Exact 'L' station names without a house number (e.g. "King Drive", "South Boulevard") beat
    # street-suffix address heuristics; otherwise check already-synced Metra names before geocoding.
    if not text.isdigit() and "," not in text:
        idx = stations.index()
        has_street_num = geocode.has_street_number(text)
        is_addr = geocode.looks_like_address(text)
        if not has_street_num:
            ranked = idx.search(text, limit=8)
            min_score = 1.0 if is_addr else places.STATION_LOCATE_MIN_SCORE
            if ranked and ranked[0][1] >= min_score:
                tied = [s for s, sc in ranked if sc >= ranked[0][1] - 0.02]
                if len(tied) == 1:
                    st = tied[0]
                    return _Endpoint(text, st.name, st.lat, st.lon, "station", l_station=st)
                if not is_addr and "metra" not in text.lower():
                    # Several 'L' stations share the name: list them rather than pick a Metra namesake.
                    raise Ambiguous(
                        f"{text!r} matches {len(tied)} 'L' stations; pass a map_id, a street address, or LAT,LON.",
                        [s.summary() for s in tied],
                    )
        if not is_addr and include_metra:
            m_stop = _try_metra_match(text, allow_download=False, notes=notes)
            if m_stop is not None:
                return _Endpoint(text, f"{m_stop.name} (Metra)", m_stop.lat, m_stop.lon, "metra_station", metra_stop=m_stop)

    # Standard cascade (LAT,LON -> 'L' station id/name / Ambiguous -> Nominatim), with Metra fallback.
    try:
        loc = places.resolve_location(text)
        return _Endpoint(text, loc.label, loc.lat, loc.lon, loc.source, l_station=loc.station, saved=loc.saved)
    except ChicagoTransitError:
        if include_metra and not geocode.looks_like_address(text):
            m_stop = _try_metra_match(text, allow_download=True, notes=notes)
            if m_stop is not None:
                return _Endpoint(text, f"{m_stop.name} (Metra)", m_stop.lat, m_stop.lon, "metra_station", metra_stop=m_stop)
        raise


def _in_effect(alert: dict[str, Any], when: datetime) -> bool:
    """Whether a normalized alert's window includes `when`. Missing or unreadable bounds stay open."""

    def bound(value: str | None) -> datetime | None:
        try:
            return timeutil.resolve_now(datetime.fromisoformat(value)) if value else None
        except ValueError:
            return None

    start, end = bound(alert.get("start")), bound(alert.get("end"))
    if end is not None and (end.hour, end.minute) == (0, 0):
        end += timedelta(days=1)  # CTA gives date-only ends; the alert runs through that day
    return (start is None or start <= when) and (end is None or alert.get("open_ended") or when <= end)


def _load_cta_alerts(
    idx: stations.StationIndex, include_alerts: bool, notes: list[str], *, planned: bool, now_utc: datetime, trip_dt: datetime
) -> _AlertContext:
    ctx = _AlertContext(set(), {}, {}, {})
    if not include_alerts:
        ctx.elevators_unknown = "Alerts were not checked, so elevator outages are unknown."
        return ctx
    if trip_dt.astimezone(timezone.utc) - now_utc > _ELEVATOR_HORIZON:
        ctx.elevators_unknown = "Elevator status can change before this trip; check again before leaving."
    try:
        raw_alerts = alerts.fetch_raw(active_only=not planned)
    except ChicagoTransitError as exc:
        notes.append(f"CTA alerts unavailable, so closures, delays and elevator outages were not checked: {exc}")
        ctx.elevators_unknown = "CTA alerts are unavailable, so elevator outages are unknown."
        return ctx

    for raw in raw_alerts:
        norm = alerts.normalize(raw)
        if planned and not _in_effect(norm, trip_dt):
            continue
        svcs = alerts.services(raw)
        impact_low = str(raw.get("Impact") or "").lower()
        is_elev = alerts.is_elevator(raw)
        is_closure = "station closure" in impact_low or "station closed" in impact_low

        if norm["category"] == "disruption":
            for kind, sid in svcs:
                if kind == "R" and (line_obj := lines.find(sid)) is not None:
                    ctx.line_disruptions.setdefault(line_obj.code, []).append(norm)

        explicit_t = {sid for kind, sid in svcs if kind == "T"}
        named_mid = None if explicit_t else alerts.headline_station(raw, svcs)
        affected_mids = explicit_t | ({named_mid} if named_mid is not None else set())
        for mid in affected_mids:
            if mid not in idx.by_map_id:
                continue
            if is_elev:
                ctx.elevator_outages.setdefault(mid, []).append(norm)
            if is_closure or alerts.is_station_closure_headline(raw, mid):
                ctx.closed_l_ids.add(mid)
                ctx.station_disruptions.setdefault(mid, []).append(norm)
            elif norm["category"] == "disruption":
                ctx.station_disruptions.setdefault(mid, []).append(norm)
    return ctx


# -- CTA 'L' routing --------------------------------------------------------------------------


def _candidate_l_stations(
    ep: _Endpoint,
    idx: stations.StationIndex,
    max_walk_m: float,
    blocked: set[str],
    *,
    hard_limit: bool,
    want_accessible: bool,
    role: str,
    notes: list[str],
) -> list[tuple[stations.Station, float]]:
    """Stations to board or leave at, each within max_walk_m. Only a saved place's own pinned station
    may be farther, and only when the caller set no limit (hard_limit=False)."""
    pool = [(s, d) for s, d in idx.nearest(ep.lat, ep.lon, limit=30, radius_m=max_walk_m) if s.map_id not in blocked]
    st = ep.l_station
    if st is not None:
        walk_m = 0.0 if ep.source == "station" else geo.distance_m(ep.lat, ep.lon, st.lat, st.lon)
        if st.map_id in blocked:
            why = "not currently accessible (non-ADA, closed or elevator outage)" if want_accessible else "closed"
            kind = "accessible" if want_accessible else "open"
            if not pool:
                notes.append(f"{role.title()} station {st.name} is {why} and no {kind} 'L' station is within {max_walk_m:.0f} m.")
                return []
            notes.append(f"{role.title()} station {st.name} is {why}; routing via nearby {kind} station(s) instead.")
            return pool[:3]
        if hard_limit and walk_m > max_walk_m:
            notes.append(f"Saved station {st.name} is farther than the walking limit; looking for a closer one.")
        else:
            chosen = [(st, walk_m)]
            seen_lines = set(st.lines)
            for alt, d in idx.nearest(st.lat, st.lon, limit=8, radius_m=350.0):
                alt_walk = d if ep.source == "station" else geo.distance_m(ep.lat, ep.lon, alt.lat, alt.lon)
                if alt.map_id != st.map_id and alt.map_id not in blocked and alt_walk <= max_walk_m and set(alt.lines) - seen_lines:
                    chosen.append((alt, alt_walk))
                    seen_lines.update(alt.lines)
                    if len(chosen) >= 3:
                        break
            return chosen

    if not pool:
        return []
    chosen = [pool[0]]
    seen_lines = set(pool[0][0].lines)
    for s, d in pool[1:]:
        if len(chosen) >= 4:
            break
        if set(s.lines) - seen_lines:
            chosen.append((s, d))
            seen_lines.update(s.lines)
    return chosen


def _inspect_candidate_path(
    state: tuple[str, str | None, int],
    prev: dict[tuple[str, str | None, int], tuple[tuple[str, str | None, int] | None, tuple[str, Any]]],
    final_map_id: str,
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    """Return (line_seq, transfer_ids, is_simple_path) without revisiting stations or re-boarding a line."""
    line_seq: list[str] = []
    xfers: list[str] = []
    visited: list[str] = []
    cur: tuple[str, str | None, int] | None = state
    while cur is not None:
        parent, (kind, payload) = prev[cur]
        if kind == "board_ride":
            edge = payload[0]
            line_seq.append(edge.line_code)
            visited.extend((edge.dst, edge.src))
        elif kind == "ride":
            visited.append(payload.dst)
        elif kind == "xfer_ride":
            u, _, _, edge = payload
            line_seq.append(edge.line_code)
            xfers.append(u)
            visited.append(edge.dst)
        elif kind == "walk_xfer":
            xfers.append(f"{payload[0]}>{payload[1]}")
        cur = parent
    line_seq.reverse()
    xfers.reverse()
    visited.reverse()
    reboard = any(
        line_seq[i] in line_seq[:i] and not (i > 0 and line_seq[i] == "G" and line_seq[i - 1] == "G")
        for i in range(len(line_seq))
    )
    is_simple = len(visited) == len(set(visited)) and final_map_id not in visited[:-1] and not reboard
    return tuple(line_seq), tuple(xfers), is_simple


def _dijkstra_l(
    origins: list[tuple[stations.Station, float]],
    dests: dict[str, tuple[stations.Station, float]],
    adj: dict[str, list[rail_graph.RailEdge]],
    walk_xfers: dict[str, list[tuple[str, float, str, bool]]],
    blocked_transfers: set[str],
    speed_mps: float,
    *,
    penalized_routes: set[tuple[tuple[str, ...], tuple[str, ...]]] | None = None,
    penalized_lines: set[tuple[str, ...]] | None = None,
    penalized_transfers: set[str] | None = None,
    max_transfers: int = _MAX_L_TRANSFERS,
    walk_weight: float = 1.0,
) -> dict[str, Any] | None:
    """Find lowest-cost 'L' rail path from candidate origins to candidate destinations."""
    if not origins or not dests:
        return None
    pen_xfer = penalized_transfers or set()
    pen_routes = penalized_routes or set()
    pen_lines = penalized_lines or set()

    # State: (map_id, active_service_or_None, transfers_used)
    dist: dict[tuple[str, str | None, int], float] = {}
    prev: dict[tuple[str, str | None, int], tuple[tuple[str, str | None, int] | None, tuple[str, Any]]] = {}
    heap: list[tuple[float, int, tuple[str, str | None, int]]] = []
    tie = 0

    def push(
        nxt: tuple[str, str | None, int],
        ncost: float,
        parent: tuple[str, str | None, int] | None,
        action: tuple[str, Any],
    ) -> None:
        nonlocal tie
        if ncost < dist.get(nxt, float("inf")):
            dist[nxt] = ncost
            prev[nxt] = (parent, action)
            heapq.heappush(heap, (ncost, tie, nxt))
            tie += 1

    for st, walk_m in origins:
        w_min = _walk_minutes(walk_m, speed_mps)
        push((st.map_id, None, 0), w_min * walk_weight, None, ("start", (st.map_id, round(walk_m), w_min)))

    best_total = float("inf")
    best_goal: tuple[str, str | None, int] | None = None

    while heap:
        cost, _, state = heapq.heappop(heap)
        if cost > dist.get(state, float("inf")) + 1e-9:
            continue
        if cost >= best_total:
            break
        u, svc, xfers = state

        if svc is not None and u in dests:
            line_seq, xfer_seq, visited_ok = _inspect_candidate_path(state, prev, u)
            if not visited_ok:
                continue
            total = cost + _walk_minutes(dests[u][1], speed_mps) * walk_weight
            if (line_seq, xfer_seq) in pen_routes:
                total += 40.0
            elif line_seq in pen_lines:
                total += 8.0
            if total < best_total:
                best_total, best_goal = total, state

        for edge in adj.get(u, ()):
            if svc is None:
                wait = rail_graph.DEFAULT_LINE_HEADWAY_MIN.get(edge.line_code, 8.0) / 2.0
                push((edge.dst, edge.next_service, xfers), cost + wait + edge.seconds / 60.0, state, ("board_ride", (edge, wait)))
            elif edge.service == svc:
                push((edge.dst, edge.next_service, xfers), cost + edge.seconds / 60.0, state, ("ride", edge))

        if svc is None or xfers >= max_transfers or u in blocked_transfers:
            continue

        # Same-station transfer (only allow same-line branch transfer at Garfield 40510 for Green branches).
        cur_line = svc.split(":")[0]
        seen_target_svcs: set[str] = set()
        for edge in adj.get(u, ()):
            if edge.service == svc or edge.service in seen_target_svcs or (edge.line_code == cur_line and u != "40510"):
                continue
            seen_target_svcs.add(edge.service)
            walk_t = 1.5 if u in rail_graph.CROSS_PLATFORM_STATIONS else 3.0
            wait_t = rail_graph.DEFAULT_LINE_HEADWAY_MIN.get(edge.line_code, 8.0) / 2.0
            extra = 6.0 if u in pen_xfer else 0.0
            push(
                (edge.dst, edge.next_service, xfers + 1),
                cost + walk_t * walk_weight + wait_t + _CTA_TRANSFER_FRICTION_MIN + extra + edge.seconds / 60.0,
                state, ("xfer_ride", (u, walk_t, wait_t, edge)),
            )

        # Official cross-station downtown walking transfers.
        for v, w_min, label, free in walk_xfers.get(u, ()):
            if v in blocked_transfers:
                continue
            extra = 6.0 if (u in pen_xfer or v in pen_xfer) else 0.0
            push((v, None, xfers + 1), cost + w_min * walk_weight + _CTA_TRANSFER_FRICTION_MIN + extra, state, ("walk_xfer", (u, v, w_min, label, free)))

    if best_goal is None:
        return None
    actions: list[tuple[str, Any]] = []
    cur: tuple[str, str | None, int] | None = best_goal
    while cur is not None:
        parent, action = prev[cur]
        actions.append(action)
        cur = parent
    actions.reverse()
    dw_m = dests[best_goal[0]][1]
    return {"actions": actions, "dest_map_id": best_goal[0], "dest_walk_m": round(dw_m), "dest_walk_min": _walk_minutes(dw_m, speed_mps)}


def _collapse_l_path(raw_path: dict[str, Any], idx: stations.StationIndex) -> tuple[list[dict[str, Any]], tuple[str, ...], list[str]]:
    """Turn raw graph actions into structured walk / ride / transfer legs."""
    legs: list[dict[str, Any]] = []
    line_codes: list[str] = []
    transfer_ids: list[str] = []
    current_ride: dict[str, Any] | None = None

    def flush_ride() -> None:
        nonlocal current_ride
        if current_ride is not None:
            current_ride["ride_minutes"] = round(current_ride.pop("_seconds") / 60.0, 1)
            current_ride["stops"] = len(current_ride["stations"]) - 1
            current_ride["to_station"] = idx.by_map_id[current_ride["to_map_id"]].name
            legs.append(current_ride)
            current_ride = None

    def start_ride(edge: rail_graph.RailEdge, wait_min: float) -> None:
        nonlocal current_ride
        line_codes.append(edge.line_code)
        src_st, dst_st = idx.by_map_id[edge.src], idx.by_map_id[edge.dst]
        current_ride = {
            "mode": "train", "system": "cta",
            "line": lines.get(edge.line_code).name, "line_code": edge.line_code,
            "direction": edge.direction, "dest_hint": edge.dest_hint,
            "from_map_id": edge.src, "from_station": src_st.name,
            "to_map_id": edge.dst, "to_station": dst_st.name,
            "stations": [src_st.name, dst_st.name], "station_ids": [edge.src, edge.dst],
            "wait_minutes": round(wait_min, 1), "timing_source": edge.source,
            "_seconds": edge.seconds,
        }

    for kind, payload in raw_path["actions"]:
        if kind == "start":
            mid, walk_m, walk_min = payload
            if walk_min > 0:
                legs.append(_walk_leg("to", idx.by_map_id[mid].name, mid, walk_m, walk_min, id_key="to_map_id"))
        elif kind == "board_ride":
            start_ride(*payload)
        elif kind == "ride":
            assert current_ride is not None
            current_ride["to_map_id"] = payload.dst
            current_ride["stations"].append(idx.by_map_id[payload.dst].name)
            current_ride["station_ids"].append(payload.dst)
            current_ride["_seconds"] += payload.seconds
            if payload.source == "estimated":
                current_ride["timing_source"] = "estimated"
        elif kind == "xfer_ride":
            u, walk_t, wait_t, edge = payload
            flush_ride()
            transfer_ids.append(u)
            legs.append({
                "mode": "transfer", "station": idx.by_map_id[u].name, "map_id": u, "free": True,
                "walk_minutes": round(walk_t, 1),
                "note": "cross-platform transfer" if u in rail_graph.CROSS_PLATFORM_STATIONS else "in-station transfer",
            })
            start_ride(edge, wait_t)
        elif kind == "walk_xfer":
            u, v, walk_t, label, free = payload
            flush_ride()
            transfer_ids.extend((u, v))
            legs.append({
                "mode": "transfer", "from_station": idx.by_map_id[u].name, "from_map_id": u,
                "to_station": idx.by_map_id[v].name, "to_map_id": v,
                "free": free, "walk_minutes": round(walk_t, 1), "note": label,
            })

    flush_ride()
    if raw_path["dest_walk_min"] > 0:
        dmid = raw_path["dest_map_id"]
        legs.append(_walk_leg("from", idx.by_map_id[dmid].name, dmid, raw_path["dest_walk_m"], raw_path["dest_walk_min"], id_key="from_map_id"))
    return legs, tuple(line_codes), transfer_ids


def _matches_leg_arrival(arr: dict[str, Any], leg: dict[str, Any]) -> bool:
    if arr.get("schedule_fault") or arr.get("line") != leg["line"]:
        return False
    if (arr.get("destination") or "").strip().lower() in {name.lower() for name in leg["stations"][:-1]}:
        return False  # the train ends before the rider's stop, e.g. an off-peak Purple Line train at Howard
    hint = (leg.get("dest_hint") or "").lower()
    direction, dest, track = (arr.get("direction") or "").lower(), (arr.get("destination") or "").lower(), (arr.get("track") or "").lower()
    if hint == "outer loop":
        return track == "outer loop" or "loop" in direction or "kimball" in dest
    if hint == "inner loop":
        return track == "inner loop" or "loop" in direction
    if leg["line_code"] == "G":
        if hint in ("ashland/63rd", "cottage grove"):
            if not (set(leg["station_ids"]) & {"40940", "40290", "41140", "40720"}):
                return "63rd" in direction or "ashland" in dest or "cottage" in dest
            return ("ashland" in dest) if "ashland" in hint else ("cottage" in dest)
        return "harlem" in direction or "harlem" in dest
    return hint in direction or hint in dest


def _live_boarding(
    leg: dict[str, Any],
    walk_min: float,
    clk: _Clock,
    arrivals_cache: dict[tuple[str, str], dict[str, Any] | None],
    notes: list[str],
) -> tuple[datetime, dict[str, Any], datetime | None] | None:
    """(boarding time, Train Tracker row, following train) for the first 'L' leg, or None."""
    if not clk.live or not config.train_key():
        return None
    cache_key = (leg["from_map_id"], leg["line"])
    if cache_key not in arrivals_cache:
        try:
            arrivals_cache[cache_key] = train.arrivals(leg["from_map_id"], line=leg["line"])
        except ChicagoTransitError as exc:
            arrivals_cache[cache_key] = None
            _append_unique(notes, f"Live CTA train arrivals unavailable ({exc}); using scheduled or estimated times.")
    feed = arrivals_cache[cache_key]
    if not feed:
        return None

    candidates: list[tuple[datetime, dict[str, Any]]] = []
    for arr in feed.get("arrivals") or []:
        if not _matches_leg_arrival(arr, leg) or not arr.get("arrival"):
            continue
        try:
            arr_utc = _utc(arr["arrival"])
        except ValueError:
            continue
        if (arr_utc - clk.ref_utc).total_seconds() >= walk_min * 60.0:
            candidates.append((arr_utc, arr))
    candidates.sort(key=lambda pair: (pair[0], int(not pair[1].get("live", True))))
    lead_s = math.ceil((walk_min + leave.DEFAULT_TRAIN_BUFFER_MIN) * 60.0)
    comfortable = [c for c in candidates if (c[0] - clk.ref_utc).total_seconds() >= lead_s]
    live_comf = [c for c in comfortable if c[1].get("live")]
    pool = live_comf or comfortable or ([] if clk.strict else candidates)
    if not pool:
        return None
    arr_utc, arr = pool[0]
    return arr_utc, arr, next((c[0] for c in candidates if c[0] > arr_utc), None)


def _time_l_legs(
    legs: list[dict[str, Any]],
    start_utc: datetime,
    clk: _Clock,
    arrivals_cache: dict[tuple[str, str], dict[str, Any] | None],
    notes: list[str],
    *,
    first: bool,
) -> tuple[datetime | None, str, datetime] | None:
    """Put each 'L' leg on a real train where data allows: live for the first one, else the timetable,
    else a headway estimate. `first` means the rider starts from the origin and can still choose when
    to leave. Returns (leave time or None, source of the first departure, end time), or None when the
    timetable covers the trip and has no such train."""
    leave_utc: datetime | None = None
    source: str | None = None
    at = start_utc
    for lg in legs:
        if lg["mode"] != "train":
            at += timedelta(minutes=_leg_minutes(lg))
            continue
        choosing = first and source is None
        walk_min = (at - start_utc).total_seconds() / 60.0
        live = _live_boarding(lg, walk_min, clk, arrivals_cache, notes) if choosing else None
        board: datetime | None = None
        if live is not None:
            board, arr, backup = live
            arrive = board + timedelta(minutes=float(lg["ride_minutes"]))
            lg["live"], lg["delayed"] = bool(arr.get("live")), bool(arr.get("delayed"))
            lg["departure_source"] = "live" if lg["live"] else "timetable"
            if arr.get("run"):
                lg["run"] = arr["run"]
            if arr.get("destination"):
                lg["train_destination"] = arr["destination"]
            leg_source = "live" if lg["live"] else "scheduled"
        elif clk.timetable:
            rides = timetable.next_rides(
                lg["line_code"], lg["from_map_id"], lg["to_map_id"],
                at + timedelta(minutes=leave.DEFAULT_TRAIN_BUFFER_MIN if choosing else 0.0),
                max_ride_minutes=float(lg["ride_minutes"]) * 1.6 + 8.0,
            )
            if not rides:
                return None
            board, arrive = rides[0].departure, rides[0].arrival
            backup = rides[1].departure if len(rides) > 1 else None
            lg["ride_minutes"] = round((arrive - board).total_seconds() / 60.0, 1)
            lg["live"], lg["departure_source"] = False, "timetable"
            if rides[0].headsign:
                lg["train_destination"] = rides[0].headsign
            leg_source = "timetable"
            feed = arrivals_cache.get((lg["from_map_id"], lg["line"])) if choosing and clk.live else None
            if feed and board - clk.now_utc <= _TRACKED_HORIZON:
                lg["untracked"] = True
                _append_unique(notes, f"Train Tracker lists no matching {lg['line']} Line train at {lg['from_station']}; the {board.astimezone(timeutil.CHICAGO):%H:%M} is only in the timetable and may not run.")

        if board is None:
            if clk.strict:
                lg["wait_minutes"] = round(float(lg["wait_minutes"]) * 2.0, 1)
            lg["departure_source"] = leg_source = "estimated"
            at += timedelta(minutes=_leg_minutes(lg))
        else:
            if choosing:
                leave_utc, lg["wait_minutes"] = _leave_for(board, start_utc, walk_min, leave.DEFAULT_TRAIN_BUFFER_MIN)
            else:
                lg["wait_minutes"] = round(max(0.0, (board - at).total_seconds() / 60.0), 1)
            lg["board_at"], lg["arrive_at"] = _local_iso(board), _local_iso(arrive)
            if backup is not None:
                lg["next_train_at"] = _local_iso(backup)
            at = arrive
        source = source or leg_source
    return leave_utc, source or "estimated", at


# -- option finalization (timeline, accessibility, alerts, summary) ---------------------------


def _audit_accessibility(
    transit_legs: list[dict[str, Any]],
    idx: stations.StationIndex,
    midx: Any | None,
    alert_ctx: _AlertContext,
) -> dict[str, Any]:
    acc_stations: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    issues: list[str] = []
    unverified: list[str] = []
    all_ok = True
    if any(lg["system"] == "cta" for lg in transit_legs) and alert_ctx.elevators_unknown:
        unverified.append(alert_ctx.elevators_unknown)
    if any(lg["system"] == "metra" for lg in transit_legs):
        unverified.append("Metra elevator outages are not checked.")

    def record(system: str, sid: str, role: str) -> None:
        nonlocal all_ok
        if (system, sid) in seen:
            return
        seen.add((system, sid))
        if system == "cta":
            st = idx.by_map_id.get(sid)
            if st is None:
                return
            elevs = [a["headline"] for a in alert_ctx.elevator_outages.get(sid, [])]
            if not st.ada or elevs:
                all_ok = False
            if not st.ada:
                issues.append(f"{st.name} ({role}) is not ADA accessible.")
            issues.extend(f"{st.name} ({role}) elevator outage: {h}" for h in elevs)
            acc_stations.append({"name": st.name, "id": sid, "system": "cta", "role": role, "accessible": st.ada, **({"elevator_outages": elevs} if elevs else {})})
        elif midx is not None and sid in midx.stops:
            st_m = midx.stops[sid]
            if st_m.accessible is False:
                all_ok = False
                issues.append(f"{st_m.name} Metra ({role}) is not ADA accessible.")
            elif st_m.accessible is None:
                unverified.append(f"Metra does not say whether {st_m.name} is accessible.")
            acc_stations.append({"name": st_m.name, "id": sid, "system": "metra", "role": role, "accessible": st_m.accessible})

    for i, lg in enumerate(transit_legs):
        first_role = "origin" if i == 0 else "transfer"
        last_role = "destination" if i == len(transit_legs) - 1 else "transfer"
        fk, tk = ("from_map_id", "to_map_id") if lg["system"] == "cta" else ("from_stop_id", "to_stop_id")
        record(lg["system"], lg[fk], first_role)
        record(lg["system"], lg[tk], last_role)
    return {
        "all_accessible": False if not all_ok else (None if unverified else True),
        "stations": acc_stations,
        "issues": issues,
        **({"unverified": unverified} if unverified else {}),
    }


def _collect_option_alerts(
    transit_legs: list[dict[str, Any]],
    alert_ctx: _AlertContext,
    metra_alerts_cache: dict[tuple[str, str], list[dict[str, Any]]] | None,
    include_alerts: bool,
) -> list[dict[str, Any]]:
    opt_alerts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def add(a: dict[str, Any]) -> None:
        aid = str(a.get("id") or a.get("headline"))
        if aid not in seen_ids:
            seen_ids.add(aid)
            opt_alerts.append({
                "id": a.get("id"), "category": a.get("category") or "disruption",
                "impact": a.get("impact") or a.get("effect"), "headline": a.get("headline"),
                "lines": a.get("lines") or [],
            })

    for lg in transit_legs:
        if lg["system"] == "cta":
            for a in alert_ctx.line_disruptions.get(lg["line_code"], []):
                add(a)
            for mid in (lg["from_map_id"], lg["to_map_id"]):
                for a in alert_ctx.station_disruptions.get(mid, []):
                    add(a)
        elif include_alerts and config.metra_key() and metra_alerts_cache is not None:
            for sid in (lg["from_stop_id"], lg["to_stop_id"]):
                ck = (lg["line"], sid)
                if ck not in metra_alerts_cache:
                    try:
                        metra_alerts_cache[ck] = metra.alerts(line=lg["line"], station=sid).get("alerts") or []
                    except ChicagoTransitError:
                        metra_alerts_cache[ck] = []
                for ma in metra_alerts_cache[ck]:
                    add(ma)
    return opt_alerts


def _leave_text(leave_utc: datetime, now_utc: datetime) -> str:
    local = leave_utc.astimezone(timeutil.CHICAGO)
    minutes = round(max(0.0, (leave_utc - now_utc).total_seconds() / 60.0), 1)
    if local.date() != now_utc.astimezone(timeutil.CHICAGO).date():
        return f"Leave {local:%a %b} {local.day} {local:%H:%M}"
    if minutes > 90:
        return f"Leave {local:%H:%M}"
    return f"Leave {'now' if minutes <= 1.0 else f'in {minutes:g}m'} ({local:%H:%M})"


def _format_summary(opt: dict[str, Any], now_utc: datetime) -> str:
    bits: list[str] = []
    if opt.get("leave_at"):
        bits.append(_leave_text(_utc(opt["leave_at"]), now_utc))
    for lg in opt["legs"]:
        mode = lg["mode"]
        if mode == "walk":
            bits.append(f"Walk {lg['minutes']:g}m")
        elif mode == "train":
            bits.append(f"{lg['line']} Line ({lg['from_station']} → {lg['to_station']}, {lg['ride_minutes']:g}m)")
        elif mode == "metra":
            tr = f" #{lg['train']}" if lg.get("train") else ""
            bits.append(f"Metra {lg['line']}{tr} ({lg['from_station']} → {lg['to_station']}, {lg['ride_minutes']:g}m)")
        elif mode == "transfer":
            where = lg.get("station") or f"{lg.get('from_station')} → {lg.get('to_station')}"
            bits.append(f"transfer at {where}")
    transfers = opt["transfers"]
    xfer_label = "direct" if transfers == 0 else f"{transfers} transfer" + ("s" if transfers > 1 else "")
    return (
        f"{opt['total_minutes']:g} min ({xfer_label}, {opt['timing_source']}): "
        + " → ".join(bits)
        + f" (arrive ~{timeutil.clock(opt['arrive_at'], '?')})"
    )


def _set_times(opt: dict[str, Any], leave_utc: datetime | None, arrive_utc: datetime, clk: _Clock) -> None:
    """Fill an option's clock fields. *_in and *_from_now count from now, not from the planned start."""

    def since(a: datetime, b: datetime) -> float:
        return round(max(0.0, (b - a).total_seconds() / 60.0), 1)

    opt["total_minutes"] = since(leave_utc or clk.ref_utc, arrive_utc)
    opt["total_from_now_minutes"] = since(clk.now_utc, arrive_utc)
    if leave_utc is not None:
        opt["leave_at"], opt["leave_in_minutes"] = _local_iso(leave_utc), since(clk.now_utc, leave_utc)
    opt["arrive_at"] = _local_iso(arrive_utc)
    opt["summary"] = _format_summary(opt, clk.now_utc)


def _finalize_option(
    legs: list[dict[str, Any]],
    clk: _Clock,
    idx: stations.StationIndex,
    midx: Any | None,
    alert_ctx: _AlertContext,
    *,
    leave_utc: datetime | None = None,
    timing_source: str = "estimated",
    metra_alerts_cache: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    include_alerts: bool = True,
) -> dict[str, Any]:
    """Compute door-to-door totals, ETA, summary, accessibility audit, and relevant alerts."""
    for lg in legs:
        lg.pop("_dep_utc", None)
    if leave_utc is None and clk.planned:
        leave_utc = clk.ref_utc

    walk_total = sum(float(lg["minutes"]) if lg["mode"] == "walk" else float(lg.get("walk_minutes") or 0.0) for lg in legs if lg["mode"] in ("walk", "transfer"))
    transit_legs = [lg for lg in legs if lg["mode"] in ("train", "metra")]

    # Count from the last leg with a known arrival; later legs only have estimated durations.
    arrive_utc, rest = leave_utc or clk.ref_utc, legs
    for i, lg in enumerate(legs):
        if lg["mode"] in ("train", "metra") and lg.get("arrive_at"):
            arrive_utc, rest = _utc(lg["arrive_at"]), legs[i + 1 :]
    arrive_utc += timedelta(minutes=sum(_leg_minutes(lg) for lg in rest))

    opt: dict[str, Any] = {
        "total_minutes": 0.0,
        "total_from_now_minutes": 0.0,
        "walk_minutes": round(walk_total, 1),
        "wait_minutes": round(sum(float(lg.get("wait_minutes") or 0.0) for lg in transit_legs), 1),
        "ride_minutes": round(sum(float(lg["ride_minutes"]) for lg in transit_legs), 1),
        "transfers": sum(1 for lg in legs if lg["mode"] == "transfer"),
        "timing_source": timing_source,
        "legs": legs,
        "accessibility": _audit_accessibility(transit_legs, idx, midx, alert_ctx),
        "alerts": _collect_option_alerts(transit_legs, alert_ctx, metra_alerts_cache, include_alerts),
    }
    _set_times(opt, leave_utc, arrive_utc, clk)
    return opt


# -- Metra & Metra + 'L' itinerary search -----------------------------------------------------


def _candidate_metra_stops(
    ep: _Endpoint, midx: Any, *, want_accessible: bool, max_walk_m: float, hard_limit: bool
) -> list[tuple[metra.Stop, float]]:
    if ep.metra_stop is not None:
        if want_accessible and ep.metra_stop.accessible is False:
            return []
        d = 0.0 if ep.source == "metra_station" else geo.distance_m(ep.lat, ep.lon, ep.metra_stop.lat, ep.metra_stop.lon)
        return [] if hard_limit and d > max_walk_m else [(ep.metra_stop, d)]
    return midx.nearest(ep.lat, ep.lon, radius_m=max_walk_m, accessible_only=want_accessible, limit=3)


def _plan_metra_options(
    orig: _Endpoint,
    dest: _Endpoint,
    orig_l: list[tuple[stations.Station, float]],
    dest_l: dict[str, tuple[stations.Station, float]],
    *,
    idx: stations.StationIndex,
    adj: dict[str, list[rail_graph.RailEdge]],
    walk_xfers: dict[str, list[tuple[str, float, str, bool]]],
    blocked: set[str],
    alert_ctx: _AlertContext,
    arrivals_cache: dict[tuple[str, str], dict[str, Any] | None],
    metra_alerts_cache: dict[tuple[str, str], list[dict[str, Any]]],
    clk: _Clock,
    speed: float,
    max_walk_m: float,
    hard_limit: bool,
    want_accessible: bool,
    include_alerts: bool,
    notes: list[str],
) -> list[dict[str, Any]]:
    midx = metra.index()
    dated: dict[tuple[str, str], Any] = {}
    undated: dict[str, Any] = {}
    if clk.live and config.metra_key():
        try:
            dated, undated, _ = metra.fetch_trip_updates()
        except ChicagoTransitError as exc:
            _append_unique(notes, f"Live Metra data unavailable, using Metra timetable: {exc}")

    metra_radius = max_walk_m if hard_limit else max(max_walk_m, _MAX_METRA_WALK_M)
    orig_m = _candidate_metra_stops(orig, midx, want_accessible=want_accessible, max_walk_m=metra_radius, hard_limit=hard_limit)
    dest_m = _candidate_metra_stops(dest, midx, want_accessible=want_accessible, max_walk_m=metra_radius, hard_limit=hard_limit)
    ref_utc = clk.ref_utc
    found: list[dict[str, Any]] = []

    def pick_better(current: dict[str, Any] | None, candidate: dict[str, Any]) -> dict[str, Any]:
        return candidate if (current is None or candidate["total_from_now_minutes"] < current["total_from_now_minutes"]) else current

    def build_metra_opt(
        legs: list[dict[str, Any]], *, leave_utc: datetime | None, timing_source: str
    ) -> dict[str, Any]:
        return _finalize_option(
            legs, clk, idx, midx, alert_ctx,
            leave_utc=leave_utc, timing_source=timing_source,
            metra_alerts_cache=metra_alerts_cache, include_alerts=include_alerts,
        )

    def usable_links() -> list[tuple[metra.Stop, str, float]]:
        return [
            (midx.stops[tid], l_mid, xw)
            for tid, l_mid, xw in rail_graph.METRA_L_LINKS
            if tid in midx.stops and l_mid not in blocked and l_mid in idx.by_map_id
            and not (want_accessible and midx.stops[tid].accessible is False)
        ]

    # 1. Direct Metra
    best_direct: dict[str, Any] | None = None
    for os_m, ow_m in orig_m:
        ow_min = _walk_minutes(ow_m, speed)
        earliest = ref_utc + timedelta(minutes=ow_min + _METRA_TRANSFER_BUFFER_MIN)
        for ds_m, dw_m in dest_m:
            if os_m.stop_id == ds_m.stop_id:
                continue
            m_leg = metra.next_trip(midx, os_m, ds_m, earliest, dated, undated)
            if m_leg is None:
                continue
            leave_utc, m_leg["wait_minutes"] = _leave_for(m_leg["_dep_utc"], ref_utc, ow_min, _METRA_TRANSFER_BUFFER_MIN)
            dw_min = _walk_minutes(dw_m, speed)
            legs = [
                *([_walk_leg("to", os_m.name, os_m.stop_id, ow_m, ow_min, id_key="to_stop_id")] if ow_min > 0 else []),
                m_leg,
                *([_walk_leg("from", ds_m.name, ds_m.stop_id, dw_m, dw_min, id_key="from_stop_id")] if dw_min > 0 else []),
            ]
            best_direct = pick_better(best_direct, build_metra_opt(legs, leave_utc=leave_utc, timing_source="live" if m_leg["live"] else "timetable"))
    if best_direct is not None:
        return [best_direct]

    # 2. Metra -> 'L' (suburban Metra origin to CTA 'L' destination)
    if orig_m and dest_l and not orig_l:
        best_in: dict[str, Any] | None = None
        for os_m, ow_m in orig_m[:2]:
            ow_min = _walk_minutes(ow_m, speed)
            earliest = ref_utc + timedelta(minutes=ow_min + _METRA_TRANSFER_BUFFER_MIN)
            for term_stop, l_mid, xfer_walk in usable_links():
                m_leg = metra.next_trip(midx, os_m, term_stop, earliest, dated, undated)
                if m_leg is None:
                    continue
                raw_l = _dijkstra_l([(idx.by_map_id[l_mid], 0.0)], dest_l, adj, walk_xfers, blocked, speed)
                if raw_l is None:
                    continue
                l_legs, _, _ = _collapse_l_path(raw_l, idx)
                l_start = _utc(m_leg["arrive_at"]) + timedelta(minutes=xfer_walk)
                if _time_l_legs(l_legs, l_start, clk, arrivals_cache, notes, first=False) is None:
                    continue
                leave_utc, m_leg["wait_minutes"] = _leave_for(m_leg["_dep_utc"], ref_utc, ow_min, _METRA_TRANSFER_BUFFER_MIN)
                legs = [
                    *([_walk_leg("to", os_m.name, os_m.stop_id, ow_m, ow_min, id_key="to_stop_id")] if ow_min > 0 else []),
                    m_leg,
                    {
                        "mode": "transfer", "from_station": term_stop.name, "from_stop_id": term_stop.stop_id,
                        "to_station": idx.by_map_id[l_mid].name, "to_map_id": l_mid,
                        "free": False, "walk_minutes": xfer_walk, "note": "Metra to CTA 'L' walk transfer",
                    },
                    *l_legs,
                ]
                best_in = pick_better(best_in, build_metra_opt(legs, leave_utc=leave_utc, timing_source="live" if m_leg["live"] else "timetable"))
        if best_in is not None:
            found.append(best_in)

    # 3. 'L' -> Metra (CTA 'L' origin to suburban Metra destination)
    if orig_l and dest_m and not dest_l:
        best_out: dict[str, Any] | None = None
        for ds_m, dw_m in dest_m[:2]:
            dw_min = _walk_minutes(dw_m, speed)
            for term_stop, l_mid, xfer_walk in usable_links():
                raw_l = _dijkstra_l(orig_l, {l_mid: (idx.by_map_id[l_mid], 0.0)}, adj, walk_xfers, blocked, speed)
                if raw_l is None:
                    continue
                l_legs, _, _ = _collapse_l_path(raw_l, idx)
                timed = _time_l_legs(l_legs, ref_utc, clk, arrivals_cache, notes, first=True)
                if timed is None:
                    continue
                l_leave_utc, l_src, l_end_utc = timed
                arrive_term_utc = l_end_utc + timedelta(minutes=xfer_walk + _METRA_TRANSFER_BUFFER_MIN)
                m_leg = metra.next_trip(midx, term_stop, ds_m, arrive_term_utc, dated, undated)
                if m_leg is None:
                    continue
                if clk.planned and l_leave_utc is None:
                    # Estimated 'L' legs can start any time: leave later instead of waiting at the terminal.
                    slack = max(timedelta(0), m_leg["_dep_utc"] - arrive_term_utc)
                    l_leave_utc, arrive_term_utc = ref_utc + slack, arrive_term_utc + slack
                m_leg["wait_minutes"] = round(max(0.0, (m_leg["_dep_utc"] - (arrive_term_utc - timedelta(minutes=_METRA_TRANSFER_BUFFER_MIN))).total_seconds() / 60.0), 1)
                legs = [
                    *l_legs,
                    {
                        "mode": "transfer", "from_station": idx.by_map_id[l_mid].name, "from_map_id": l_mid,
                        "to_station": term_stop.name, "to_stop_id": term_stop.stop_id,
                        "free": False, "walk_minutes": xfer_walk, "note": "CTA 'L' to Metra walk transfer",
                    },
                    m_leg,
                    *([_walk_leg("from", ds_m.name, ds_m.stop_id, dw_m, dw_min, id_key="from_stop_id")] if dw_min > 0 else []),
                ]
                src = "live" if (l_src == "live" and m_leg["live"]) else ("timetable" if not m_leg["live"] else l_src)
                best_out = pick_better(best_out, build_metra_opt(legs, leave_utc=l_leave_utc, timing_source=src))
        if best_out is not None:
            found.append(best_out)

    return found


# -- searching at one departure time, and backwards from a deadline ------------------------------


@dataclass
class _Search:
    """Everything about a trip that does not depend on its departure time."""

    orig: _Endpoint
    dest: _Endpoint
    idx: stations.StationIndex
    orig_l: list[tuple[stations.Station, float]]
    dest_l: dict[str, tuple[stations.Station, float]]
    blocked: set[str]
    alert_ctx: _AlertContext
    now_utc: datetime
    speed: float
    max_walk_m: float
    hard_limit: bool
    want_accessible: bool
    include_alerts: bool
    use_metra: bool
    prefer: str
    max_options: int
    notes: list[str]

    def __post_init__(self) -> None:
        self.arrivals_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
        self.metra_alerts_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.no_service = False  # a route exists but the timetable has no train for it at that hour

    def clock(self, ref_utc: datetime, *, planned: bool, strict: bool = False) -> _Clock:
        return _Clock(
            self.now_utc, ref_utc, live=ref_utc - self.now_utc <= _LIVE_HORIZON,
            timetable=timetable.covers(ref_utc), planned=planned, strict=strict,
        )

    def options_at(self, clk: _Clock) -> list[dict[str, Any]]:
        """Every option found for a rider who can leave from clk.ref_utc on, unranked."""
        if not clk.timetable:
            return self._options_on(clk, express=rail_graph.is_purple_express_hours(clk.ref_local))
        # The Purple Line runs through to the Loop or stops at Howard, and the two overlap as rush hour
        # starts and ends: search both networks and let the timetable say which trains exist.
        options = self._options_on(clk, express=False)
        howard, belmont = rail_graph.PURPLE_SHUTTLE[-1], "41320"
        if any(timetable.next_rides("P", a, b, clk.ref_utc, window_minutes=240) for a, b in ((howard, belmont), (belmont, howard))):
            options += self._options_on(clk, express=True)
        unique = {
            tuple((lg.get("line"), lg.get("board_at"), lg.get("from_station"), lg.get("to_station")) for lg in o["legs"]): o
            for o in options
        }
        return list(unique.values())

    def _options_on(self, clk: _Clock, *, express: bool) -> list[dict[str, Any]]:
        adj = rail_graph.build_edges(self.idx, include_purple_express=express)
        if clk.timetable:
            running = timetable.running_lines(clk.ref_utc, window_minutes=240)
            adj = {mid: [e for e in edges if e.line_code in running] for mid, edges in adj.items()}
            self.no_service |= len(running) < len(lines.LINES)
        walk_xfers = rail_graph.walk_transfers_map()
        options: list[dict[str, Any]] = []
        pen_routes: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
        pen_lines: set[tuple[str, ...]] = set()
        pen_xfers: set[str] = set()
        wanted = max(self.max_options, 4)  # rank over more routes than asked for: live times reorder them
        caps = range(_MAX_L_TRANSFERS + 1) if self.prefer == "fewest-transfers" else (_MAX_L_TRANSFERS,)
        for cap in caps:
            for _ in range(8):
                if len(options) >= wanted:
                    break
                raw = _dijkstra_l(
                    self.orig_l, self.dest_l, adj, walk_xfers, self.blocked, self.speed,
                    penalized_routes=pen_routes, penalized_lines=pen_lines, penalized_transfers=pen_xfers,
                    max_transfers=cap, walk_weight=4.0 if self.prefer == "least-walking" else 1.0,
                )
                if raw is None:
                    break
                legs, line_seq, xfer_ids = _collapse_l_path(raw, self.idx)
                route_key = (line_seq, tuple(xfer_ids))
                if not legs or route_key in pen_routes:
                    break
                pen_routes.add(route_key)
                pen_lines.add(line_seq)
                pen_xfers.update(xfer_ids)
                timed = _time_l_legs(legs, clk.ref_utc, clk, self.arrivals_cache, self.notes, first=True)
                if timed is None:
                    self.no_service = True
                    continue
                leave_utc, source, _ = timed
                options.append(_finalize_option(
                    legs, clk, self.idx, None, self.alert_ctx, leave_utc=leave_utc,
                    timing_source=source if source != "estimated" else ("gtfs" if gtfs.rail_times() else "estimated"),
                    include_alerts=self.include_alerts,
                ))
        if self.use_metra:
            options.extend(_plan_metra_options(
                self.orig, self.dest, self.orig_l, self.dest_l, idx=self.idx, adj=adj, walk_xfers=walk_xfers,
                blocked=self.blocked, alert_ctx=self.alert_ctx, arrivals_cache=self.arrivals_cache,
                metra_alerts_cache=self.metra_alerts_cache, clk=clk, speed=self.speed, max_walk_m=self.max_walk_m,
                hard_limit=self.hard_limit, want_accessible=self.want_accessible,
                include_alerts=self.include_alerts, notes=self.notes,
            ))
        return options

    def rank(self, options: list[dict[str, Any]], *, by_deadline: bool) -> list[dict[str, Any]]:
        """Best first. The clock part is the arrival, or with a deadline how late the rider can leave."""

        def clock(o: dict[str, Any]) -> float:
            return -o["leave_in_minutes"] if by_deadline else o["total_from_now_minutes"]

        def key(o: dict[str, Any]) -> tuple[float, ...]:
            return (any(lg.get("untracked") for lg in o["legs"]), *preference(o))

        def preference(o: dict[str, Any]) -> tuple[float, ...]:
            if self.prefer == "fewest-transfers":
                return (o["transfers"], clock(o), o["total_minutes"])
            if self.prefer == "least-walking":
                return (round(o["walk_minutes"]), clock(o), o["total_minutes"])
            return (clock(o) + o["transfers"] * _TRANSFER_PENALTY_MIN, o["total_minutes"])

        ranked = sorted(options, key=key)
        if not by_deadline and ranked:
            best = min(o["total_from_now_minutes"] for o in ranked)
            ranked = ranked[:1] + [o for o in ranked[1:] if o["total_from_now_minutes"] <= max(best + 12.0, best * 1.4)]
        return ranked[: self.max_options]

    def arriving_by(self, deadline_utc: datetime) -> list[dict[str, Any]]:
        """Per route, the option that leaves latest and still arrives in time; [] when none can."""

        def in_time(at: datetime) -> tuple[_Clock, list[dict[str, Any]], list[dict[str, Any]]]:
            clk = self.clock(at, planned=True, strict=True)
            found = self.options_at(clk)
            return clk, found, [o for o in found if _utc(o["arrive_at"]) <= deadline_utc]

        # Step back by how late the best option arrives until one makes it.
        at = max(self.now_utc, deadline_utc - timedelta(minutes=45))
        for _ in range(12):
            clk, found, ok = in_time(at)
            if ok or at <= self.now_utc:
                break
            late = min((_utc(o["arrive_at"]) for o in found), default=deadline_utc + timedelta(minutes=30)) - deadline_utc
            at = max(self.now_utc, at - max(late, timedelta(minutes=5)))

        if ok and self.prefer != "earliest" and at > self.now_utc:
            # That start suits the fastest route. The preferred one may be slower, so begin earlier.
            clk, _, ok = in_time(max(self.now_utc, at - timedelta(minutes=30)))

        # Then step forward past each departure, keeping the last one that works on every route.
        best: dict[tuple[str, ...], dict[str, Any]] = {}
        for _ in range(150):
            next_start: datetime | None = None
            for opt in ok:
                if all(lg.get("departure_source") == "estimated" for lg in opt["legs"] if lg["mode"] in ("train", "metra")):
                    # No timetable to step through: slide the whole estimate up against the deadline.
                    slack = deadline_utc - _utc(opt["arrive_at"])
                    _set_times(opt, _utc(opt["leave_at"]) + slack, deadline_utc, clk)
                else:
                    leave_utc = _utc(opt["leave_at"])
                    next_start = min(next_start or leave_utc, leave_utc)
                key = tuple(
                    f"{lg.get('line')}:{lg.get('from_map_id') or lg.get('from_stop_id')}:{lg.get('to_map_id') or lg.get('to_stop_id')}"
                    for lg in opt["legs"] if lg["mode"] in ("train", "metra")
                )
                if key not in best or _utc(opt["leave_at"]) > _utc(best[key]["leave_at"]):
                    best[key] = opt
            if next_start is None or next_start >= deadline_utc:
                break
            clk, _, ok = in_time(next_start + timedelta(minutes=1))
            if not ok:
                break
        for opt in best.values():
            opt["spare_minutes"] = round((deadline_utc - _utc(opt["arrive_at"])).total_seconds() / 60.0, 1)
        return list(best.values())


# -- public entrypoint ------------------------------------------------------------------------


def plan_trip(
    origin: str,
    destination: str | None = None,
    *,
    depart_at: str | None = None,
    arrive_by: str | None = None,
    prefer: str | None = None,
    reverse: bool = False,
    accessible: bool | None = None,
    include_metra: bool | None = None,
    max_options: int = 3,
    walk_speed_mps: float = leave.DEFAULT_WALK_SPEED_MPS,
    max_walk_minutes: float | None = None,
    include_alerts: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Plan door-to-door rail trips between two Chicago/Chicagoland places using CTA 'L' and Metra.

    With no destination, origin names a saved trip. Arguments given here override its settings.
    """
    saved: config.SavedTrip | None = None
    if destination is None:
        known = config.saved_trips()
        saved = known.get(origin.strip().lower())
        if saved is None:
            hint = f"Saved trips: {', '.join(sorted(known))}." if known else f"No trips are saved in {config.config_path()}."
            raise NotFound(f"Give a destination, or the name of a saved trip. {hint}")
        origin, destination = saved.origin, saved.destination
        prefer = prefer or saved.prefer
        accessible = accessible if accessible is not None else saved.accessible
        include_metra = include_metra if include_metra is not None else saved.metra
        max_walk_minutes = max_walk_minutes if max_walk_minutes is not None else saved.max_walk_minutes
        if not depart_at and not arrive_by and not reverse:  # a saved time is for the outbound trip
            depart_at, arrive_by = saved.depart_at, saved.arrive_by
    if reverse:
        origin, destination = destination, origin
    include_metra = include_metra is not False
    prefer = prefer or PREFERENCES[0]
    if prefer not in PREFERENCES:
        raise ValueError(f"Unknown preference {prefer!r}. Use one of: {', '.join(PREFERENCES)}.")
    if depart_at and arrive_by:
        raise ValueError("Give depart_at or arrive_by, not both.")

    max_options = max(1, min(int(max_options), 5))
    speed = leave.validate_number(walk_speed_mps, "walk_speed_mps", min_value=leave.MIN_WALK_SPEED_MPS, max_value=leave.MAX_WALK_SPEED_MPS)
    hard_limit = max_walk_minutes is not None
    max_walk_min = leave.validate_number(
        max_walk_minutes if max_walk_minutes is not None else _DEFAULT_MAX_WALK_MIN, "max_walk_minutes", min_value=2.0, max_value=60.0
    )
    max_walk_m = (max_walk_min * 60.0 * speed) / leave.WALK_DETOUR_FACTOR

    notes: list[str] = []
    now_dt = timeutil.resolve_now(now)
    now_utc = now_dt.astimezone(timezone.utc)  # compare in UTC: same-zone datetimes compare wall clocks
    start_dt = timeutil.parse_future(depart_at, now_dt) if depart_at else now_dt
    deadline = timeutil.parse_future(arrive_by, now_dt) if arrive_by else None
    start_utc = start_dt.astimezone(timezone.utc)
    if start_utc < now_utc - timedelta(minutes=1) or (deadline is not None and deadline.astimezone(timezone.utc) <= now_utc):
        raise ValueError(f"{'arrive_by' if deadline else 'depart_at'} {arrive_by or depart_at!r} is in the past.")
    start_utc = max(start_utc, now_utc)
    start_dt = start_utc.astimezone(timeutil.CHICAGO)
    trip_dt = deadline or start_dt

    orig = _resolve_endpoint(origin, include_metra=include_metra, notes=notes)
    dest = _resolve_endpoint(destination, include_metra=include_metra, notes=notes)
    want_accessible = accessible if accessible is not None else bool((orig.saved and orig.saved.accessible) or (dest.saved and dest.saved.accessible))

    idx = stations.index()
    alert_ctx = _load_cta_alerts(idx, include_alerts, notes, planned=bool(depart_at or arrive_by), now_utc=now_utc, trip_dt=trip_dt)
    blocked = set(alert_ctx.closed_l_ids)
    if timetable.covers(trip_dt) and (served := timetable.served_stations(trip_dt)):
        blocked.update(set(idx.by_map_id) - served)  # closures also show when alerts are off or down
    if want_accessible:
        blocked.update(mid for mid, st in idx.by_map_id.items() if not st.ada or mid in alert_ctx.elevator_outages)

    direct_dist_m = geo.distance_m(orig.lat, orig.lon, dest.lat, dest.lon)
    direct_walk_min = _walk_minutes(direct_dist_m, speed)
    base_response = {
        "as_of": timeutil.iso(now_dt),
        **({"trip": saved.name} if saved else {}),
        "origin": orig.summary(),
        "destination": dest.summary(),
        **({"depart_at": timeutil.iso(start_dt)} if depart_at else {}),
        **({"arrive_by": timeutil.iso(deadline)} if deadline else {}),
        "prefer": prefer,
        "accessible_only": want_accessible,
        "direct_distance_m": round(direct_dist_m),
        "direct_walk_minutes": direct_walk_min,
    }
    same_station = (
        (orig.l_station is not None and dest.l_station is not None and orig.l_station.map_id == dest.l_station.map_id)
        or (orig.metra_stop is not None and dest.metra_stop is not None and orig.metra_stop.stop_id == dest.metra_stop.stop_id)
    )
    if same_station:
        notes.append("Origin and destination are the same station.")
        return {**base_response, "count": 0, "options": [], "notes": notes}
    if direct_dist_m <= 150:
        notes.append("Origin and destination are within 150 m of each other (already there).")
    elif direct_walk_min <= 12.0:
        notes.append(f"Origin and destination are only {round(direct_dist_m)} m apart (~{direct_walk_min:g} min walk).")

    orig_l = _candidate_l_stations(orig, idx, max_walk_m, blocked, hard_limit=hard_limit, want_accessible=want_accessible, role="origin", notes=notes)
    dest_l = {s.map_id: (s, d) for s, d in _candidate_l_stations(dest, idx, max_walk_m, blocked, hard_limit=hard_limit, want_accessible=want_accessible, role="destination", notes=notes)}

    need_metra = include_metra and (orig.metra_stop is not None or dest.metra_stop is not None or not orig_l or not dest_l)
    if need_metra and not metra.available():
        try:
            _append_unique(notes, metra.ensure_static())
        except ChicagoTransitError as exc:
            notes.append(f"Metra schedule unavailable: {exc}")

    search = _Search(
        orig, dest, idx, orig_l, dest_l, blocked, alert_ctx, now_utc, speed, max_walk_m, hard_limit,
        want_accessible, include_alerts, include_metra and metra.available(), prefer, max_options, notes,
    )
    if deadline is not None:
        options = search.rank(search.arriving_by(deadline.astimezone(timezone.utc)), by_deadline=True)
        if not options:
            options = search.rank(search.options_at(search.clock(start_utc, planned=False)), by_deadline=False)
            if options:
                first = min(options, key=lambda o: _utc(o["arrive_at"]))
                notes.append(f"No trip arrives by {deadline:%H:%M}. These leave as soon as possible; the first arrives at {timeutil.clock(first['arrive_at'])}.")
    else:
        options = search.rank(search.options_at(search.clock(start_utc, planned=bool(depart_at))), by_deadline=False)

    if any(
        lg["mode"] == "train" and lg["line_code"] == "P" and not set(lg["station_ids"]) <= set(rail_graph.PURPLE_SHUTTLE)
        for o in options for lg in o["legs"]
    ):
        notes.append("Includes Purple Line Express (weekday rush hours only; off-peak transfer to Red/Brown at Howard).")
    sources = {lg.get("departure_source") for o in options for lg in o["legs"] if lg["mode"] == "train"}
    has_metra = any(lg["mode"] == "metra" for o in options for lg in o["legs"])
    if "estimated" in sources:
        if timetable.available() and not timetable.covers(trip_dt):
            notes.append("The synced CTA timetable does not cover this date, so 'L' waits are estimates (run `chicago-transit sync --gtfs`).")
        elif not timetable.available():
            notes.append("CTA 'L' waits are estimates from typical headways (run `chicago-transit sync --gtfs` once for the real timetable).")
    if sources and not config.train_key() and trip_dt.astimezone(timezone.utc) - now_utc <= _LIVE_HORIZON:
        notes.append(f"CTA 'L' times are not live; set {config.TRAIN_KEY_ENV} for next-train predictions.")
    if not config.metra_key() and has_metra:
        notes.append(f"Metra times are from Metra's timetable; set {config.METRA_KEY_ENV} for live delays and cancellations.")
    if not options and search.no_service and orig_l and dest_l:
        notes.append(f"The timetable has no 'L' train for this trip around {trip_dt:%H:%M}; try another time.")
    elif not options:
        notes.append(
            "No accessible rail itinerary found within walking range (try increasing max_walk_minutes or setting accessible=false)."
            if want_accessible
            else "No rail itinerary found within walking range (try increasing max_walk_minutes)."
        )
    return {**base_response, "count": len(options), "options": options, "notes": notes}
