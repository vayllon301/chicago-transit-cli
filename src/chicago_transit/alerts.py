"""CTA Customer Alerts and route status. No API key needed.

Docs: https://www.transitchicago.com/developers/alerts/ (checked 2026-11-30).
"""

from __future__ import annotations

import html
import re
from typing import Any

from chicago_transit import lines, net, places, stations, timeutil
from chicago_transit.errors import UpstreamError

BASE = "https://www.transitchicago.com/api/1.0"
SERVICE = "CTA Customer Alerts"
TTL = 60.0

SERVICE_TYPES = {"R": "rail line", "T": "rail station", "B": "bus route"}
MAX_MARKUP = 20_000  # the regexes below are quadratic on hostile input; real alerts are a few thousand characters

CATEGORIES: tuple[str, ...] = ("disruption", "planned", "accessibility", "info")
DISRUPTION_MIN_SEVERITY = 40
_ACCESSIBILITY_IMPACTS = ("elevator", "escalator", "accessibility")
_DISRUPTION_IMPACTS = ("delay", "disruption", "suspend", "reroute", "bypass", "shuttle", "standing", "emergency")
_PLANNED_IMPACTS = ("planned", "relocation", "boarding change", "construction", "detour", "stop change")


def _cdata(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("#cdata-section", "")
    return value if isinstance(value, str) else ""


def html_to_text(markup: str, limit: int = 2000) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", markup[:MAX_MARKUP])
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"[^\S\n]+", " ", text)  # every space but newline, so the next pattern never meets a long run
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def fetch_raw(active_only: bool = True) -> list[dict[str, Any]]:
    params = {"outputType": "JSON", "activeonly": "true" if active_only else "false"}
    data = net.get_json(f"{BASE}/alerts.aspx", params, ttl=TTL, service=SERVICE)
    root = data.get("CTAAlerts") if isinstance(data, dict) else None
    if not isinstance(root, dict):
        raise UpstreamError(SERVICE, "unexpected response shape")
    code = str(root.get("ErrorCode") or "0")
    if code not in ("0", ""):
        raise UpstreamError(SERVICE, str(root.get("ErrorMessage") or "unknown error"), code=code)
    return [a for a in net.as_list(root.get("Alert")) if isinstance(a, dict)]


def classify(alert: dict[str, Any]) -> str:
    """Classify a CTA alert into disruption, planned, accessibility, or info.

    Combines MajorAlert, SeverityScore, and Impact (with SeverityCSS as a tie-breaker) so live
    delays/suspensions/reroutes are separated cleanly from elevator outages, planned work, and
    long-running construction notes.
    """
    impact = str(alert.get("Impact") or "").strip().lower()
    css = str(alert.get("SeverityCSS") or "").strip().lower()
    major = str(alert.get("MajorAlert")) == "1"
    sev_raw = str(alert.get("SeverityScore", "")).strip()
    severity = int(sev_raw) if sev_raw.isdigit() else None

    if is_elevator(alert) or any(word in impact for word in _ACCESSIBILITY_IMPACTS):
        return "accessibility"
    if major or (severity is not None and severity >= DISRUPTION_MIN_SEVERITY):
        return "disruption"
    if "planned" not in impact and any(word in impact for word in _DISRUPTION_IMPACTS):
        return "disruption"
    if any(word in impact for word in _PLANNED_IMPACTS) or css == "planned":
        return "planned"
    return "info"


