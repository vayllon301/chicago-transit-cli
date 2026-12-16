"""Command line interface. Every command prints a table for people or JSON with --json."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
from typing import Any, Callable

from chicago_transit import (
    __version__,
    alerts,
    bus,
    compact,
    config,
    divvy,
    gtfs,
    history,
    leave,
    lines,
    loop,
    metra,
    onboard,
    places,
    ridership,
    snapshot,
    stations,
    timetable,
    timeutil,
    train,
    trip,
)
from chicago_transit.errors import ChicagoTransitError

# -- output helpers ---------------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_clock = timeutil.clock


def _safe(text: str) -> str:
    """Feed text ends up on a terminal: print control characters (ESC, CR, C1, bidi overrides)
    as \\uXXXX instead of sending them. Tabs and newlines stay."""
    return _CONTROL.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def _bus_when(p: dict[str, Any]) -> Any:
    return "DUE" if p["minutes"] == 0 else (f"{p['minutes']} min" if p["minutes"] is not None else p["countdown"])


def _metra_when(d: dict[str, Any]) -> str:
    return "" if d["minutes"] is None else ("now" if d["minutes"] == 0 else f"{d['minutes']} min")


def table(rows: list[list[Any]], headers: list[str]) -> str:
    cells = [[("" if c is None else str(c)) for c in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in cells:
        for i, c in enumerate(row):
            widths[i] = max(widths[i], len(c))
    def fmt(row: list[str]) -> str:
        return "  ".join(c.ljust(widths[i]) for i, c in enumerate(row)).rstrip()
    out = [fmt(headers), fmt(["-" * w for w in widths])]
    out.extend(fmt(r) for r in cells)
    return "\n".join(out)


def _notes(result: dict[str, Any]) -> str:
    notes = result.get("notes") or []
    return "\n".join(f"note: {n}" for n in notes)


def _join(*parts: str) -> str:
    return "\n".join(p for p in parts if p)


def fmt_arrivals(r: dict[str, Any]) -> str:
    st = r["station"]
    head = f"{st['name']} ({', '.join(st['lines'])}), as of {_clock(r['as_of'])}"
    rows = [[a["line"], a["destination"], a["platform"], a["status"], _clock(a["arrival"]), a["run"]] for a in r["arrivals"]]
    body = table(rows, ["Line", "To", "Platform", "When", "Time", "Run"]) if rows else "No trains predicted."
    return _join(head, body, _notes(r))


def fmt_positions(r: dict[str, Any]) -> str:
    rows = [
        [t["line"], t["run"], t["destination"], t["next_station"], "due" if t["due"] else "",
         "DELAYED" if t["delayed"] else "", t.get("track", "")]
        for t in sorted(r["trains"], key=lambda t: (t["line"] or "", t["next_station"] or ""))
    ]
    counts = ", ".join(f"{k} {v}" for k, v in r["count_by_line"].items())
    return _join(f"{r['count']} trains as of {_clock(r['as_of'])}: {counts}",
                 table(rows, ["Line", "Run", "To", "Next stop", "", "", "Track"]), _notes(r))


def fmt_follow(r: dict[str, Any]) -> str:
    head = f"Run {r['run']}: {r['line']} Line to {r['destination']}"
    rows = [[u["station"], u["status"], _clock(u["arrival"])] for u in r["upcoming"]]
    return _join(head, table(rows, ["Station", "When", "Time"]) if rows else "No upcoming stops.")


def fmt_loop(r: dict[str, Any]) -> str:
    parts = []
    if r.get("line_status"):
        parts.append("Line status: " + ", ".join(f"{k}: {v}" for k, v in r["line_status"].items()))
    el = r.get("elevated_loop")
    if el:
        rows = [[name, v["trains"], v["inner_loop"], v["outer_loop"], v["delayed"]] for name, v in sorted(el["by_line"].items())]
        parts.append(f"Elevated Loop: {el['trains']} trains (as of {_clock(r.get('trains_as_of'))})")
        if rows:
            parts.append(table(rows, ["Line", "Trains", "Inner (cw)", "Outer (ccw)", "Delayed"]))
        sub = r["downtown_subway"]
        parts.append(
            f"Downtown subway: {sub['trains']} trains ("
            + ", ".join(f"{k} {v['trains']}" for k, v in sorted(sub["by_line"].items())) + ")"
        )
    flagged = [s for s in r["stations"] if s.get("alerts")]
    for s in flagged:
        parts.append(f"! {s['name']}: " + " | ".join(s["alerts"]))
    if r["alerts"]:
        parts.append(f"{len(r['alerts'])} alerts on downtown lines:")
        parts.extend(f"  [{a['severity']}] {a['headline']} ({', '.join(a['lines'])})" for a in r["alerts"][:12])
    parts.append(_notes(r))
    return _join(*parts)


def fmt_alerts(r: dict[str, Any]) -> str:
    if not r["alerts"]:
        return "No alerts match."
    out = []
    for a in r["alerts"]:
        scope = ", ".join(a["lines"] + [s["name"] for s in a["stations"]] + [f"bus {b}" for b in a["bus_routes"]])
        when = f"{(a['start'] or '')[:16]} → {(a['end'] or 'open-ended')[:16]}"
        cat = a.get("category") or ""
        tag = f"{cat} {a['severity']}".strip()
        out.append(f"[{tag}] {a['headline']} — {a['impact']} ({scope}) {when}")
        if a.get("summary"):
            out.append(f"    {a['summary']}")
        if a.get("details"):
            out.append("    " + a["details"].replace("\n", "\n    "))
    return "\n".join(out)


def fmt_status(r: dict[str, Any]) -> str:
    return table([[x["route"], x["name"], x["status"]] for x in r["routes"]], ["Route", "Name", "Status"])


def fmt_stations(r: dict[str, Any]) -> str:
    rows = []
    for s in r["stations"]:
        extra = f"{s['distance_m']} m" if "distance_m" in s else (f"{s['score']:.2f}" if "score" in s else "")
        rows.append([s["map_id"], s.get("descriptive_name") or s["name"], "yes" if s.get("accessible") else "no", extra])
    return table(rows, ["Map id", "Station", "Accessible", ""]) if rows else "No stations match."


def fmt_bus_predictions(r: dict[str, Any]) -> str:
    rows = [[p["route"], p["direction"], p["destination"], p["stop"], _bus_when(p),
             "CANCELED" if p.get("canceled") else "drop-off only" if p.get("drop_off_only") else
             "DELAYED" if p["delayed"] else "", p["vehicle"]] for p in r["predictions"]]
    body = table(rows, ["Route", "Dir", "To", "Stop", "When", "", "Bus"]) if rows else "No buses predicted."
    return _join(body, _notes(r))


def fmt_bus_vehicles(r: dict[str, Any]) -> str:
    rows = [[v["route"], v["vehicle"], v["destination"], f"{v['lat']:.5f},{v['lon']:.5f}" if v["lat"] is not None else "",
             v["heading"], _clock(v["updated"]), "DELAYED" if v["delayed"] else ""] for v in r["vehicles"]]
    return _join(table(rows, ["Route", "Bus", "To", "Position", "Hdg", "Updated", ""]), _notes(r))


def fmt_divvy(rows: list[dict[str, Any]]) -> str:
    return table([[d["name"], d["distance_m"], d["classic_bikes"], d["ebikes"], d["scooters"], d["docks"]] for d in rows],
                 ["Divvy station", "m", "Bikes", "E-bikes", "Scooters", "Docks"]) if rows else "No Divvy stations in range."


def fmt_nearby(r: dict[str, Any]) -> str:
    parts = [table([[s["name"], ", ".join(s["lines"]), s["distance_m"]] for s in r["l_stations"]], ["'L' station", "Lines", "m"])
             if r["l_stations"] else ""]
    if "divvy" in r:
        parts.append(fmt_divvy(r["divvy"]))
    if r.get("bus_stops"):
        parts.append(table([[b["stop_id"], b["name"], b.get("distance_m", "")] for b in r["bus_stops"]], ["Bus stop", "Name", "m"]))
    if r.get("metra_stations"):
        parts.append(fmt_metra_station_rows(r["metra_stations"]))
    parts.append(_notes(r))
    return _join(*parts)


def fmt_metra_station_rows(rows: list[dict[str, Any]]) -> str:
    return table(
        [[s["stop_id"], s["name"], ", ".join(s["lines"]), s["zone"], s.get("distance_m", "")] for s in rows],
        ["Metra stop", "Name", "Lines", "Zone", "m"],
    )


def fmt_metra_departures(r: dict[str, Any]) -> str:
    st = r["station"]
    head = f"{st['name']} (Metra {', '.join(st['lines'])}), as of {_clock(r['as_of'])}"
    rows = [
        [d["train"] or "", d["line"], d["destination"], _clock(d["scheduled"]),
         _clock(d["expected"]) if d["expected"] else "", _metra_when(d), d["status"],
         "flag stop" if d.get("flag_stop") else ""]
        for d in r["departures"]
    ]
    body = table(rows, ["Train", "Line", "To", "Sched", "Expected", "In", "Status", ""]) if rows else ""
    return _join(head, body, _notes(r))


def fmt_metra_trains(r: dict[str, Any]) -> str:
    rows = [[t["train"] or "", t["line"] or "", t["destination"] or "", f"{t['lat']:.5f},{t['lon']:.5f}",
             f"{t['stop_status']} {t['stop']}" if t.get("stop") else "", _clock(t["updated"])] for t in r["trains"]]
    return _join(table(rows, ["Train", "Line", "To", "Position", "Next", "Updated"]) if rows else "No Metra trains reporting.", _notes(r))


def fmt_metra_alerts(r: dict[str, Any], details: bool = False) -> str:
    parts = []
    for a in r["alerts"]:
        scope = ", ".join(a["lines"] + a["stations"]) or "system"
        parts.append(f"[{a.get('effect') or 'NOTICE'}] {a['headline']} ({scope})" + ("" if a["active"] else " [upcoming]"))
        if details and a.get("description"):
            parts.append("  " + a["description"])
    return _join("\n".join(parts) if parts else "No Metra alerts.", _notes(r))


def fmt_ridership(r: dict[str, Any]) -> str:
    who = r["station"]["name"] if "station" in r else f"Bus route {r['route']}"
    if "months" in r:
        rows = [[m["month"], m["total_rides"], m["avg_weekday"], m["avg_saturday"], m["avg_sunday_holiday"]] for m in r["months"]]
        return _join(f"{who}, {r['from']} to {r['to']}",
                     table(rows, ["Month", "Total", "Avg weekday", "Avg Sat", "Avg Sun/hol"]), _notes(r))
    head = (f"{who}, {r['from']} to {r['to']}: {r['total_rides']:,} rides over {r['days']} days; "
            f"avg weekday {r['avg_weekday']}, Sat {r['avg_saturday']}, Sun/holiday {r['avg_sunday_holiday']}")
    rows = r.get("rows")
    return _join(head, table([[x["date"], x["daytype"], x["rides"]] for x in rows], ["Date", "Day", "Rides"]) if rows else "", _notes(r))


def fmt_leave(r: dict[str, Any]) -> str:
    parts: list[str] = []
    mode = r["mode"]
    if mode == "train":
        st = r["target"]["station"]
        plat = r["target"].get("platform")
        where = f"{st['name']} — {plat['name']}" if plat else f"{st['name']} ({', '.join(st['lines'])})"
    elif mode == "metra":
        st = r["target"]["station"]
        src = f" [{r['source']}]" if r.get("source") else ""
        where = f"{st['name']} (Metra {', '.join(st['lines'])}){src}"
    else:
        stops = r["target"]["stops"]
        where = "Bus " + ", ".join(f"{s['stop_id']} ({s['name']})" if s.get("name") else s["stop_id"] for s in stops)
    parts.append(f"{where}, as of {_clock(r['as_of'])}")

    walk = r["walk"]
    if walk.get("minutes") is not None:
        dist = f", {walk['distance_m']} m" if walk.get("distance_m") is not None else ""
        parts.append(
            f"Walk: {walk['minutes']:g} min ({walk['source']}{dist}) + "
            f"{r['buffer_minutes']:g} min buffer = {r['lead_minutes']:g} min lead"
        )
    else:
        parts.append(f"Walk: estimated per stop + {r['buffer_minutes']:g} min buffer")

    for g in r["recommendations"]:
        badge = g["action"].upper() + (f" ({g['confidence']})" if g.get("confidence") else "")
        if mode in ("train", "metra"):
            label = f"{g['line']} · {g['direction']}"
        else:
            stop_lbl = f"stop {g['stop_id']}" + (f" {g['stop']}" if g.get("stop") else "")
            label = f"Route {g['route']} · {g['direction']} ({stop_lbl})"
        if g.get("walk_minutes") is not None:
            label += f" [walk {g['walk_minutes']:g}m]"
        parts.append(f"\n{label} [{badge}]")
        parts.append(f"  {g['advice']}")

        rec = g.get("recommended")
        tight = g.get("tight_option")
        marked_rec = False
        marked_tight = False
        rows = []
        for d in g["departures"]:
            in_min = d.get("departs_in_minutes") if mode == "metra" else d.get("arrives_in_minutes")
            if in_min is not None and in_min < 0:
                continue  # already arrived/departed; still in --json
            arr_in = f"{in_min:g} min" if in_min is not None else ""
            dep_clock = _clock(d.get("departure") if mode == "metra" else d.get("arrival"))
            lv_at = _clock(d["leave_at"]) if d.get("leave_at") else "-"
            lv_in = f"{d['leave_in_minutes']:g} min" if d.get("leave_in_minutes") is not None else "-"
            st_text = d["status"]
            if not marked_rec and rec is not None and d == rec:
                st_text += " *"
                marked_rec = True
            elif not marked_tight and tight is not None and d == tight:
                st_text += " ~"
                marked_tight = True
            if mode == "metra":
                flags = [f for f in (d.get("metra_status"), "flag stop" if d.get("flag_stop") else None) if f]
                rows.append([d.get("train") or "", d.get("destination") or "", arr_in, dep_clock, lv_at, lv_in, st_text, ", ".join(flags)])
            else:
                flags = [
                    lbl for cond, lbl in (
                        (not d.get("live", True), "scheduled"), (d.get("schedule_fault"), "FAULT"),
                        (d.get("canceled"), "CANCELED"), (d.get("drop_off_only"), "drop-off only"),
                        (d.get("delayed"), "DELAYED"), (d.get("due"), "due"),
                    ) if cond
                ]
                rows.append([d.get("destination") or "", arr_in, dep_clock, lv_at, lv_in, st_text, ", ".join(flags)])
        if rows:
            headers = (
                ["Train", "To", "In", "Time", "Leave at", "Leave in", "Status", "Flags"]
                if mode == "metra"
                else ["To", "In", "Time", "Leave at", "Leave in", "Status", "Flags"]
            )
            parts.append(table(rows, headers))
        for n in g.get("notes") or []:
            parts.append(f"  note: {n}")

    if not r["recommendations"]:
        parts.append("No matching departures.")

    for a in r.get("alerts") or []:
        ttim = " [Train Tracker affected]" if a.get("train_tracker_affected") else ""
        parts.append(f"! [{a['scope']}] {a['headline']} ({a['impact']}){ttim}")

    parts.append(_notes(r))
    return _join(*parts)


def fmt_places(r: dict[str, Any]) -> str:
    entries = r.get("places") or {}
    trips = r.get("trips") or {}
    if trips:
        rows = [
            [name, t["from"], t["to"], ", ".join(f"{k.replace('_', ' ')} {t[k]}" for k in t if k not in ("from", "to"))]
            for name, t in trips.items()
        ]
        trip_table = table(rows, ["Trip", "From", "To", "Settings"])
        return _join(fmt_places({"places": entries}) + "\n" if entries else "", trip_table)
    if not entries:
        return f"No saved places configured. Add [places.<name>] to {config.config_path()}."
    has_metra = any(p.get("metra_station") for p in entries.values())
    rows = []
    for alias, p in entries.items():
        loc = p.get("address") or (f"{p['lat']:.5f},{p['lon']:.5f}" if "lat" in p and "lon" in p else "")
        row = [alias, p.get("station", ""), ", ".join(p.get("lines", [])), loc, ", ".join(p.get("bus_stops", []))]
        if has_metra:
            m_bits = [b for b in (p.get("metra_station"), p.get("metra_line"), f"→ {p['metra_to']}" if p.get("metra_to") else None) if b]
            row.append(" ".join(m_bits))
        rows.append(row)
    headers = ["Alias", "Station", "Lines", "Location", "Bus stops"] + (["Metra"] if has_metra else [])
    return table(rows, headers)


def fmt_snapshot(r: dict[str, Any]) -> str:
    place = r["place"]
    parts = [f"{place['label']}, as of {_clock(r['as_of'])}"]
    st = r.get("station")
    if st:
        dist = f", {st['distance_m']} m" if st.get("distance_m") is not None else ""
        ada = ", ADA" if st.get("accessible") else (", not ADA" if st.get("accessible") is False else "")
        parts.append(f"Station: {st['name']} ({', '.join(st['lines'])}{dist}{ada})")
    if r.get("line_status"):
        parts.append("Line status: " + ", ".join(f"{k}: {v}" for k, v in r["line_status"].items()))
    if "arrivals" in r:
        rows = [[a["line"], a["destination"], a["status"], _clock(a["arrival"]), a["run"]] for a in r["arrivals"]]
        parts.append(table(rows, ["Line", "To", "When", "Time", "Run"]) if rows else "No trains predicted.")
    if "metra" in r:
        m = r["metra"]
        mst = m["station"]
        dist = f", {mst['distance_m']} m" if mst.get("distance_m") is not None else ""
        parts.append(f"Metra: {mst['name']} ({', '.join(mst['lines'])}{dist}) [{m['source']}]")
        m_rows = [
            [d["train"] or "", d["line"], d["destination"], _clock(d["scheduled"]), _metra_when(d), d["status"]]
            for d in m.get("departures", [])
        ]
        if m_rows:
            parts.append(table(m_rows, ["Train", "Line", "To", "Sched", "In", "Status"]))
        else:
            parts.append("No Metra departures in window.")
        for ma in m.get("alerts") or []:
            parts.append(f"  ! [{ma.get('effect') or 'NOTICE'}] {ma['headline']}")
        for mn in m.get("notes") or []:
            parts.append(f"  note: {mn}")
    if "alerts" in r:
        if r["alerts"]:
            parts.append(f"{len(r['alerts'])} active alert(s):")
            parts.extend(f"  [{a['category']} {a['severity']}] {a['headline']} ({', '.join(a['lines'])})" for a in r["alerts"])
        hidden = r.get("notices_hidden") or 0
        if hidden:
            parts.append(f"({hidden} non-disruption notice(s) hidden; pass --all-alerts to show)")
    if "divvy" in r:
        parts.append(fmt_divvy(r["divvy"]))
    if "bus_arrivals" in r:
        bus_rows = [[p["route"], p["direction"], p["destination"], p["stop"], _bus_when(p)] for p in r["bus_arrivals"]]
        parts.append(table(bus_rows, ["Route", "Dir", "To", "Stop", "When"]) if bus_rows else "No buses predicted.")
    for warning in r.get("warnings") or []:
        parts.append(f"warning: {warning}")
    return _join(*parts)


def fmt_trip(r: dict[str, Any]) -> str:
    orig = r["origin"]["label"]
    dest = r["destination"]["label"]
    acc_tag = " [accessible only]" if r.get("accessible_only") else ""
    parts = [f"Trip: {orig} → {dest}{acc_tag}, as of {_clock(r['as_of'])}"]
    for key, label in (("depart_at", "Leaving from"), ("arrive_by", "Arriving by")):
        if r.get(key):
            parts.append(f"{label} {r[key][:10]} {_clock(r[key])}")
    for i, opt in enumerate(r.get("options") or [], start=1):
        spare = f", {opt['spare_minutes']:g} min to spare" if opt.get("spare_minutes") is not None else ""
        parts.append(f"\nOption {i}: {opt['summary']}{spare}")
        rows = []
        for lg in opt["legs"]:
            mode = lg["mode"]
            if mode == "walk":
                where = f"to {lg['to']}" if lg.get("to") else f"from {lg['from']}"
                rows.append(["Walk", where, f"{lg['minutes']:g} min", f"{lg['distance_m']} m"])
            elif mode == "transfer":
                where = lg.get("station") or f"{lg.get('from_station')} → {lg.get('to_station')}"
                free_txt = "free" if lg.get("free") else "separate fare"
                rows.append(["Transfer", where, f"{lg['walk_minutes']:g} min walk", f"{lg.get('note', '')} ({free_txt})".strip()])
            elif mode == "train":
                extra = []
                if lg.get("board_at"):
                    extra.append(f"board {_clock(lg['board_at'])}")
                if lg.get("live") is True:
                    extra.append("live")
                elif lg.get("live") is False:
                    extra.append("scheduled")
                if lg.get("untracked"):
                    extra.append("NOT TRACKED")
                if lg.get("delayed"):
                    extra.append("DELAYED")
                if lg.get("next_train_at"):
                    extra.append(f"next {_clock(lg['next_train_at'])}")
                if lg.get("departure_source") == "estimated":
                    extra.append("estimated wait")
                extra.append(f"{lg['stops']} stops")
                rows.append([
                    f"{lg['line']} Line",
                    f"{lg['from_station']} → {lg['to_station']}",
                    f"{lg['wait_minutes']:g}m wait + {lg['ride_minutes']:g}m ride",
                    ", ".join(extra),
                ])
            elif mode == "metra":
                tr = f" #{lg['train']}" if lg.get("train") else ""
                extra = [f"board {_clock(lg['board_at'])} → {_clock(lg['arrive_at'])}"]
                extra.append("live" if lg.get("live") else "timetable")
                if lg.get("delay_minutes"):
                    extra.append(f"{lg['delay_minutes']:+d}m")
                if lg.get("flag_stop"):
                    extra.append("flag stop")
                rows.append([
                    f"Metra {lg['line']}{tr}",
                    f"{lg['from_station']} → {lg['to_station']}",
                    f"{lg['ride_minutes']:g}m ride",
                    ", ".join(extra),
                ])
        if rows:
            parts.append(table(rows, ["Leg", "Route", "Time", "Details"]))
        acc = opt.get("accessibility") or {}
        if acc.get("issues"):
            for issue in acc["issues"]:
                parts.append(f"  ! accessibility: {issue}")
        elif acc.get("unverified"):
            for reason in acc["unverified"]:
                parts.append(f"  ? accessibility not confirmed: {reason}")
        elif acc.get("stations"):
            parts.append("  accessibility: all boarding/transfer/alighting stations ADA with no reported elevator outages")
        for a in opt.get("alerts") or []:
            parts.append(f"  ! [{a.get('impact') or a.get('category')}] {a['headline']}")
    if not r.get("options"):
        parts.append("No rail options found.")
    parts.append(_notes(r))
    return _join(*parts)


def fmt_json(r: Any) -> str:
    return json.dumps(r, indent=2, ensure_ascii=False)


def fmt_compact_json(r: Any) -> str:
    return json.dumps(r, ensure_ascii=False, separators=(",", ":"))


# -- commands ---------------------------------------------------------------------------------


def cmd_stations(a: argparse.Namespace) -> tuple[dict[str, Any], Callable[[Any], str]]:
    idx = stations.index()
    if a.near:
        lat, lon, _ = places.locate(a.near)
        found = [{**s.to_dict(with_stops=False), "distance_m": round(d)} for s, d in idx.nearest(lat, lon, limit=a.limit)]
    elif a.loop:
        found = [s.to_dict(with_stops=False) for s in sorted(idx.loop_elevated(), key=lambda s: s.name)]
    elif a.query:
        found = [{**s.to_dict(with_stops=a.platforms), "score": score} for s, score in idx.search(a.query, line=a.line, limit=a.limit)]
    else:
        pool = idx.stations
        if a.line:
            code = lines.get(a.line).code
            pool = [s for s in pool if code in s.lines]
        found = [s.to_dict(with_stops=False) for s in sorted(pool, key=lambda s: s.name)]
    return {"source": idx.source, "count": len(found), "stations": found}, fmt_stations


def cmd_station(a: argparse.Namespace) -> tuple[dict[str, Any], Callable[[Any], str]]:
    station, _ = places.resolve_station(a.station, line=a.line)
    return station.to_dict(), fmt_json


def cmd_arrivals(a: argparse.Namespace):
    return train.arrivals(a.station, line=a.line, max_results=a.max), fmt_arrivals


def cmd_leave(a: argparse.Namespace):
    return (
        leave.when_to_leave(
            a.station,
            line=a.line,
            bus_stop=a.bus_stop,
            bus_route=a.bus_route,
            metra_station=a.metra,
            metra_window_minutes=a.window,
            to=a.to,
            origin=a.origin,
            walk_minutes=a.walk_minutes,
            buffer_minutes=a.buffer_minutes,
            include_alerts=not a.no_alerts,
        ),
        fmt_leave,
    )


def cmd_positions(a: argparse.Namespace):
    return train.positions(a.line, loop_only=a.loop), fmt_positions


def cmd_follow(a: argparse.Namespace):
    return train.follow(a.run), fmt_follow


def cmd_loop(a: argparse.Namespace):
    return loop.status(), fmt_loop


def cmd_status(a: argparse.Namespace):
    return alerts.route_status(rail_only=not a.all), fmt_status


def cmd_alerts(a: argparse.Namespace):
    return (
        alerts.alerts(
            line=a.line,
            station=a.station,
            bus_route=a.bus_route,
            include_bus=a.bus,
            accessibility=a.elevators,
            active_only=not a.upcoming,
            detail=a.details,
            disruptions_only=a.disruptions,
            min_severity=a.min_severity,
            category=a.category,
        ),
        fmt_alerts,
    )


def cmd_places(a: argparse.Namespace):
    return places.list_saved(), fmt_places


def cmd_snapshot(a: argparse.Namespace):
    return (
        snapshot.commute_snapshot(
            a.place,
            include_divvy=not a.no_divvy,
            include_bus=a.bus,
            include_metra=a.metra,
            metra_line=a.metra_line,
            metra_to=a.metra_to,
            include_accessibility=True if a.accessible else None,
            disruptions_only=not a.all_alerts,
            divvy_radius_m=a.divvy_radius,
            bus_radius_m=a.bus_radius,
            metra_radius_m=a.metra_radius,
            max_arrivals=a.max,
        ),
        fmt_snapshot,
    )


def cmd_trip(a: argparse.Namespace):
    return (
        trip.plan_trip(
            a.origin,
            a.destination,
            depart_at=a.depart_at,
            arrive_by=a.arrive_by,
            prefer=a.prefer,
            reverse=a.reverse,
            accessible=True if a.accessible else None,
            include_metra=False if a.no_metra else None,
            max_options=a.max,
            max_walk_minutes=a.max_walk,
            include_alerts=not a.no_alerts,
        ),
        fmt_trip,
    )


def fmt_init(r: dict[str, Any]) -> str:
    parts = [f"saved {s}" for s in r["saved"]] or ["nothing new saved"]
    parts.append(f"config: {r['config']}")
    parts.append(f"CTA timetable: {r['timetable']}")
    parts.extend(f"{name}: {status}" for name, status in r["keys"].items())
    parts.append(_notes(r))
    if any("commute" in s for s in r["saved"]):
        parts.append("Try: chicago-transit trip commute")
    return _join(*parts)


def cmd_init(a: argparse.Namespace):
    interactive = sys.stdin.isatty() and not (a.home or a.work or a.arrive_by or a.sync)
    return (
        onboard.run(
            home=a.home, work=a.work, arrive_by=a.arrive_by, sync=True if a.sync else None,
            ask=input if interactive else None, say=lambda text: print(_safe(text), file=sys.stderr),
        ),
        fmt_init,
    )


def cmd_bus_arrivals(a: argparse.Namespace):
    return bus.predictions(a.stops, routes=a.route, top=a.top), fmt_bus_predictions


def cmd_bus_vehicles(a: argparse.Namespace):
    return bus.vehicles(routes=a.routes or None, vehicle_ids=a.vehicle), fmt_bus_vehicles


def cmd_bus_routes(a: argparse.Namespace):
    return bus.routes(), lambda r: table([[x["route"], x["name"]] for x in r["routes"]], ["Route", "Name"])


def cmd_bus_directions(a: argparse.Namespace):
    return bus.directions(a.route), lambda r: "\n".join(r["directions"])


def cmd_bus_stops(a: argparse.Namespace):
    return bus.stops(a.route, a.direction), lambda r: table([[s["stop_id"], s["name"]] for s in r["stops"]], ["Stop id", "Name"])


def cmd_bus_find(a: argparse.Namespace):
    lat = lon = None
    if a.near:
        lat, lon, _ = places.locate(a.near)
    result = gtfs.find_bus_stops(query=a.query, lat=lat, lon=lon, radius_m=a.radius, limit=a.limit)
    return result, lambda r: table(
        [[s["stop_id"], s["name"], _stop_direction(s.get("description")), s.get("distance_m", "")] for s in r["stops"]],
        ["Stop id", "Name", "Direction", "m"],
    )


def _stop_direction(description: str | None) -> str:
    """GTFS stop_desc reads "5900 W Jackson, Eastbound, Southside of the Street"."""
    parts = (description or "").split(", ")
    return parts[1] if len(parts) > 1 else ""


def cmd_metra_departures(a: argparse.Namespace):
    return metra.departures(a.station, line=a.line, to=a.to, limit=a.max, window_minutes=a.window), fmt_metra_departures


def cmd_metra_trains(a: argparse.Namespace):
    return metra.trains(a.line), fmt_metra_trains


def cmd_metra_alerts(a: argparse.Namespace):
    return metra.alerts(line=a.line, station=a.station, include_upcoming=a.upcoming), lambda r: fmt_metra_alerts(r, a.details)


def cmd_metra_stations(a: argparse.Namespace):
    lat = lon = None
    label = None
    if a.near:
        lat, lon, label = places.locate(a.near)
    result = metra.find_stations(query=a.query, lat=lat, lon=lon, line=a.line, radius_m=a.radius, limit=a.limit)
    if label:
        result["near"] = label
    return result, lambda r: _join(fmt_metra_station_rows(r["stations"]) if r["stations"] else "No Metra stations match.", _notes(r))


def cmd_divvy(a: argparse.Namespace):
    lat, lon, label = places.locate(a.where)
    result = divvy.stations_near(lat, lon, radius_m=a.radius, limit=a.limit)
    result["near"] = label
    return result, lambda r: fmt_divvy(r["stations"])


def cmd_nearby(a: argparse.Namespace):
    lat, lon, label = places.locate(a.where)
    result = places.nearby(lat, lon, radius_m=a.radius, limit=a.limit)
    result["near"] = label
    return result, fmt_nearby


def cmd_ridership_station(a: argparse.Namespace):
    return ridership.station(a.station, start=a.start, end=a.end, monthly=a.monthly, include_rows=a.rows), fmt_ridership


def cmd_ridership_bus(a: argparse.Namespace):
    return ridership.bus_route(a.route, start=a.start, end=a.end, include_rows=a.rows), fmt_ridership


def cmd_record(a: argparse.Namespace):
    stop = threading.Event()

    def handle(signum: int, frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGINT, handle)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle)
    db = a.db or str(config.history_db_path())
    print(f"Recording train positions every {a.interval:.0f} s to {db} (Ctrl+C stops).", file=sys.stderr)

    def on_poll(p: dict[str, Any]) -> None:
        if not a.quiet:
            status = f"{p['trains']} trains" if p["ok"] else f"failed: {p['error']}"
            print(_safe(f"{p['ts']}  {status}"), file=sys.stderr, flush=True)

    result = history.record(db_path=a.db, interval=a.interval, line_filter=a.line, max_polls=a.polls, on_poll=on_poll, stop=stop)
    return result, lambda r: f"Stopped after {r['polls']} polls ({r['ok']} ok). Database: {r['db']}"


def cmd_history_summary(a: argparse.Namespace):
    result = history.summary(since=a.since, until=a.until, line=a.line, db_path=a.db)

    def fmt(r: dict[str, Any]) -> str:
        rows = [[k, v["avg_trains_in_service"], v["max_trains_in_service"], v["distinct_runs"],
                 f"{100 * v['delayed_share']:.1f}%" if v["delayed_share"] is not None else ""] for k, v in r["lines"].items()]
        head = f"{r['polls_ok']}/{r['polls']} polls ok, {_clock(r['from'])}–{_clock(r['to'])}; outages: {len(r['outages'])}"
        return _join(head, table(rows, ["Line", "Avg trains", "Max", "Runs", "Delayed"]), _notes(r))

    return result, fmt


def cmd_history_headways(a: argparse.Namespace):
    result = history.headways(a.station, a.line, since=a.since, until=a.until, db_path=a.db)

    def fmt(r: dict[str, Any]) -> str:
        rows = [[d, v["trains_passed"], v.get("median_min", ""), v.get("p90_min", ""), v.get("max_min", ""),
                 v.get("bunched_under_2min", "")] for d, v in r["directions"].items()]
        return _join(f"{r['line']} Line at {r['station']['name']}",
                     table(rows, ["Direction", "Trains", "Median min", "P90", "Max", "<2 min"]) if rows else "No passages recorded.",
                     _notes(r))

    return result, fmt


def cmd_sync(a: argparse.Namespace):
    result: dict[str, Any] = {}
    if a.stations or not (a.gtfs or a.metra):
        result["stations"] = stations.sync()
    if a.metra:
        result["metra"] = metra.sync()
    if a.gtfs:
        print("Downloading the CTA GTFS feed (about 50 MB)...", file=sys.stderr)
        result["gtfs"] = gtfs.sync()
    return result, fmt_json


def _timetable_status() -> str:
    span = timetable.valid_range()
    if span is None:
        return "not synced: 'L' times need a key or are estimated (chicago-transit sync --gtfs)"
    state = "synced" if timetable.covers(timeutil.now()) else "OUT OF DATE, run chicago-transit sync --gtfs"
    return f"{state}, covers {span[0]} to {span[1]}"


def cmd_doctor(a: argparse.Namespace):
    idx = stations.index()
    cfg_path = config.config_path()
    try:
        saved_count = len(config.saved_places())
        trip_count = len(config.saved_trips())
        if cfg_path.exists() or saved_count or trip_count:
            trip_part = f", {trip_count} saved trip(s)" if trip_count else ""
            cfg_status = f"{saved_count} saved place(s){trip_part} ({cfg_path})"
        else:
            cfg_status = f"none ({cfg_path})"
    except ChicagoTransitError as exc:
        cfg_status = f"error: {exc}"
    checks: dict[str, Any] = {
        "version": __version__,
        "data_dir": str(config.data_dir()),
        "config": cfg_status,
        config.TRAIN_KEY_ENV: "set" if config.train_key() else f"missing (get one at {config.TRAIN_KEY_URL})",
        config.BUS_KEY_ENV: "set" if config.bus_key() else f"missing (get one at {config.BUS_KEY_URL})",
        "stations": f"{len(idx.by_map_id)} stations, {idx.source}",
        "cta_timetable": _timetable_status(),
        "gtfs_bus_stops": "synced" if gtfs.available() else "not synced (chicago-transit sync --gtfs)",
        config.METRA_KEY_ENV: "set" if config.metra_key() else f"missing: Metra timetable only (get one at {config.METRA_KEY_URL})",
        "metra_schedule": f"synced {metra._meta().get('synced_at')}" if metra.available() else "not downloaded yet (fetched on first use)",
        "history_db": str(config.history_db_path()) if config.history_db_path().exists() else "none yet (chicago-transit record)",
    }
    probes: list[tuple[str, Callable[[], Any]]] = [("alerts_api", lambda: alerts.route_status())]
    if config.train_key():
        probes.append(("train_tracker", lambda: train.positions("red")))
    if config.bus_key():
        probes.append(("bus_tracker", lambda: bus.directions("22")))
    probes.append(("metra_schedule_feed", lambda: metra.ensure_static()))
    if config.metra_key():
        probes.append(("metra_realtime", lambda: metra._feed("tripupdates")))
    for name, probe in probes:
        try:
            probe()
            checks[name] = "ok"
        except ChicagoTransitError as exc:
            checks[name] = f"failed: {exc}"
    return checks, lambda r: "\n".join(f"{k}: {v}" for k, v in r.items())


# -- parser -----------------------------------------------------------------------------------


MIN_WATCH_S = 15  # live feeds are cached for 15 s and update about once a minute
_WATCHABLE = (cmd_arrivals, cmd_leave, cmd_loop, cmd_snapshot, cmd_trip, cmd_bus_arrivals, cmd_metra_departures)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print JSON instead of a table")
    common.add_argument(
        "--compact", action="store_true", default=argparse.SUPPRESS, help="print compact JSON (smaller bot-friendly schema)"
    )

    p = argparse.ArgumentParser(
        prog="chicago-transit",
        description="Chicago transit data for people and agents: CTA 'L', the Loop, buses, Metra, alerts, Divvy, ridership.",
        parents=[common],
    )
    p.add_argument("--version", action="version", version=f"chicago-transit {__version__}")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(
        name: str, func: Callable | None, help_text: str, parent: Any = sub, aliases: tuple[str, ...] = ()
    ) -> argparse.ArgumentParser:
        sp = parent.add_parser(name, aliases=aliases, help=help_text, description=help_text, parents=[common])
        sp.set_defaults(func=func)
        if func in _WATCHABLE:
            sp.add_argument("--watch", action="store_true", help="keep refreshing until Ctrl-C")
            sp.add_argument("--interval", type=int, default=30, metavar="SECONDS", help=f"seconds between refreshes with --watch (default 30, min {MIN_WATCH_S})")
        return sp

    sp = add("stations", cmd_stations, "Search 'L' stations by name, list by line, near a place, or the Loop.")
    sp.add_argument("query", nargs="?")
    sp.add_argument("--line")
    sp.add_argument("--near", help="saved place, address, station name, or LAT,LON")
    sp.add_argument("--loop", action="store_true", help="only stations on the elevated Loop")
    sp.add_argument("--platforms", action="store_true", help="include platform (stop) ids")
    sp.add_argument("--limit", type=int, default=10)

    sp = add("station", cmd_station, "Show one station with its platforms, ids and accessibility.")
    sp.add_argument("station", help="saved place, station name, map id (4xxxx), or stop id (3xxxx)")
    sp.add_argument("--line")

    sp = add("arrivals", cmd_arrivals, "Next trains at an 'L' station (needs CTA_TRAIN_API_KEY).")
    sp.add_argument("station", help="saved place, station name, map id (4xxxx), or platform id (3xxxx)")
    sp.add_argument("--line")
    sp.add_argument("--max", type=int)

    sp = add("leave", cmd_leave, "When should I leave right now for an 'L' train, CTA bus, or Metra train?")
    sp.add_argument("station", nargs="?", help="saved place, 'L' station name, map id (4xxxx), or platform id (3xxxx)")
    sp.add_argument("--line", help="'L' or Metra line filter")
    sp.add_argument("--metra", metavar="STATION", help="Metra station name, stop id, saved place, or 'nearest' (with --from)")
    sp.add_argument("--window", type=int, default=240, help="Metra search window in minutes (default: 240)")
    sp.add_argument("--bus-stop", action="append", metavar="STOP_ID", help="CTA bus stop id (repeat or comma-separate; instead of an 'L' station)")
    sp.add_argument("--route", action="append", dest="bus_route", metavar="ROUTE", help="bus route filter (with --bus-stop or --from)")
    sp.add_argument("--to", help="direction or destination filter, e.g. Kimball, Loop, O'Hare, Aurora, inbound, Northbound")
    sp.add_argument("--from", dest="origin", metavar="ORIGIN", help="saved place, street address, 'L' station, or LAT,LON to estimate walk time")
    sp.add_argument("--walk", type=float, dest="walk_minutes", metavar="MINUTES", help="walking time to the stop in minutes (overrides estimated walk)")
    sp.add_argument("--buffer", type=float, dest="buffer_minutes", metavar="MINUTES", help="platform/curb buffer in minutes (default: 2 'L', 1 bus, 3 Metra)")
    sp.add_argument("--no-alerts", action="store_true", help="skip service alerts")

    sp = add("positions", cmd_positions, "Live positions of every train (needs CTA_TRAIN_API_KEY).")
    sp.add_argument("--line", action="append", help="repeat or comma-separate; default all lines")
    sp.add_argument("--loop", action="store_true", help="only trains heading to a Loop elevated station")

    sp = add("follow", cmd_follow, "Follow one train by run number (needs CTA_TRAIN_API_KEY).")
    sp.add_argument("run")

    add("loop", cmd_loop, "The Loop right now: trains on the elevated ring and subways, line status, alerts.")

    sp = add("status", cmd_status, "CTA's status line for each 'L' line (no key).")
    sp.add_argument("--all", action="store_true", help="include bus routes")

    sp = add("alerts", cmd_alerts, "Service alerts (no key). Defaults to all rail alerts.")
    sp.add_argument("--line")
    sp.add_argument("--station", help="saved place, station name, or map id")
    sp.add_argument("--bus-route")
    sp.add_argument("--bus", action="store_true", help="include bus alerts")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--elevators", dest="elevators", action="store_const", const=True, help="only elevator outages")
    g.add_argument("--no-elevators", dest="elevators", action="store_const", const=False, help="hide elevator outages")
    sp.add_argument("--disruptions", action="store_true", help="only active disruptions (delays, suspensions, reroutes)")
    sp.add_argument("--min-severity", type=int, help="minimum CTA severity score (40+ is typically delays/disruptions)")
    sp.add_argument("--category", choices=alerts.CATEGORIES, help="filter by severity category")
    sp.add_argument("--upcoming", action="store_true", help="include alerts that have not started")
    sp.add_argument("--details", action="store_true", help="include full alert text")

    add("places", cmd_places, "List saved places and trips from config.toml / CHICAGO_TRANSIT_PLACES.")

    sp = add("init", cmd_init, "Set up home, work, your commute and the CTA timetable. Asks in a terminal, or pass the options.")
    sp.add_argument("--home", help="address, 'L' station or LAT,LON")
    sp.add_argument("--work", help="address, 'L' station or LAT,LON")
    sp.add_argument("--arrive-by", metavar="TIME", help="when to be at work, e.g. 09:00")
    sp.add_argument("--sync", action="store_true", help="also download the CTA timetable (about 50 MB)")

    sp = add(
        "snapshot",
        cmd_snapshot,
        "Commute snapshot: next 'L' trains, optional Metra, line status, disruptions, Divvy and bus.",
        aliases=("commute",),
    )
    sp.add_argument("place", nargs="?", help="saved place (default 'home'), address, station name, or LAT,LON")
    sp.add_argument("--no-divvy", action="store_true", help="omit nearby Divvy availability")
    sp.add_argument("--bus", action="store_true", help="include bus arrivals")
    mg = sp.add_mutually_exclusive_group()
    mg.add_argument("--metra", dest="metra", action="store_const", const=True, default=None, help="include Metra departures")
    mg.add_argument("--no-metra", dest="metra", action="store_const", const=False, help="omit Metra even if saved on place")
    sp.add_argument("--metra-line", help="filter Metra departures by line (e.g. BNSF, UP-N)")
    sp.add_argument("--metra-to", help="filter Metra departures by destination or inbound/outbound")
    sp.add_argument("--metra-radius", type=float, default=1500)
    sp.add_argument("--accessible", action="store_true", help="keep station elevator/accessibility alerts visible")
    sp.add_argument("--all-alerts", action="store_true", help="show all alerts instead of disruptions only")
    sp.add_argument("--divvy-radius", type=float, default=500)
    sp.add_argument("--bus-radius", type=float, default=400)
    sp.add_argument("--max", type=int, default=8, help="max 'L' arrivals")

    sp = add(
        "trip",
        cmd_trip,
        "Plan a door-to-door rail trip (CTA 'L' and Metra) with ETA, transfers, alerts and elevator/ADA check.",
        aliases=("route",),
    )
    sp.add_argument("origin", help="saved place, station (CTA or Metra), street address, or LAT,LON; alone, the name of a saved trip")
    sp.add_argument("destination", nargs="?", help="saved place, station (CTA or Metra), street address, or LAT,LON")
    when = sp.add_mutually_exclusive_group()
    when.add_argument("--depart-at", metavar="TIME", help="leave at or after: 17:30, 9am, 'tomorrow 08:00', 'fri 17:30', +30m or an ISO time")
    when.add_argument("--arrive-by", metavar="TIME", help="latest departure that still arrives by this time")
    sp.add_argument("--prefer", choices=trip.PREFERENCES, help="what to rank first (default earliest)")
    sp.add_argument("--reverse", action="store_true", help="plan the way back")
    sp.add_argument("--accessible", action="store_true", help="only use ADA stations without active elevator outages")
    sp.add_argument("--no-metra", action="store_true", help="CTA 'L' only (exclude Metra)")
    sp.add_argument("--max", type=int, default=3, help="max route options (default 3)")
    sp.add_argument("--max-walk", type=float, help="most minutes to walk to or from a station (default 20, or 2.5 km for Metra)")
    sp.add_argument("--no-alerts", action="store_true", help="skip live CTA/Metra alert and elevator checks")

    bp = add("bus", None, "CTA buses (needs CTA_BUS_API_KEY, except `bus find`).")
    bsub = bp.add_subparsers(dest="bus_command", required=True, metavar="BUS_COMMAND")
    sp = add("arrivals", cmd_bus_arrivals, "Predicted buses at stop ids.", bsub)
    sp.add_argument("stops", nargs="+")
    sp.add_argument("--route", action="append")
    sp.add_argument("--top", type=int)
    sp = add("vehicles", cmd_bus_vehicles, "Live bus positions on routes.", bsub)
    sp.add_argument("routes", nargs="*")
    sp.add_argument("--vehicle", action="append")
    add("routes", cmd_bus_routes, "All bus routes.", bsub)
    sp = add("directions", cmd_bus_directions, "Directions a route runs.", bsub)
    sp.add_argument("route")
    sp = add("stops", cmd_bus_stops, "Stops for a route and direction.", bsub)
    sp.add_argument("route")
    sp.add_argument("direction", help="Northbound, Southbound, Eastbound, Westbound (or N/S/E/W)")
    sp = add("find", cmd_bus_find, "Find bus stops by name or location from synced GTFS (no key).", bsub)
    sp.add_argument("query", nargs="?")
    sp.add_argument("--near")
    sp.add_argument("--radius", type=float, default=400)
    sp.add_argument("--limit", type=int, default=10)

    sp = add("divvy", cmd_divvy, "Divvy bikes, e-bikes and docks near a place (no key).")
    sp.add_argument("where", help="saved place, street address, station name, or LAT,LON")
    sp.add_argument("--radius", type=float, default=500)
    sp.add_argument("--limit", type=int, default=10)

    sp = add("nearby", cmd_nearby, "'L' stations, Divvy stations and bus stops near a place.")
    sp.add_argument("where", help="saved place, street address, station name, or LAT,LON")
    sp.add_argument("--radius", type=float, default=600)
    sp.add_argument("--limit", type=int, default=5)

    mp = add("metra", None, "Metra commuter rail: timetable (no key) plus live data with METRA_API_KEY.")
    msub = mp.add_subparsers(dest="metra_command", required=True, metavar="METRA_COMMAND")
    sp = add("departures", cmd_metra_departures, "Next trains from a Metra station.", msub, aliases=("dep",))
    sp.add_argument("station", help="Metra station name or stop id (Union Station, Ogilvie, Naperville, CUS, OTC)")
    sp.add_argument("--line", help="BNSF, UP-N, UP-NW, UP-W, MD-N, MD-W, ME, RI, SWS, NCS, HC")
    sp.add_argument("--to", help="destination station, or inbound/outbound")
    sp.add_argument("--max", type=int, default=8)
    sp.add_argument("--window", type=int, default=240, help="minutes ahead to look (default 240)")
    sp = add("trains", cmd_metra_trains, "Live Metra train positions (needs METRA_API_KEY).", msub)
    sp.add_argument("--line")
    sp = add("alerts", cmd_metra_alerts, "Metra service alerts (needs METRA_API_KEY).", msub)
    sp.add_argument("--line")
    sp.add_argument("--station")
    sp.add_argument("--upcoming", action="store_true", help="include alerts that have not started")
    sp.add_argument("--details", action="store_true", help="include full alert text")
    sp = add("stations", cmd_metra_stations, "Search Metra stations by name, line, or location.", msub)
    sp.add_argument("query", nargs="?")
    sp.add_argument("--near", help="saved place, street address, station name, or LAT,LON")
    sp.add_argument("--line")
    sp.add_argument("--radius", type=float, default=3000)
    sp.add_argument("--limit", type=int, default=10)

    rp = add("ridership", None, "Historical ridership from the Chicago Data Portal (no key).")
    rsub = rp.add_subparsers(dest="ridership_command", required=True, metavar="KIND")
    sp = add("station", cmd_ridership_station, "Entries at an 'L' station.", rsub)
    sp.add_argument("station")
    sp.add_argument("--from", dest="start")
    sp.add_argument("--to", dest="end")
    sp.add_argument("--monthly", action="store_true")
    sp.add_argument("--rows", action="store_true", help="include daily rows")
    sp = add("bus", cmd_ridership_bus, "Boardings on a bus route.", rsub)
    sp.add_argument("route")
    sp.add_argument("--from", dest="start")
    sp.add_argument("--to", dest="end")
    sp.add_argument("--rows", action="store_true")

    sp = add("record", cmd_record, "Poll train positions into a SQLite history database (needs CTA_TRAIN_API_KEY).")
    sp.add_argument("--interval", type=float, default=60.0, help="seconds between polls (min 15)")
    sp.add_argument("--line", action="append")
    sp.add_argument("--db")
    sp.add_argument("--polls", type=int, help="stop after this many polls")
    sp.add_argument("--quiet", action="store_true")

    hp = add("history", None, "Questions about recorded train positions.")
    hsub = hp.add_subparsers(dest="history_command", required=True, metavar="QUERY")
    sp = add("summary", cmd_history_summary, "Trains in service and delay share per line.", hsub)
    sp.add_argument("--since", default="24h")
    sp.add_argument("--until")
    sp.add_argument("--line")
    sp.add_argument("--db")
    sp = add("headways", cmd_history_headways, "Gaps between trains at a station.", hsub)
    sp.add_argument("station")
    sp.add_argument("--line", required=True)
    sp.add_argument("--since", default="24h")
    sp.add_argument("--until")
    sp.add_argument("--db")

    sp = add("sync", cmd_sync, "Refresh the 'L' station list (default) or download the CTA timetable and bus stops.")
    sp.add_argument("--stations", action="store_true")
    sp.add_argument("--gtfs", action="store_true")
    sp.add_argument("--metra", action="store_true", help="download Metra's schedule (about 400 KB; also done on first use)")

    add("doctor", cmd_doctor, "Check keys, data and connectivity.")
    add("mcp", None, "Run the MCP server on stdio.")
    return p


_COMPACT_MAP: dict[Callable[..., Any], Callable[[dict[str, Any]], Any]] = {
    cmd_stations: compact.find_station,
    cmd_arrivals: compact.train_arrivals,
    cmd_positions: compact.train_positions,
    cmd_follow: compact.follow_train,
    cmd_loop: compact.loop_status,
    cmd_status: compact.line_status,
    cmd_bus_arrivals: compact.bus_arrivals,
    cmd_bus_vehicles: compact.bus_vehicles,
    cmd_bus_stops: compact.bus_route_info,
    cmd_bus_find: compact.find_bus_stops,
    cmd_divvy: compact.divvy_near,
    cmd_nearby: compact.nearby,
    cmd_metra_departures: compact.metra_departures,
    cmd_metra_trains: compact.metra_trains,
    cmd_metra_stations: compact.metra_stations,
    cmd_ridership_station: compact.ridership_history,
    cmd_ridership_bus: compact.ridership_history,
    cmd_history_summary: compact.history_summary,
    cmd_history_headways: compact.station_headways,
    cmd_snapshot: compact.commute_snapshot,
    cmd_leave: compact.when_to_leave,
    cmd_trip: compact.plan_trip,
}


def _compact_result(func: Callable, args: argparse.Namespace, result: Any) -> Any:
    if func is cmd_alerts:
        return compact.service_alerts(result, include_details=bool(getattr(args, "details", False)))
    if func is cmd_metra_alerts:
        return compact.metra_alerts(result, include_details=bool(getattr(args, "details", False)))
    compactor = _COMPACT_MAP.get(func)
    return compactor(result) if compactor is not None else result


def _watch(args: argparse.Namespace) -> int:
    """Redraw the command's table every --interval seconds. A failed refresh is shown and retried."""
    if getattr(args, "json", False) or getattr(args, "compact", False):
        print("error: --watch prints tables; drop --json or --compact", file=sys.stderr)
        return 2
    interval = max(MIN_WATCH_S, args.interval)
    try:
        while True:
            try:
                result, formatter = args.func(args)
                text = formatter(result)
            except ChicagoTransitError as exc:
                text = f"error: {exc}"
            if sys.stdout.isatty():
                print("\x1b[2J\x1b[H", end="")
            print(_safe(text))
            print(f"\n{timeutil.now():%H:%M:%S}, refreshing every {interval} s. Ctrl-C to stop.", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        print()
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "mcp":
        from chicago_transit.mcp_server import run

        run()
        return 0
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 2
    try:
        if getattr(args, "watch", False):
            return _watch(args)
        result, formatter = func(args)
    except ChicagoTransitError as exc:
        print(_safe(f"error: {exc}"), file=sys.stderr)
        return 1
    except ValueError as exc:
        print(_safe(f"error: {exc}"), file=sys.stderr)
        return 2
    if getattr(args, "compact", False):
        print(_safe(fmt_compact_json(_compact_result(func, args, result))))
        return 0
    as_json = getattr(args, "json", False) or os.environ.get("CHICAGO_TRANSIT_JSON") == "1"
    print(_safe(fmt_json(result) if as_json else formatter(result)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
