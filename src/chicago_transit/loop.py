"""A one-call picture of the Loop: trains on the elevated ring and downtown subways, plus alerts."""

from __future__ import annotations

from typing import Any

from chicago_transit import alerts, lines, stations, timeutil, train
from chicago_transit.errors import ChicagoTransitError


def _loop_alerts(raw: list[dict[str, Any]], downtown_ids: set[str]) -> list[dict[str, Any]]:
    """Raw alerts that touch a downtown station, or a downtown line when they list no station."""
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
            picked.append(alert)
    return picked


def on_elevated_loop(t: dict[str, Any], loop_ids: set[str]) -> bool:
    """A train is on the Loop when it uses the elevated ring and its next stop is a Loop station.
    The line check matters: Blue trains stop at Clark/Lake too, in the subway below."""
    return t.get("next_map_id") in loop_ids and _code(t.get("line")) in lines.LOOP_LINES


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
    except ChicagoTransitError as exc:
        notes.append(f"Live train data unavailable: {exc}")

    station_alerts: dict[str, list[str]] = {}
    downtown = {s.map_id: s for s in loop_stations + subway_stations}
    try:
        picked = _loop_alerts(alerts.fetch_raw(), loop_ids | subway_ids)
        for alert in picked:
            for map_id, station in downtown.items():
                if alerts.affects_station(alert, station):
                    station_alerts.setdefault(map_id, []).append(str(alert.get("Headline") or ""))
        loop_alerts = [alerts.normalize(a) for a in picked]
        loop_alerts.sort(key=lambda a: (-(a["severity"] or 0), a["start"] or ""))
    except ChicagoTransitError as exc:
        loop_alerts = []
        notes.append(f"Alerts unavailable: {exc}")

    try:
        out["line_status"] = {
            r["route"]: r["status"]
            for r in alerts.route_status()["routes"]
            if _code(r["route"]) in (lines.LOOP_LINES | lines.SUBWAY_LINES)
        }
    except ChicagoTransitError as exc:
        notes.append(f"Route status unavailable: {exc}")

    if trains_data is not None:
        out["trains_as_of"] = trains_data["as_of"]
        on_loop = [t for t in trains_data["trains"] if on_elevated_loop(t, loop_ids)]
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