def normalize(alert: dict[str, Any], detail: bool = False) -> dict[str, Any]:
    idx = stations.index()
    services = [s for s in net.as_list((alert.get("ImpactedService") or {}).get("Service")) if isinstance(s, dict)]
    line_names: list[str] = []
    station_list: list[dict[str, str]] = []
    bus_routes: list[str] = []
    for svc in services:
        kind, sid = svc.get("ServiceType"), str(svc.get("ServiceId") or "")
        if kind == "R":
            line = lines.find(sid)
            name = line.name if line else svc.get("ServiceName") or sid
            if sid.lower() == "pexp":
                name = "Purple Express"
            if name not in line_names:
                line_names.append(name)
        elif kind == "T":
            station = idx.by_map_id.get(sid)
            station_list.append({"map_id": sid, "name": station.name if station else svc.get("ServiceName", sid)})
        elif kind == "B":
            bus_routes.append(sid)
    out: dict[str, Any] = {
        "id": alert.get("AlertId"),
        "category": classify(alert),
        "headline": alert.get("Headline"),
        "summary": alert.get("ShortDescription"),
        "impact": alert.get("Impact"),
        "severity": int(alert["SeverityScore"]) if str(alert.get("SeverityScore", "")).isdigit() else None,
        "major": str(alert.get("MajorAlert")) == "1",
        "train_tracker_affected": str(alert.get("ttim")) == "1",
        "start": timeutil.iso_cta(alert.get("EventStart")),
        "end": timeutil.iso_cta(alert.get("EventEnd")),
        "open_ended": str(alert.get("TBD")) == "1",
        "lines": line_names,
        "stations": station_list,
        "bus_routes": bus_routes,
        "url": _cdata(alert.get("AlertURL")) or None,
    }
    if detail:
        out["details"] = html_to_text(_cdata(alert.get("FullDescription")))
    return out


def _services(alert: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        (str(s.get("ServiceType")), str(s.get("ServiceId") or ""))
        for s in net.as_list((alert.get("ImpactedService") or {}).get("Service"))
        if isinstance(s, dict)
    ]


def _headline_station(alert: dict[str, Any], svcs: list[tuple[str, str]]) -> str | None:
    """The one station, on a line the alert covers, whose full name the headline contains.
    None when no station or several match (e.g. "Western ... (O'Hare Branch)"): abstain, don't guess."""
    covered = {line.code for kind, sid in svcs if kind == "R" and (line := lines.find(sid))}
    headline = str(alert.get("Headline") or "")
    found = {
        s.map_id
        for s in stations.index().stations
        if covered & set(s.lines) and re.search(rf"(?<![\w/]){re.escape(s.name)}(?![\w/])", headline)
    }
    return found.pop() if len(found) == 1 else None


def station_scope(alert: dict[str, Any], station: stations.Station) -> str | None:
    """Classify an alert relative to one station:
    - 'station': lists this station, or lists no station and names only this station in its headline
      (CTA's State/Lake closure lists only the five lines)
    - 'other_station': explicitly lists other station(s) via ServiceType 'T' and not this station,
      or lists no station and its headline is exactly another station's closure notice
    - None: line- or system-level (not restricted to explicit station ids)
    """
    svcs = _services(alert)
    station_ids = {sid for kind, sid in svcs if kind == "T"}
    if station_ids:
        return "station" if station.map_id in station_ids else "other_station"
    named = _headline_station(alert, svcs)
    if named == station.map_id:
        return "station"
    if named is not None and _is_station_closure_headline(alert, named):
        # "State/Lake Elevated Station Temporary Closure" is about State/Lake only. Anything less
        # explicit ("Trains to Howard delayed", "Brown Line delayed due to State/Lake station
        # closure") stays line-wide: abstain rather than drop a delay.
        return "other_station"
    return None


def _is_station_closure_headline(alert: dict[str, Any], map_id: str) -> bool:
    """Allowlist: the headline starts with the station's name and ends with a closure, e.g.
    "<Station> [Elevated] Station [Temporary] Closure" or "<Station> Station Closed"."""
    station = stations.index().by_map_id.get(map_id)
    if station is None:
        return False
    headline = " ".join(str(alert.get("Headline") or "").split())
    pattern = rf"{re.escape(station.name)}(?:\s+elevated)?\s+station\s+(?:temporary\s+|temporarily\s+)?(?:closure|closed)"
    return re.fullmatch(pattern, headline, re.I) is not None


