"""CTA 'L' timetable from the synced static GTFS: scheduled departures without an API key.

`chicago-transit sync --gtfs` reduces the feed's 4 million stop times to the rail trips and stores
them in a small SQLite file. Everything here reads it; nothing here touches the network.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path
from typing import Any

from chicago_transit import config, lines, stations, timeutil

DB_FILE = "rail_timetable.sqlite"
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE services (service_id TEXT PRIMARY KEY, days TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL);
CREATE TABLE exceptions (service_id TEXT NOT NULL, date TEXT NOT NULL, added INTEGER NOT NULL);
CREATE TABLE trips (
  id INTEGER PRIMARY KEY, line TEXT NOT NULL, service_id TEXT NOT NULL, last_seq INTEGER NOT NULL,
  first_dep INTEGER NOT NULL, last_arr INTEGER NOT NULL
);
CREATE TABLE stop_times (
  trip INTEGER NOT NULL, seq INTEGER NOT NULL, map_id TEXT NOT NULL, stop_id TEXT NOT NULL,
  arr INTEGER NOT NULL, dep INTEGER NOT NULL, headsign TEXT,
  PRIMARY KEY (trip, seq)
) WITHOUT ROWID;
"""

# Headsigns for Train Tracker directions 1 and 5, short turns included. Others get no direction.
_HEADSIGNS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Red": (("howard",), ("95th",)),
    "Blue": (("o'hare", "jefferson park", "rosemont"), ("forest park", "uic-halsted", "racine")),
    "Brn": (("kimball",), ("loop",)),
    "G": (("harlem",), ("ashland/63rd", "cottage grove")),
    "Org": (("loop",), ("midway",)),
    "P": (("linden",), ("howard", "loop")),
    "Pink": (("loop",), ("54th",)),
    "Y": (("skokie", "dempster"), ("howard",)),
}

_lock = threading.Lock()
_services: tuple[tuple[str, int, int], list[tuple[str, str, str, str]], dict[str, dict[str, bool]]] | None = None


@dataclass(frozen=True)
class RailStop:
    seq: int
    map_id: str
    stop_id: str
    arr: int
    dep: int
    headsign: str


@dataclass(frozen=True)
class Ride:
    departure: datetime  # UTC
    arrival: datetime  # UTC
    headsign: str


def path() -> Path:
    return config.data_dir() / "gtfs" / DB_FILE


def available() -> bool:
    return path().exists()


def reset() -> None:
    global _services
    with _lock:
        _services = None


def _gtfs_date(value: str | None) -> str | None:
    try:
        return datetime.strptime((value or "").strip(), "%Y%m%d").strftime("%Y%m%d")
    except ValueError:
        return None


def write(
    trips: dict[str, tuple[str, str]],
    stop_times: dict[str, list[RailStop]],
    calendar: Iterable[dict[str, str]],
    calendar_dates: Iterable[dict[str, str]],
) -> int:
    """Store rail trips ({trip_id: (line_code, service_id)}) and their stops. Returns the trip count."""
    used = {service for _, service in trips.values()}
    week = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    service_rows = []
    for row in calendar:
        sid, start, end = (row.get("service_id") or "").strip(), _gtfs_date(row.get("start_date")), _gtfs_date(row.get("end_date"))
        if sid in used and start and end:
            service_rows.append((sid, "".join("1" if (row.get(d) or "").strip() == "1" else "0" for d in week), start, end))
    exception_rows = []
    for row in calendar_dates:
        sid, day = (row.get("service_id") or "").strip(), _gtfs_date(row.get("date"))
        if sid in used and day:
            exception_rows.append((sid, day, int((row.get("exception_type") or "").strip() == "1")))
    if not service_rows and not exception_rows:
        return 0

    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{DB_FILE}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    count = 0
    try:
        conn = sqlite3.connect(tmp)
        try:
            conn.executescript(_SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.executemany("INSERT OR REPLACE INTO services VALUES (?, ?, ?, ?)", service_rows)
            conn.executemany("INSERT INTO exceptions VALUES (?, ?, ?)", exception_rows)
            for trip_id, stops in stop_times.items():
                if len(stops) < 2 or trip_id not in trips:
                    continue
                count += 1
                line, service = trips[trip_id]
                conn.execute(
                    "INSERT INTO trips VALUES (?, ?, ?, ?, ?, ?)",
                    (count, line, service, max(s.seq for s in stops), min(s.dep for s in stops), max(s.arr for s in stops)),
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO stop_times VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(count, s.seq, s.map_id, s.stop_id, s.arr, s.dep, s.headsign) for s in stops],
                )
            conn.execute("CREATE INDEX by_station ON stop_times (map_id, dep)")
            conn.commit()
        finally:
            conn.close()
        reset()
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return count


