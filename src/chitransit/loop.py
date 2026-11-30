"""A one-call picture of the Loop: trains on the elevated ring and downtown subways, plus alerts."""

from __future__ import annotations

import re
from typing import Any

from chitransit import alerts, lines, stations, timeutil, train
from chitransit.errors import ChiTransitError


def _loop_alerts(raw: list[dict[str, Any]], downtown_ids: set[str]) -> list[dict[str, Any]]:
    served = lines.LOOP_LINES | lines.SUBWAY_LINES | {"Pexp"}
    picked = []
    for alert in raw:
        svcs = alerts._services(alert)
        station_ids = {sid for kind, sid in svcs if kind == "T"}
        line_ids = {sid for kind, sid in svcs if kind == "R"}
        if station_ids:
            keep = bool(station_ids & downtown_ids)
        else:
            keep = bool(line_ids & served)
        if keep:
            picked.append(alerts.normalize(alert))
    picked.sort(key=lambda a: (-(a["severity"] or 0), a["start"] or ""))
    return picked


def _stations_for(alert: dict[str, Any], downtown: dict[str, stations.Station]) -> list[str]:
    """Downtown stations an alert is about: those it lists, plus those its headline names
    exactly (e.g. "State/Lake ... Closure" lists only lines) on a line the alert covers."""
    ids = [st["map_id"] for st in alert["stations"] if st["map_id"] in downtown]
    headline = alert.get("headline") or ""
    covered = {_code(name) for name in alert["lines"]}
    for map_id, station in downtown.items():
        if map_id in ids or not (covered & set(station.lines)):
            continue
        if re.search(rf"(?<![\w/]){re.escape(station.name)}(?![\w/])", headline):
            ids.append(map_id)
    return ids


def _code(name: str | None) -> str | None:
    line = lines.find(name or "")
    return line.code if line else None


def status() -> dict[str, Any]:
    idx = stations.index()
    loop_stations = sorted(idx.loop_elevated(), key=lambda s: s.name)
    subway_stations = sorted(
        (s for s in idx.downtown_subway() if set(s.lines) & lines.SUBWAY_LINES), key=lambda s: s.name
    )
    loop_ids = {s.map_id for s in loop_stations}
    subway_ids = {s.map_id for s in subway_stations}
    notes: list[str] = []
    out: dict[str, Any] = {"as_of": timeutil.iso(timeutil.now())}

    trains_data: dict[str, Any] | None = None
    try:
        trains_data = train.positions()
    except ChiTransitError as exc:
        notes.append(f"Live train data unavailable: {exc}")

    station_alerts: dict[str, list[str]] = {}
    downtown = {s.map_id: s for s in loop_stations + subway_stations}
    try:
        raw = alerts.fetch_raw()
        loop_alerts = _loop_alerts(raw, loop_ids | subway_ids)
        for alert in loop_alerts:
            for map_id in _stations_for(alert, downtown):
                station_alerts.setdefault(map_id, []).append(alert["headline"])
    except ChiTransitError as exc:
        loop_alerts = []
        notes.append(f"Alerts unavailable: {exc}")

    try:
        out["line_status"] = {
            r["route"]: r["status"]
            for r in alerts.route_status()["routes"]
            if _code(r["route"]) in (lines.LOOP_LINES | lines.SUBWAY_LINES)
        }
    except ChiTransitError as exc:
        notes.append(f"Route status unavailable: {exc}")

    if trains_data is not None:
        out["trains_as_of"] = trains_data["as_of"]
        on_loop = [
            t for t in trains_data["trains"]
            if t["next_map_id"] in loop_ids and _code(t["line"]) in lines.LOOP_LINES
        ]
        in_subway = [
            t for t in trains_data["trains"]
            if t["next_map_id"] in subway_ids and _code(t["line"]) in lines.SUBWAY_LINES
        ]
        by_line: dict[str, dict[str, int]] = {}
        for t in on_loop:
            row = by_line.setdefault(t["line"], {"trains": 0, "inner_loop": 0, "outer_loop": 0, "delayed": 0})
            row["trains"] += 1
            if t.get("track") == "Inner Loop":
                row["inner_loop"] += 1
            elif t.get("track") == "Outer Loop":
                row["outer_loop"] += 1
            row["delayed"] += int(t["delayed"])
        subway: dict[str, dict[str, int]] = {}
        for t in in_subway:
            row = subway.setdefault(t["line"], {"trains": 0, "delayed": 0})
            row["trains"] += 1
            row["delayed"] += int(t["delayed"])
            key = t["direction"] or "unknown direction"
            row[key] = row.get(key, 0) + 1
        out["elevated_loop"] = {
            "trains": len(on_loop),
            "by_line": by_line,
            "train_list": [
                {k: t.get(k) for k in ("line", "run", "destination", "next_station", "track", "due", "delayed")}
                for t in on_loop
            ],
        }
        out["downtown_subway"] = {"trains": len(in_subway), "by_line": subway}
        out["system_trains_by_line"] = trains_data["count_by_line"]
        notes.append(
            "Trains count as on the Loop when their next stop is a Loop elevated station; "
            "Inner Loop runs clockwise, Outer Loop counterclockwise."
        )

    out["stations"] = [
        {
            "map_id": s.map_id,
            "name": s.name,
            "lines": s.line_names,
            "accessible": s.ada,
            "kind": "elevated" if s.map_id in loop_ids else "subway",
            **({"alerts": station_alerts[s.map_id]} if s.map_id in station_alerts else {}),
        }
        for s in loop_stations + [s for s in subway_stations if s.map_id not in loop_ids]
    ]
    out["alerts"] = loop_alerts
    out["notes"] = notes
    return out