def affects_station(alert: dict[str, Any], station: stations.Station) -> bool:
    """True when the alert lists the station, or lists no station but its headline names exactly
    one station on its lines (CTA's State/Lake closure lists only the five lines)."""
    return station_scope(alert, station) == "station"


def is_elevator(alert: dict[str, Any]) -> bool:
    return "elevator" in str(alert.get("Impact", "")).lower() or "elevator" in str(alert.get("Headline", "")).lower()


def alerts(
    line: str | None = None,
    station: str | None = None,
    bus_route: str | None = None,
    include_bus: bool = False,
    accessibility: bool | None = None,
    active_only: bool = True,
    detail: bool = False,
    disruptions_only: bool = False,
    min_severity: int | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """Filtered alerts. With no filters: every rail alert (add include_bus for bus alerts too)."""
    wanted_category: str | None = None
    if category is not None:
        wanted_category = category.strip().lower()
        if wanted_category not in CATEGORIES:
            raise ValueError(f"Unknown alert category {category!r}. Use one of: {', '.join(CATEGORIES)}.")
    raw = fetch_raw(active_only=active_only)
    wanted_line = lines.get(line) if line else None
    wanted_station = None
    if station:
        wanted_station, _ = places.resolve_station(station)
    selected = []
    for alert in raw:
        svcs = _services(alert)
        kinds = {k for k, _ in svcs}
        if wanted_line and not any(k == "R" and sid in wanted_line.alert_ids for k, sid in svcs):
            continue
        if wanted_station and not affects_station(alert, wanted_station):
            continue
        if bus_route and not any(k == "B" and sid.lower() == bus_route.strip().lower() for k, sid in svcs):
            continue
        if not (wanted_line or wanted_station or bus_route or include_bus) and kinds and kinds <= {"B"}:
            continue
        if accessibility is True and not is_elevator(alert):
            continue
        if accessibility is False and is_elevator(alert):
            continue
        item = normalize(alert, detail=detail)
        if disruptions_only and item["category"] != "disruption":
            continue
        if wanted_category and item["category"] != wanted_category:
            continue
        if min_severity is not None and (item["severity"] or 0) < min_severity:
            continue
        selected.append(item)
    selected.sort(key=lambda a: (-(a["severity"] or 0), a["start"] or ""))
    filters = {
        k: v
        for k, v in {
            "line": wanted_line.name if wanted_line else None,
            "station": wanted_station.name if wanted_station else None,
            "bus_route": bus_route,
            "include_bus": include_bus or None,
            "accessibility": accessibility,
            "disruptions_only": disruptions_only or None,
            "min_severity": min_severity,
            "category": wanted_category,
            "active_only": active_only,
        }.items()
        if v is not None
    }
    return {"as_of": timeutil.iso(timeutil.now()), "filters": filters, "count": len(selected), "alerts": selected}


def route_status(rail_only: bool = True) -> dict[str, Any]:
    """CTA's one-line status per route ("Normal Service", "Planned Work", "Significant Delays", ...)."""
    data = net.get_json(f"{BASE}/routes.aspx", {"outputType": "JSON"}, ttl=TTL, service=SERVICE)
    root = data.get("CTARoutes") if isinstance(data, dict) else None
    if not isinstance(root, dict):
        raise UpstreamError(SERVICE, "unexpected response shape")
    out = []
    for item in net.as_list(root.get("RouteInfo")):
        if not isinstance(item, dict):
            continue
        sid = str(item.get("ServiceId") or "")
        line = lines.find(sid)
        is_rail = line is not None and sid in line.alert_ids
        if rail_only and not is_rail:
            continue
        out.append(
            {
                "route": line.name if is_rail and line else sid,
                "name": item.get("Route"),
                "type": "rail" if is_rail else "bus",
                "status": item.get("RouteStatus"),
            }
        )
    return {"as_of": timeutil.iso_cta(root.get("TimeStamp")), "routes": out}