def _connect() -> sqlite3.Connection | None:
    if not available():
        return None
    try:
        conn = sqlite3.connect(f"{path().resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
            return conn
    except sqlite3.Error:
        pass
    conn.close()
    return None


def _load_services() -> tuple[list[tuple[str, str, str, str]], dict[str, dict[str, bool]]]:
    """(calendar rows, {YYYYMMDD: {service_id: added}}), cached until a sync, here or in another
    process, replaces the database file."""
    global _services
    try:
        stat = path().stat()
    except OSError:
        return [], {}
    key = (str(path()), stat.st_ino, stat.st_mtime_ns)
    with _lock:
        if _services is not None and _services[0] == key:
            return _services[1], _services[2]
        conn = _connect()
        if conn is None:
            return [], {}
        try:
            rows = conn.execute("SELECT service_id, days, start, end FROM services").fetchall()
            by_date: dict[str, dict[str, bool]] = {}
            for sid, day, added in conn.execute("SELECT service_id, date, added FROM exceptions"):
                by_date.setdefault(day, {})[sid] = bool(added)
        except sqlite3.Error:
            return [], {}
        finally:
            conn.close()
        _services = (key, rows, by_date)
        return rows, by_date


def valid_range() -> tuple[date, date] | None:
    """First and last calendar dates the synced timetable describes."""
    rows, _ = _load_services()
    if not rows:
        return None
    return (
        datetime.strptime(min(r[2] for r in rows), "%Y%m%d").date(),
        datetime.strptime(max(r[3] for r in rows), "%Y%m%d").date(),
    )


def covers(when: datetime) -> bool:
    span = valid_range()
    return span is not None and span[0] <= when.astimezone(timeutil.CHICAGO).date() <= span[1]


def _active_services(day: date) -> list[str]:
    rows, exceptions = _load_services()
    key = day.strftime("%Y%m%d")
    active = {sid for sid, days, start, end in rows if start <= key <= end and days[day.weekday()] == "1"}
    for sid, added in exceptions.get(key, {}).items():
        active.add(sid) if added else active.discard(sid)
    return sorted(active)


def service_start(day: date) -> datetime:
    """GTFS times count from noon minus 12 hours (midnight except on DST days), in UTC."""
    return datetime.combine(day, dtime(12), tzinfo=timeutil.CHICAGO).astimezone(timezone.utc) - timedelta(hours=12)


def _windows(start: datetime, minutes: float) -> list[tuple[datetime, list[str], int, int]]:
    """(service day start, active services, from_second, to_second) for each service day in the window.
    The previous day is included because its late trips run past 24:00."""
    start_utc = start.astimezone(timezone.utc)
    end_utc = start_utc + timedelta(minutes=minutes)
    out = []
    day = start.astimezone(timeutil.CHICAGO).date() - timedelta(days=1)
    while service_start(day) <= end_utc:
        base = service_start(day)
        lo, hi = int((start_utc - base).total_seconds()), int((end_utc - base).total_seconds())
        services = _active_services(day)
        if services and hi >= 0:
            out.append((base, services, lo, hi))
        day += timedelta(days=1)
    return out


def _marks(values: list[str]) -> str:
    return ",".join("?" * len(values))


def next_rides(
    line: str, from_id: str, to_id: str, earliest: datetime,
    *, window_minutes: float = 120, limit: int = 2, max_ride_minutes: float | None = None,
) -> list[Ride]:
    """Trains from one station to another on one line, soonest arrival first. A train that leaves
    earlier but arrives no sooner than another one is dropped, so each ride is worth taking.
    max_ride_minutes drops trains that reach the station the long way, around the Loop and back."""
    conn = _connect()
    if conn is None:
        return []
    found: list[Ride] = []
    try:
        for base, services, lo, hi in _windows(earliest, window_minutes):
            rows = conn.execute(
                "SELECT a.dep, MIN(b.arr), a.headsign FROM stop_times a JOIN trips t ON t.id = a.trip "
                "JOIN stop_times b ON b.trip = a.trip AND b.seq > a.seq "
                f"WHERE a.map_id = ? AND a.dep BETWEEN ? AND ? AND t.line = ? AND t.service_id IN ({_marks(services)}) "
                "AND b.map_id = ? GROUP BY a.trip, a.seq",
                (from_id, lo, hi, line, *services, to_id),
            )
            found.extend(
                Ride(base + timedelta(seconds=d), base + timedelta(seconds=a), h or "")
                for d, a, h in rows
                if max_ride_minutes is None or a - d <= max_ride_minutes * 60
            )
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    found.sort(key=lambda r: (r.arrival, -r.departure.timestamp()))
    kept: list[Ride] = []
    for ride in found:
        if not kept or ride.departure > kept[-1].departure:
            kept.append(ride)
            if len(kept) == limit:
                break
    return kept


def running_lines(start: datetime, *, window_minutes: float = 120) -> set[str]:
    """Codes of the lines with a train running at some point in the window."""
    conn = _connect()
    if conn is None:
        return set()
    out: set[str] = set()
    try:
        for _, services, lo, hi in _windows(start, window_minutes):
            out.update(
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT line FROM trips WHERE service_id IN ({_marks(services)}) AND last_arr >= ? AND first_dep <= ?",
                    (*services, lo, hi),
                )
            )
    except sqlite3.Error:
        return set()
    finally:
        conn.close()
    return out


