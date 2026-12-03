"""Historical ridership from the City of Chicago Data Portal (Socrata SODA). No key needed.

Datasets (checked 2026-11-30):
- 5neh-572f  CTA - Ridership - 'L' Station Entries - Daily Totals
- t2rn-p8d7  CTA - Ridership - 'L' Station Entries - Monthly Day-Type Averages & Totals
- jyb9-n7fm  CTA - Ridership - Bus Routes - Daily Totals by Route
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from chicago_transit import net, places, stations, timeutil
from chicago_transit.errors import NotFound, UpstreamError

PORTAL = "https://data.cityofchicago.org/resource"
SERVICE = "Chicago Data Portal"
L_DAILY = "5neh-572f"
L_MONTHLY = "t2rn-p8d7"
BUS_DAILY = "jyb9-n7fm"
DAYTYPES = {"W": "weekday", "A": "saturday", "U": "sunday_holiday"}
_ROUTE = re.compile(r"^[A-Za-z0-9]{1,6}$")
MAX_ROWS = 50_000


def _query(dataset: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    data = net.get_json(f"{PORTAL}/{dataset}.json", params, ttl=3600, service=SERVICE)
    if not isinstance(data, list):
        message = data.get("message") if isinstance(data, dict) else None
        raise UpstreamError(SERVICE, str(message or "unexpected response"))
    return [r for r in data if isinstance(r, dict)]


def _latest(dataset: str, where: str, field: str) -> date | None:
    rows = _query(dataset, {"$select": f"max({field}) AS latest", "$where": where})
    value = rows[0].get("latest") if rows else None
    return date.fromisoformat(value[:10]) if isinstance(value, str) and len(value) >= 10 else None


def _window(start: str | None, end: str | None, latest: date | None, default_days: int) -> tuple[date, date]:
    end_d = timeutil.parse_date(end) if end else latest
    if end_d is None:
        raise NotFound("No ridership data is published for that selection.")
    start_d = timeutil.parse_date(start) if start else end_d - timedelta(days=default_days - 1)
    if start_d > end_d:
        raise NotFound(f"Start {start_d} is after end {end_d}.")
    return start_d, end_d


def _months_before(day: date, months: int) -> date:
    """First day of the month `months` calendar months before `day`'s month."""
    index = day.year * 12 + (day.month - 1) - months
    return date(index // 12, index % 12 + 1, 1)


def _daily_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = 0
    by_type: dict[str, list[int]] = {k: [] for k in DAYTYPES}
    for r in rows:
        rides = int(float(r.get("rides") or 0))
        total += rides
        by_type.setdefault(str(r.get("daytype")), []).append(rides)
    summary: dict[str, Any] = {"days": len(rows), "total_rides": total}
    for code, label in DAYTYPES.items():
        values = by_type.get(code) or []
        summary[f"avg_{label}"] = round(sum(values) / len(values)) if values else None
    return summary


def station(
    query: str, start: str | None = None, end: str | None = None, monthly: bool = False, include_rows: bool = False
) -> dict[str, Any]:
    """Station entries (tap-ins). Defaults to the latest 30 days (or 12 months) published."""
    found, _ = places.resolve_station(query)
    if not re.fullmatch(r"[0-9]{5}", found.map_id):  # the id comes from a synced file and goes into SoQL
        raise NotFound(f"Station id {found.map_id!r} is not a CTA map id. Run `chicago-transit sync` to refresh the station list.")
    where_station = f"station_id = '{found.map_id}'"
    if monthly:
        latest = _latest(L_MONTHLY, where_station, "month_beginning")
        start_d, end_d = _window(start, end, latest, default_days=1)
        if not start:
            start_d = _months_before(end_d, 11)
        rows = _query(
            L_MONTHLY,
            {
                "$where": f"{where_station} AND month_beginning between '{start_d}T00:00:00' and '{end_d}T23:59:59'",
                "$order": "month_beginning",
                "$limit": MAX_ROWS,
            },
        )
        months = [
            {
                "month": str(r.get("month_beginning", ""))[:7],
                "total_rides": int(float(r.get("monthtotal") or 0)),
                "avg_weekday": round(float(r.get("avg_weekday_rides") or 0)),
                "avg_saturday": round(float(r.get("avg_saturday_rides") or 0)),
                "avg_sunday_holiday": round(float(r.get("avg_sunday_holiday_rides") or 0)),
            }
            for r in rows
        ]
        return {
            "station": found.summary(),
            "from": str(start_d),
            "to": str(end_d),
            "latest_published": str(latest) if latest else None,
            "months": months,
            "notes": ["Counts are station entries (tap-ins). The Data Portal publishes them with a lag of about two months."],
        }
    latest = _latest(L_DAILY, where_station, "date")
    start_d, end_d = _window(start, end, latest, default_days=30)
    rows = _query(
        L_DAILY,
        {
            "$where": f"{where_station} AND date between '{start_d}T00:00:00' and '{end_d}T23:59:59'",
            "$order": "date",
            "$limit": MAX_ROWS,
        },
    )
    out: dict[str, Any] = {
        "station": found.summary(),
        "from": str(start_d),
        "to": str(end_d),
        "latest_published": str(latest) if latest else None,
        **_daily_summary(rows),
    }
    if include_rows:
        out["rows"] = [
            {"date": str(r.get("date", ""))[:10], "daytype": DAYTYPES.get(str(r.get("daytype")), r.get("daytype")), "rides": int(float(r.get("rides") or 0))}
            for r in rows
        ]
    out["notes"] = ["Counts are station entries (tap-ins). The Data Portal publishes them with a lag of about two months."]
    return out


def bus_route(route: str, start: str | None = None, end: str | None = None, include_rows: bool = False) -> dict[str, Any]:
    rt = route.strip().lstrip("#").upper()
    if not _ROUTE.match(rt):
        raise NotFound(f"Bus route {route!r} is not a valid route id.")
    where_route = f"route = '{rt}'"
    latest = _latest(BUS_DAILY, where_route, "date")
    start_d, end_d = _window(start, end, latest, default_days=30)
    rows = _query(
        BUS_DAILY,
        {
            "$where": f"{where_route} AND date between '{start_d}T00:00:00' and '{end_d}T23:59:59'",
            "$order": "date",
            "$limit": MAX_ROWS,
        },
    )
    out: dict[str, Any] = {
        "route": rt,
        "from": str(start_d),
        "to": str(end_d),
        "latest_published": str(latest) if latest else None,
        **_daily_summary(rows),
    }
    if include_rows:
        out["rows"] = [
            {"date": str(r.get("date", ""))[:10], "daytype": DAYTYPES.get(str(r.get("daytype")), r.get("daytype")), "rides": int(float(r.get("rides") or 0))}
            for r in rows
        ]
    out["notes"] = ["Boardings per route per day. The Data Portal publishes them with a lag of about two months."]
    return out