def served_stations(when: datetime) -> set[str]:
    """Stations where some train stops in the 24 hours around `when`. Trips skip closed stations."""
    conn = _connect()
    if conn is None:
        return set()
    out: set[str] = set()
    try:
        for _, services, lo, hi in _windows(when - timedelta(hours=4), 24 * 60):
            out.update(
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT s.map_id FROM stop_times s JOIN trips t ON t.id = s.trip "
                    f"WHERE t.service_id IN ({_marks(services)}) AND s.dep BETWEEN ? AND ?",
                    (*services, lo, hi),
                )
            )
    except sqlite3.Error:
        return set()
    finally:
        conn.close()
    return out


def _direction(line: lines.Line, headsign: str) -> str | None:
    text = headsign.lower()
    for code, words in zip(("1", "5"), _HEADSIGNS[line.code]):
        if any(w in text for w in words):
            return line.direction(code)
    return None


def arrivals(
    map_id: str, *, stop_id: str | None = None, line: str | None = None, now: datetime | None = None,
    window_minutes: float = 60, limit: int | None = None,
) -> list[dict[str, Any]]:
    """Scheduled departures in the shape of `train.arrivals` rows (live=false)."""
    start = timeutil.resolve_now(now)
    conn = _connect()
    if conn is None:
        return []
    idx = stations.index()
    station = idx.by_map_id.get(map_id)
    rows: list[tuple[datetime, str, str, str]] = []
    try:
        for base, services, lo, hi in _windows(start, window_minutes):
            for dep, code, sid, headsign in conn.execute(
                "SELECT s.dep, t.line, s.stop_id, s.headsign FROM stop_times s JOIN trips t ON t.id = s.trip "
                f"WHERE s.map_id = ? AND s.dep BETWEEN ? AND ? AND t.service_id IN ({_marks(services)}) AND s.seq < t.last_seq",
                (map_id, lo, hi, *services),
            ):
                if (line is None or code == line) and (stop_id is None or sid == stop_id):
                    rows.append((base + timedelta(seconds=dep), code, sid, headsign or ""))
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    rows.sort()
    out = []
    for dep, code, sid, headsign in rows[:limit]:
        line_obj, stop = lines.get(code), idx.by_stop_id.get(sid)
        minutes = max(0, round((dep - start.astimezone(timezone.utc)).total_seconds() / 60))
        out.append(
            {
                "line": line_obj.name,
                "run": None,
                "destination": headsign or None,
                "direction": _direction(line_obj, headsign),
                "station": station.name if station else None,
                "map_id": map_id,
                "stop_id": sid,
                "platform": stop.name if stop else None,
                "arrival": timeutil.iso(dep.astimezone(timeutil.CHICAGO)),
                "minutes": minutes,
                "status": f"{minutes} min (scheduled)",
                "due": False,
                "live": False,
                "delayed": False,
                "schedule_fault": False,
                **({"track": stop.loop_track} if stop and stop.loop_track else {}),
            }
        )
    return out
