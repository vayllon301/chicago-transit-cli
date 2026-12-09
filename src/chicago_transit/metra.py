"""Metra commuter rail: stations and timetable from Metra's static GTFS; live delays,
cancellations, train positions and alerts from Metra's GTFS-Realtime feeds.

Static schedule: https://schedules.metrarail.com/gtfs/schedule.zip, no key, about 400 KB
(checked 2026-12-04). It is downloaded on first use and refreshed once a day.
Realtime: https://gtfspublic.metrarr.com/gtfs/public/{tripupdates,positions,alerts}, protobuf,
needs METRA_API_KEY (sent as a bearer token; every endpoint answers 403 without one).
Per Metra, a trip that should be running but has no trip update is running on schedule.
"""

from __future__ import annotations

import csv
import io
import json
import re
import shutil
import tempfile
import threading
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path
from typing import Any, Callable

from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2 as rt

from chicago_transit import config, geo, net, timeutil
from chicago_transit.errors import Ambiguous, ChicagoTransitError, MissingAPIKey, NotFound, UpstreamError

STATIC_URL = "https://schedules.metrarail.com/gtfs/schedule.zip"
RT_BASE = "https://gtfspublic.metrarr.com/gtfs/public/"
SERVICE = "Metra GTFS"
RT_SERVICE = "Metra GTFS-Realtime"
# The realtime host sits behind an Azure Application Gateway that answers 403 to any User-Agent
# without a full browser token sequence (checked 2026-12-09: curl, python-httpx and our default
# all refused, with or without a key). Keep the project name in it so Metra can still identify us.
RT_USER_AGENT = (
    f"Mozilla/5.0 (compatible; {net.USER_AGENT}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
)
KEEP = ("stops.txt", "routes.txt", "trips.txt", "stop_times.txt", "calendar.txt", "calendar_dates.txt")
MAX_MEMBER_BYTES = 64 * 1024 * 1024  # stop_times.txt is about 5 MB; a bounded read stops a zip bomb
STATIC_MAX_AGE = timedelta(hours=24)
PRUNE_AFTER = 3600.0  # seconds; younger gen-* folders may be another process's download or publish
RT_TTL = 30.0  # Metra's feeds refresh about every 30 s; polling faster only spends quota

INBOUND = 1  # direction_id 1 is toward downtown Chicago (every Union Station/OTC/Millennium/LaSalle trip)

# Common names for the four downtown terminals and stations whose GTFS names are awkward.
STATION_ALIASES = {
    "union station": "CUS",
    "union": "CUS",
    "chicago union station": "CUS",
    "cus": "CUS",
    "ogilvie": "OTC",
    "ogilvie transportation center": "OTC",
    "ogilvie station": "OTC",
    "otc": "OTC",
    "chicago otc": "OTC",
    "lasalle": "LSS",
    "la salle": "LSS",
    "lasalle street": "LSS",
    "la salle street": "LSS",
    "millennium": "MILLENNIUM",
    "millennium station": "MILLENNIUM",
    "randolph": "MILLENNIUM",
    "van buren": "VANBUREN",
    "ohare": "OHARE",
}

# Unambiguous downtown Metra terminal names (excludes "lasalle"/"randolph", which match CTA 'L' stations).
TERMINAL_ALIASES: frozenset[str] = (
    frozenset(
        k
        for k, v in STATION_ALIASES.items()
        if v in {"CUS", "OTC", "LSS", "MILLENNIUM"} and k not in {"lasalle", "la salle", "randolph"}
    )
    | {"lss"}
)


def is_terminal_alias(text: str) -> bool:
    return _norm(text) in TERMINAL_ALIASES

LINE_ALIASES = {
    "bnsf": "BNSF",
    "burlington": "BNSF",
    "burlingtonnorthern": "BNSF",
    "hc": "HC",
    "heritage": "HC",
    "heritagecorridor": "HC",
    "mdn": "MD-N",
    "milwaukeenorth": "MD-N",
    "milwaukeedistrictnorth": "MD-N",
    "mdw": "MD-W",
    "milwaukeewest": "MD-W",
    "milwaukeedistrictwest": "MD-W",
    "me": "ME",
    "electric": "ME",
    "metraelectric": "ME",
    "ncs": "NCS",
    "northcentral": "NCS",
    "northcentralservice": "NCS",
    "ri": "RI",
    "rockisland": "RI",
    "sws": "SWS",
    "southwest": "SWS",
    "southwestservice": "SWS",
    "upn": "UP-N",
    "upnorth": "UP-N",
    "upnorthwest": "UP-NW",
    "upwest": "UP-W",
    "mdnorth": "MD-N",
    "mdwest": "MD-W",
    "unionpacificnorth": "UP-N",
    "upnw": "UP-NW",
    "unionpacificnorthwest": "UP-NW",
    "upw": "UP-W",
    "unionpacificwest": "UP-W",
}

_STOP_STATUS = {0: "arriving at", 1: "stopped at", 2: "heading to"}


# -- static schedule --------------------------------------------------------------------------


def metra_dir() -> Path:
    """Holds one folder per published schedule (gen-*) and a `current` file naming the live one."""
    return config.data_dir() / "metra"


_GEN = re.compile(r"^gen-[A-Za-z0-9_]+$")


def _current_dir() -> Path | None:
    try:
        name = (metra_dir() / "current").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return metra_dir() / name if _GEN.match(name) else None


def available() -> bool:
    folder = _current_dir()
    return folder is not None and all((folder / name).exists() for name in KEEP)


def _meta() -> dict[str, Any]:
    folder = _current_dir()
    if folder is None:
        return {}
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def sync() -> dict[str, Any]:
    """Download Metra's static GTFS, keep the tables this module reads, and publish it.

    Each download goes to its own gen-* folder; switching the one-line `current` file with an
    atomic rename publishes it, so readers see the old schedule or the new one, never neither.
    Afterwards, generations other than the current one and this one are removed once they are
    more than an hour old (PRUNE_AFTER), so another process's download or a reader still
    loading an older copy is left alone.
    """
    root = metra_dir()
    root.mkdir(parents=True, exist_ok=True)
    gen = Path(tempfile.mkdtemp(prefix="gen-", dir=root))
    published = False
    try:
        zip_path = gen / "schedule.zip"
        headers = net.download(STATIC_URL, zip_path, service=SERVICE)
        try:
            with zipfile.ZipFile(zip_path) as zf:
                names = {Path(n).name: n for n in zf.namelist()}
                missing = [n for n in KEEP if n not in names]
                if missing:
                    raise UpstreamError(SERVICE, f"the schedule zip has no {', '.join(missing)}")
                for name in KEEP:
                    with zf.open(names[name]) as member:
                        data = member.read(MAX_MEMBER_BYTES + 1)
                    if len(data) > MAX_MEMBER_BYTES:
                        raise UpstreamError(SERVICE, f"{name} in the schedule zip is too large")
                    (gen / name).write_bytes(data)
        except zipfile.BadZipFile:
            raise UpstreamError(SERVICE, "the schedule download was not a zip file") from None
        zip_path.unlink()
        meta = {
            "source": STATIC_URL,
            "last_modified": headers.get("last-modified"),
            "synced_at": timeutil.iso(timeutil.now()),
        }
        (gen / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
        _load_checked(gen)  # refuse a schedule that would not parse, before it is published
        pointer = gen / "current.tmp"
        pointer.write_text(gen.name, encoding="utf-8")
        pointer.replace(root / "current")
        published = True
    finally:
        if not published:
            shutil.rmtree(gen, ignore_errors=True)
    _prune(root, gen)
    reset()
    idx = index()
    return {"path": str(gen), **meta, "stations": len(idx.stops), "trips": len(idx.trips)}


def _prune(root: Path, own: Path) -> None:
    """Remove old generations. Re-reads `current` now (another process may have published since),
    and leaves anything younger than PRUNE_AFTER alone: it may be a download in progress or a
    schedule a reader is still loading."""
    current = _current_dir()
    keep = {own.name} | ({current.name} if current is not None else set())
    cutoff = timeutil.now().timestamp() - PRUNE_AFTER
    for old in root.glob("gen-*"):
        try:
            if old.name not in keep and old.stat().st_mtime < cutoff:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            continue


def _load_checked(folder: Path) -> _Index:
    try:
        return _Index.load(folder)
    except (OSError, UnicodeDecodeError, csv.Error, KeyError) as exc:
        raise UpstreamError(SERVICE, f"could not read the schedule ({type(exc).__name__})") from None


RETRY_AFTER = timedelta(minutes=10)
_last_failure: datetime | None = None


def ensure_static() -> list[str]:
    """Make sure a schedule is on disk, refreshing it when older than a day. Returns notes."""
    global _last_failure
    meta = _meta() if available() else {}
    try:
        synced = timeutil.parse_when(meta["synced_at"]) if isinstance(meta.get("synced_at"), str) else None
    except ValueError:
        synced = None
    now = timeutil.now()
    if available() and synced is not None and now - synced < STATIC_MAX_AGE:
        return []
    stale_note = [f"Could not refresh Metra's schedule; using the copy from {meta.get('synced_at', 'an unknown date')}."]
    if available() and _last_failure is not None and now - _last_failure < RETRY_AFTER:
        return stale_note
    try:
        sync()
        _last_failure = None
        return []
    except (ChicagoTransitError, OSError) as exc:
        _last_failure = now
        if not available():
            raise UpstreamError(SERVICE, f"could not download Metra's schedule ({exc})") from None
        return stale_note


def _int(value: str, default: int = 0) -> int:
    try:
        return int(value.strip())
    except (ValueError, AttributeError):
        return default


def _read(folder: Path, name: str) -> list[dict[str, str]]:
    text = (folder / name).read_text(encoding="utf-8-sig")
    rows = csv.DictReader(io.StringIO(text), skipinitialspace=True)
    return [
        {k.strip(): (v or "").strip() for k, v in row.items() if isinstance(k, str) and not isinstance(v, list)}
        for row in rows
    ]


def _norm(text: str) -> str:
    text = text.casefold().replace("&", " and ").replace("'", "")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = re.sub(r"\b(station|stn)\b", " ", text)
    text = re.sub(r"\bst\b", "street", text)
    return " ".join(text.split())


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.casefold())


_TRAIN_NO = re.compile(r"^[A-Z-]+_[A-Z]+(\d+)")


def train_number(trip_id: str) -> str | None:
    """Metra trip ids read like BNSF_BN1200_V4_A: the public train number is 1200."""
    match = _TRAIN_NO.match(trip_id or "")
    return match.group(1) if match else None


@dataclass
class Stop:
    stop_id: str
    name: str
    lat: float
    lon: float
    zone: str
    accessible: bool | None
    lines: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "stop_id": self.stop_id,
            "name": self.name,
            "descriptive_name": f"{self.name} ({', '.join(self.lines)})",
            "lines": list(self.lines),
            "zone": self.zone,
            "accessible": self.accessible,
            "lat": self.lat,
            "lon": self.lon,
        }


@dataclass
class StopTime:
    stop_id: str
    seq: int
    arrival: int
    departure: int
    pickup: int
    dropoff: int


@dataclass
class Trip:
    trip_id: str
    route: str
    service: str
    headsign: str
    direction: int | None
    times: list[StopTime] = field(default_factory=list)


class _Index:
    def __init__(self) -> None:
        self.stops: dict[str, Stop] = {}
        self.routes: dict[str, dict[str, str]] = {}
        self.trips: dict[str, Trip] = {}
        self.by_stop: dict[str, list[tuple[str, int]]] = {}
        self.calendar: dict[str, tuple[tuple[bool, ...], date, date]] = {}
        self.exceptions: dict[date, dict[str, int]] = {}

    @classmethod
    def load(cls, folder: Path) -> _Index:
        idx = cls()
        for r in _read(folder, "routes.txt"):
            if r.get("route_id"):
                idx.routes[r["route_id"]] = {
                    "name": r.get("route_long_name") or r["route_id"],
                    "color": r.get("route_color", ""),
                }
        for r in _read(folder, "stops.txt"):
            lat, lon = geo.to_float(r.get("stop_lat")), geo.to_float(r.get("stop_lon"))
            if not r.get("stop_id") or lat is None or lon is None:
                continue
            wb = r.get("wheelchair_boarding", "")
            idx.stops[r["stop_id"]] = Stop(
                r["stop_id"], r.get("stop_name") or r["stop_id"], lat, lon, r.get("zone_id", ""),
                True if wb == "1" else False if wb == "2" else None,
            )
        for r in _read(folder, "trips.txt"):
            if r.get("trip_id") and r.get("route_id"):
                direction = r.get("direction_id", "")
                idx.trips[r["trip_id"]] = Trip(
                    r["trip_id"], r["route_id"], r.get("service_id", ""), r.get("trip_headsign", ""),
                    int(direction) if direction in ("0", "1") else None,
                )
        for r in _read(folder, "stop_times.txt"):
            trip = idx.trips.get(r.get("trip_id", ""))
            if trip is None or r.get("stop_id") not in idx.stops:
                continue
            arr, dep = timeutil.parse_gtfs_seconds(r.get("arrival_time")), timeutil.parse_gtfs_seconds(r.get("departure_time"))
            if arr is None and dep is None:
                continue
            trip.times.append(StopTime(
                r["stop_id"], _int(r.get("stop_sequence", "")),
                arr if arr is not None else dep,  # type: ignore[arg-type]
                dep if dep is not None else arr,  # type: ignore[arg-type]
                _int(r.get("pickup_type", "")), _int(r.get("drop_off_type", "")),
            ))
        lines: dict[str, set[str]] = {}
        for trip in idx.trips.values():
            trip.times.sort(key=lambda st: st.seq)
            for i, st in enumerate(trip.times):
                idx.by_stop.setdefault(st.stop_id, []).append((trip.trip_id, i))
                lines.setdefault(st.stop_id, set()).add(trip.route)
        for stop_id, routes in lines.items():
            idx.stops[stop_id].lines = sorted(routes)
        for r in _read(folder, "calendar.txt"):
            try:
                start = datetime.strptime(r["start_date"], "%Y%m%d").date()
                end = datetime.strptime(r["end_date"], "%Y%m%d").date()
            except (KeyError, ValueError):
                continue
            days = tuple(r.get(d) == "1" for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))
            idx.calendar[r.get("service_id", "")] = (days, start, end)
        for r in _read(folder, "calendar_dates.txt"):
            try:
                d = datetime.strptime(r["date"], "%Y%m%d").date()
            except (KeyError, ValueError):
                continue
            idx.exceptions.setdefault(d, {})[r.get("service_id", "")] = _int(r.get("exception_type", ""))
        if not idx.stops or not idx.trips or not idx.by_stop:
            raise UpstreamError(SERVICE, "the schedule has no stations, trips or stop times")
        if not idx.calendar and not idx.exceptions:
            raise UpstreamError(SERVICE, "the schedule has no service calendar")
        return idx

    def active_services(self, d: date) -> set[str]:
        active = {sid for sid, (days, start, end) in self.calendar.items() if start <= d <= end and days[d.weekday()]}
        for sid, kind in self.exceptions.get(d, {}).items():
            if kind == 1:
                active.add(sid)
            elif kind == 2:
                active.discard(sid)
        return active

    def line_name(self, route: str) -> str:
        return self.routes.get(route, {}).get("name", route)

    def resolve_line(self, line: str) -> str:
        key = _key(line)
        for route in self.routes:
            if _key(route) == key or _key(self.routes[route]["name"]) == key:
                return route
        if key in LINE_ALIASES and LINE_ALIASES[key] in self.routes:
            return LINE_ALIASES[key]
        known = ", ".join(f"{r} ({self.routes[r]['name']})" for r in sorted(self.routes))
        raise NotFound(f"No Metra line {line!r}. Lines: {known}.")

    def match_stations(self, query: str, route: str | None = None) -> list[Stop]:
        q = query.strip()
        if not q:
            return []
        if q.upper() in self.stops:
            return [self.stops[q.upper()]]
        n = _norm(q)
        alias = STATION_ALIASES.get(n)
        if alias in self.stops:
            return [self.stops[alias]]
        pool = [s for s in self.stops.values() if route is None or route in s.lines]
        exact = [s for s in pool if _norm(s.name) == n]
        if exact:
            return exact
        tokens = n.split()
        return [
            s for s in pool
            if tokens and all(any(w.startswith(t) for w in _norm(s.name).split()) for t in tokens)
        ]

    def resolve_station(self, query: str, route: str | None = None) -> Stop:
        found = self.match_stations(query, route)
        if len(found) == 1:
            return found[0]
        on = f" on {route}" if route else ""
        if not found:
            raise NotFound(
                f"No Metra station matches {query!r}{on}. Search with `chicago-transit metra stations` "
                "or the find_metra_station tool."
            )
        raise Ambiguous(
            f"{query!r} matches {len(found)} Metra stations{on}; pass a stop id or a line.",
            [s.summary() for s in sorted(found, key=lambda s: s.name)[:8]],
        )

    def nearest(
        self,
        lat: float,
        lon: float,
        *,
        route: str | None = None,
        radius_m: float | None = None,
        accessible_only: bool = False,
        limit: int | None = None,
    ) -> list[tuple[Stop, float]]:
        scored = [
            (s, geo.distance_m(lat, lon, s.lat, s.lon))
            for s in self.stops.values()
            if (route is None or route in s.lines) and not (accessible_only and s.accessible is False)
        ]
        if radius_m is not None:
            scored = [item for item in scored if item[1] <= radius_m]
        scored.sort(key=lambda item: item[1])
        return scored[:limit] if limit is not None else scored


_index: _Index | None = None
_index_gen: Any = None
_lock = threading.Lock()


def reset() -> None:
    global _index, _index_gen, _last_failure
    with _lock:
        _index = None
        _index_gen = None
        _last_failure = None


def index() -> _Index:
    """The parsed schedule, reloaded when another process publishes a newer copy."""
    global _index, _index_gen
    with _lock:
        for attempt in range(2):
            folder = _current_dir()
            if folder is None or not available():
                raise NotFound("Metra's schedule is not downloaded. Run `chicago-transit sync --metra`.")
            if _index is not None and folder.name == _index_gen:
                return _index
            try:
                _index = _load_checked(folder)
                _index_gen = folder.name
                return _index
            except UpstreamError:
                if attempt or _current_dir() == folder:
                    raise  # broken for real, not a concurrent publish swapping it out
        raise AssertionError("unreachable")


def _service_start(d: date) -> datetime:
    """GTFS times count from noon minus 12 hours (midnight except on DST days), in UTC."""
    noon = datetime.combine(d, dtime(12), tzinfo=timeutil.CHICAGO).astimezone(timezone.utc)
    return noon - timedelta(hours=12)


def _local(dt: datetime) -> str | None:
    return timeutil.iso(dt.astimezone(timeutil.CHICAGO))


# -- realtime ---------------------------------------------------------------------------------


def _feed(name: str) -> rt.FeedMessage:
    key = config.metra_key()
    if not key:
        raise MissingAPIKey("Metra realtime", config.METRA_KEY_ENV, config.METRA_KEY_URL)
    try:
        body = net.get_bytes(RT_BASE + name, headers={"Authorization": f"Bearer {key}", "User-Agent": RT_USER_AGENT}, ttl=RT_TTL, service=RT_SERVICE)
    except UpstreamError as exc:
        if "HTTP 401" in str(exc) or "HTTP 403" in str(exc):
            raise UpstreamError(RT_SERVICE, f"the key in {config.METRA_KEY_ENV} was refused") from None
        raise
    msg = rt.FeedMessage()
    try:
        msg.ParseFromString(body)
    except DecodeError:
        raise UpstreamError(RT_SERVICE, "response was not a GTFS-Realtime feed") from None
    return msg


def fetch_trip_updates() -> tuple[dict[tuple[str, str], rt.TripUpdate], dict[str, rt.TripUpdate], str | None]:
    """Fetch Metra GTFS-Realtime trip updates partitioned into dated {(trip_id, start_date)} and undated {trip_id}."""
    msg = _feed("tripupdates")
    dated: dict[tuple[str, str], rt.TripUpdate] = {}
    undated: dict[str, rt.TripUpdate] = {}
    for entity in msg.entity:
        if entity.HasField("trip_update") and entity.trip_update.trip.trip_id:
            tu = entity.trip_update
            if tu.trip.start_date:
                dated[(tu.trip.trip_id, tu.trip.start_date)] = tu
            else:
                undated[tu.trip.trip_id] = tu
    return dated, undated, _feed_time(msg)


def _feed_time(msg: rt.FeedMessage) -> str | None:
    ts = msg.header.timestamp if msg.header.HasField("timestamp") else 0
    return timeutil.iso(timeutil.from_unix(ts)) if ts else None


def _text(translated: rt.TranslatedString) -> str:
    best = ""
    for tr in translated.translation:
        if tr.language in ("", "en", "EN", "en-US"):
            return tr.text.strip()
        best = best or tr.text.strip()
    return best


def _event_time(event: rt.TripUpdate.StopTimeEvent, scheduled: datetime) -> datetime | None:
    if event.HasField("time") and event.time > 0:
        return datetime.fromtimestamp(event.time, tz=timezone.utc)
    if event.HasField("delay"):
        return scheduled + timedelta(seconds=event.delay)
    return None


def _realtime_skips(trip: Trip, tu: rt.TripUpdate | None) -> set[str]:
    """Stop ids a running trip skips, whether the update names the stop by id or by sequence."""
    if tu is None or tu.trip.schedule_relationship == rt.TripDescriptor.CANCELED:
        return set()  # cancellation takes precedence; the caller reports the canceled trip
    by_seq = {st.seq: st.stop_id for st in trip.times}
    skips = set()
    for stu in tu.stop_time_update:
        if stu.schedule_relationship != rt.TripUpdate.StopTimeUpdate.SKIPPED:
            continue
        if stu.stop_id:
            skips.add(stu.stop_id)
        elif stu.HasField("stop_sequence") and stu.stop_sequence in by_seq:
            skips.add(by_seq[stu.stop_sequence])
    return skips


NO_DATA = "no_data"
SKIPPED = "skipped"


def _stu_event(stu: rt.TripUpdate.StopTimeUpdate, st: StopTime, base: datetime) -> tuple[str, int, datetime] | None:
    for name, sched in (("departure", st.departure), ("arrival", st.arrival)):
        if stu.HasField(name):
            when = _event_time(getattr(stu, name), base + timedelta(seconds=sched))
            if when is not None:
                return name, sched, when
    return None


def _expected(trip: Trip, i: int, base: datetime, tu: rt.TripUpdate) -> tuple[datetime | None, str | None]:
    """Expected departure (UTC) at stop i, or None with a reason: SKIPPED, NO_DATA, or None
    (no estimate at all, which Metra says means on schedule)."""
    position = {st.stop_id: j for j, st in enumerate(trip.times)}
    sr = rt.TripUpdate.StopTimeUpdate
    delay: float | None = tu.delay if tu.HasField("delay") else None
    nodata = False
    for stu in tu.stop_time_update:
        j = position.get(stu.stop_id) if stu.stop_id else None
        if j is None and stu.HasField("stop_sequence"):
            j = next((k for k, st in enumerate(trip.times) if st.seq == stu.stop_sequence), None)
        if j is None or j > i:
            continue
        st = trip.times[j]
        if stu.schedule_relationship == sr.NO_DATA:
            delay, nodata = None, True
            if j == i:
                return None, NO_DATA
            continue
        if j == i and stu.schedule_relationship == sr.SKIPPED:
            return None, SKIPPED
        ev = _stu_event(stu, st, base)
        if ev is None:
            continue
        name, sched, when = ev
        if j == i:
            return (when + timedelta(seconds=st.departure - st.arrival) if name == "arrival" else when), None
        delay = (when - (base + timedelta(seconds=sched))).total_seconds()
        nodata = False
    if delay is None:
        return None, NO_DATA if nodata else None
    return base + timedelta(seconds=trip.times[i].departure + delay), None


def _service_days(start_utc: datetime, end_utc: datetime) -> list[date]:
    first = (start_utc - LOOKBACK).astimezone(timeutil.CHICAGO).date() - timedelta(days=1)
    last = end_utc.astimezone(timeutil.CHICAGO).date()
    return [first + timedelta(days=k) for k in range((last - first).days + 1)]


def _status(canceled: bool, skipped: bool, live: bool, delay_min: int | None) -> str:
    if canceled:
        return "canceled"
    if skipped:
        return "skips this stop"
    if not live:
        return "scheduled"
    if delay_min is None or abs(delay_min) < 1:
        return "on time"
    return f"{delay_min} min late" if delay_min > 0 else f"{-delay_min} min early"


# -- public queries ---------------------------------------------------------------------------


def _to_filter(idx: _Index, to: str | None) -> Callable[[Trip, int, set[str]], bool] | None:
    """Predicate on (trip, boarding index, stops skipped in realtime)."""
    if not to or not to.strip():
        return None
    n = _norm(to)
    if n in ("inbound", "in", "chicago", "downtown", "loop", "the loop"):
        return lambda trip, i, skips: trip.direction == INBOUND
    if n in ("outbound", "out", "suburbs"):
        return lambda trip, i, skips: trip.direction is not None and trip.direction != INBOUND
    targets = {s.stop_id for s in idx.match_stations(to)}
    if targets:
        return lambda trip, i, skips: any(
            st.stop_id in targets and st.dropoff != 1 and st.stop_id not in skips for st in trip.times[i + 1:]
        )
    if any(n in _norm(t.headsign) for t in idx.trips.values()):
        return lambda trip, i, skips: n in _norm(trip.headsign)
    raise NotFound(f"No Metra station or destination matches {to!r}. Use a station name, 'inbound' or 'outbound'.")


LOOKBACK = timedelta(hours=3)  # a late train scheduled this long ago may still be coming


def departures(
    station: str,
    line: str | None = None,
    to: str | None = None,
    limit: int = 8,
    window_minutes: int = 240,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Next Metra departures from a station: timetable, with live delays and cancellations when
    METRA_API_KEY is set."""
    notes = ensure_static()
    idx = index()
    route = idx.resolve_line(line) if line else None
    stop = idx.resolve_station(station, route)
    now_utc = (now or timeutil.now()).astimezone(timezone.utc)
    limit = max(1, min(int(limit), 30))
    window = timedelta(minutes=max(10, min(int(window_minutes), 24 * 60)))
    horizon = now_utc + window
    keep = _to_filter(idx, to)

    # Service days whose trips can depart inside [now - LOOKBACK, horizon]; times run past 24:00,
    # so the day before the earliest one counts too.
    day_list = _service_days(now_utc, horizon)
    first, last = day_list[0], day_list[-1]
    days = set(day_list)

    dated: dict[tuple[str, str], rt.TripUpdate] = {}
    undated: dict[str, rt.TripUpdate] = {}
    live_feed = False
    as_of = None
    if config.metra_key():
        try:
            dated, undated, as_of = fetch_trip_updates()
            live_feed = True
        except ChicagoTransitError as exc:
            notes.append(f"Live Metra data unavailable, showing the timetable: {exc}")
    else:
        notes.append(
            f"Times are Metra's timetable. Set {config.METRA_KEY_ENV} ({config.METRA_KEY_URL}) for live delays "
            "and cancellations."
        )
    base_days = set(days)
    for _, start in dated:  # a live estimate may move a train from another service day into the window
        try:
            d = datetime.strptime(start, "%Y%m%d").date()
        except ValueError:
            continue
        if first - timedelta(days=1) <= d <= last + timedelta(days=1):
            days.add(d)

    rows: list[dict[str, Any]] = []
    for d in sorted(days):
        services = idx.active_services(d)
        base = _service_start(d)
        for trip_id, i in idx.by_stop.get(stop.stop_id, ()):
            trip = idx.trips[trip_id]
            if trip.service not in services or (route and trip.route != route):
                continue
            st = trip.times[i]
            if i == len(trip.times) - 1 or st.pickup == 1:
                continue  # the train ends here, or does not pick up
            scheduled = base + timedelta(seconds=st.departure)
            if scheduled < now_utc - LOOKBACK:
                continue
            in_window = scheduled <= horizon
            has_dated = (trip.trip_id, d.strftime("%Y%m%d")) in dated
            if d not in base_days and not has_dated:
                continue  # days searched only for dated updates admit only those trains
            if not in_window and not (has_dated or trip.trip_id in undated):
                continue  # beyond the window, unless this run's live estimate may bring it inside
            rows.append({"trip": trip, "i": i, "base": base, "scheduled": scheduled, "date": d, "in_window": in_window})

    # An undated update names no service day: give it to the one run of that train inside the
    # window, or, when none is inside, to the one run just beyond it. Ambiguity means no match.
    inside: dict[str, int] = {}
    beyond: dict[str, int] = {}
    for row in rows:
        counts = inside if row["in_window"] else beyond
        counts[row["trip"].trip_id] = counts.get(row["trip"].trip_id, 0) + 1

    out: list[tuple[datetime, dict[str, Any]]] = []
    for row in rows:
        trip: Trip = row["trip"]
        st = trip.times[row["i"]]
        scheduled: datetime = row["scheduled"]
        tu = dated.get((trip.trip_id, row["date"].strftime("%Y%m%d")))
        if tu is None:
            n_in = inside.get(trip.trip_id, 0)
            fits = n_in == 1 if row["in_window"] else (n_in == 0 and beyond.get(trip.trip_id, 0) == 1)
            if fits:
                tu = undated.get(trip.trip_id)
        if keep and not keep(trip, row["i"], _realtime_skips(trip, tu)):
            continue
        canceled = skipped = False
        expected: datetime = scheduled
        live = tu is not None
        if tu is not None:
            if tu.trip.schedule_relationship == rt.TripDescriptor.CANCELED:
                canceled = True
            else:
                estimate, reason = _expected(trip, row["i"], row["base"], tu)
                skipped = reason == SKIPPED
                if reason == NO_DATA:
                    live = False  # the feed says it has no prediction here: show the timetable
                expected = estimate or scheduled  # Metra: no estimate means on schedule
        if canceled or skipped:
            if scheduled < now_utc - timedelta(minutes=5) or scheduled > horizon:
                continue
        elif expected < now_utc - timedelta(minutes=1) or expected > horizon:
            continue  # already gone, or outside the window once delays are applied
        gone = canceled or skipped
        delay_min = round((expected - scheduled).total_seconds() / 60) if live and not gone else None
        item = {
            "train": train_number(trip.trip_id),
            "trip_id": trip.trip_id,
            "line": trip.route,
            "line_name": idx.line_name(trip.route),
            "destination": trip.headsign or idx.stops[trip.times[-1].stop_id].name,
            "direction": "inbound" if trip.direction == INBOUND else "outbound" if trip.direction is not None else None,
            "scheduled": _local(scheduled),
            "expected": None if gone else _local(expected),
            "minutes": None if gone else max(0, round((expected - now_utc).total_seconds() / 60)),
            "delay_minutes": delay_min,
            "live": live,
            "canceled": canceled,
            "skipped": skipped,
            "flag_stop": st.pickup == 3,
            "status": _status(canceled, skipped, live, delay_min),
        }
        out.append((scheduled if gone else expected, item))
    out.sort(key=lambda pair: pair[0])
    items = [item for _, item in out]
    if live_feed and items and not any(x["live"] for x in items):
        notes.append("No live updates for these trains yet; Metra reports trains once they start running.")
    if not items:
        notes.append(f"No Metra departures from {stop.name} in the next {int(window.total_seconds() // 60)} minutes.")
    return {
        "station": stop.summary(),
        "as_of": _local(now_utc),
        "feed_time": as_of,
        "departures": items[:limit],
        "notes": notes,
    }


def trains(line: str | None = None) -> dict[str, Any]:
    """Every Metra train in service reporting a GPS position (needs METRA_API_KEY).

    The live positions feed also reports idle equipment with no trip (about 150 of 198 vehicles
    on 2026-12-09); those are left out."""
    notes = ensure_static()
    idx = index()
    route = idx.resolve_line(line) if line else None
    msg = _feed("positions")
    out: list[dict[str, Any]] = []
    for entity in msg.entity:
        if not entity.HasField("vehicle"):
            continue
        v = entity.vehicle
        if not v.trip.trip_id:
            continue  # parked or out-of-service equipment
        trip = idx.trips.get(v.trip.trip_id)
        line_id = v.trip.route_id or (trip.route if trip else "")
        if route and line_id != route:
            continue
        if not v.HasField("position"):
            continue
        stop = idx.stops.get(v.stop_id) if v.stop_id else None
        out.append({
            "train": train_number(v.trip.trip_id) or (v.vehicle.label or None),
            "trip_id": v.trip.trip_id or None,
            "line": line_id or None,
            "line_name": idx.line_name(line_id) if line_id else None,
            "destination": trip.headsign if trip else None,
            "lat": round(v.position.latitude, 6),
            "lon": round(v.position.longitude, 6),
            "bearing": round(v.position.bearing) if v.position.HasField("bearing") else None,
            "stop": stop.name if stop else None,
            "stop_status": _STOP_STATUS.get(v.current_status) if stop else None,
            "updated": timeutil.iso(timeutil.from_unix(v.timestamp)) if v.timestamp else None,
        })
    out.sort(key=lambda t: (t["line"] or "", t["train"] or ""))
    return {"line": route, "feed_time": _feed_time(msg), "trains": out, "notes": notes}


def _selector_matches(idx: _Index, ie: rt.EntitySelector, route: str | None, stop: Stop | None) -> bool:
    """One informed_entity selector against the requested line and/or station (all must hold)."""
    if not ie.route_id and not ie.stop_id:
        return True  # agency-wide
    if route:
        if ie.route_id and ie.route_id != route:
            return False
        if not ie.route_id and ie.stop_id and route not in (idx.stops[ie.stop_id].lines if ie.stop_id in idx.stops else []):
            return False
    if stop:
        if ie.stop_id and ie.stop_id != stop.stop_id:
            return False
        if not ie.stop_id and ie.route_id not in stop.lines:
            return False
    return True


def alerts(
    line: str | None = None,
    station: str | None = None,
    include_upcoming: bool = False,
) -> dict[str, Any]:
    """Metra service alerts (needs METRA_API_KEY)."""
    notes = ensure_static()
    idx = index()
    route = idx.resolve_line(line) if line else None
    stop = idx.resolve_station(station, route) if station else None
    msg = _feed("alerts")
    now = timeutil.now().timestamp()
    out: list[dict[str, Any]] = []
    for entity in msg.entity:
        if not entity.HasField("alert"):
            continue
        a = entity.alert
        periods = [(p.start or None, p.end or None) for p in a.active_period]
        active = not periods or any((s is None or s <= now) and (e is None or now <= e) for s, e in periods)
        upcoming = not active and any(s is not None and s > now for s, _ in periods)
        if not active and not (include_upcoming and upcoming):
            continue
        routes = sorted({ie.route_id for ie in a.informed_entity if ie.route_id})
        stops = sorted({ie.stop_id for ie in a.informed_entity if ie.stop_id})
        if (route or stop) and not any(_selector_matches(idx, ie, route, stop) for ie in a.informed_entity):
            continue
        starts = [s for s, _ in periods if s]
        ends = [e for _, e in periods if e]
        out.append({
            "id": entity.id,
            "headline": _text(a.header_text),
            "description": _text(a.description_text),
            "url": _text(a.url) or None,
            "cause": rt.Alert.Cause.Name(a.cause) if a.HasField("cause") else None,
            "effect": rt.Alert.Effect.Name(a.effect) if a.HasField("effect") else None,
            "lines": routes,
            "stations": [idx.stops[s].name if s in idx.stops else s for s in stops],
            "active": active,
            "start": timeutil.iso(timeutil.from_unix(min(starts))) if starts else None,
            "end": timeutil.iso(timeutil.from_unix(max(ends))) if ends else None,
        })
    return {"line": route, "station": stop.summary() if stop else None, "feed_time": _feed_time(msg), "alerts": out, "notes": notes}


def next_trip(
    idx: _Index,
    orig_stop: Stop,
    dest_stop: Stop,
    earliest_dep_utc: datetime,
    dated: dict[tuple[str, str], rt.TripUpdate],
    undated: dict[str, rt.TripUpdate],
    *,
    window_minutes: int = 240,
) -> dict[str, Any] | None:
    """Earliest Metra trip departing orig_stop >= earliest_dep_utc and stopping at dest_stop."""
    horizon = earliest_dep_utc + timedelta(minutes=window_minutes)
    best: tuple[datetime, dict[str, Any]] | None = None
    for d in _service_days(earliest_dep_utc, horizon):
        services = idx.active_services(d)
        base = _service_start(d)
        for trip_id, i in idx.by_stop.get(orig_stop.stop_id, ()):
            trip = idx.trips[trip_id]
            if trip.service not in services:
                continue
            st_orig = trip.times[i]
            if i == len(trip.times) - 1 or st_orig.pickup == 1:
                continue
            j = next(
                (k for k in range(i + 1, len(trip.times)) if trip.times[k].stop_id == dest_stop.stop_id and trip.times[k].dropoff != 1),
                None,
            )
            if j is None:
                continue
            st_dest = trip.times[j]
            sched_dep = base + timedelta(seconds=st_orig.departure)
            sched_arr = base + timedelta(seconds=st_dest.arrival)
            if sched_dep > horizon + timedelta(hours=1) or sched_dep < earliest_dep_utc - LOOKBACK:
                continue

            tu = dated.get((trip.trip_id, d.strftime("%Y%m%d")))
            if tu is None and earliest_dep_utc - timedelta(minutes=30) <= sched_dep <= horizon:
                tu = undated.get(trip.trip_id)

            live = tu is not None
            exp_dep, exp_arr = sched_dep, sched_arr
            if tu is not None:
                if tu.trip.schedule_relationship == rt.TripDescriptor.CANCELED:
                    continue
                est_dep, reason_dep = _expected(trip, i, base, tu)
                if reason_dep == SKIPPED:
                    continue
                if reason_dep == NO_DATA:
                    live = False
                if est_dep is not None:
                    exp_dep = est_dep
                est_arr, reason_arr = _expected(trip, j, base, tu)
                if reason_arr == SKIPPED:
                    continue
                if est_arr is not None:
                    exp_arr = est_arr
                elif est_dep is not None:
                    exp_arr = sched_arr + (est_dep - sched_dep)

            if exp_dep < earliest_dep_utc or exp_dep > horizon:
                continue
            if exp_arr < exp_dep:
                exp_arr = exp_dep + (sched_arr - sched_dep)
            if best is not None and exp_arr >= best[0]:
                continue
            delay_min = round((exp_dep - sched_dep).total_seconds() / 60.0) if live else None
            best = (
                exp_arr,
                {
                    "mode": "metra",
                    "system": "metra",
                    "line": trip.route,
                    "line_name": idx.line_name(trip.route),
                    "train": train_number(trip.trip_id),
                    "trip_id": trip.trip_id,
                    "destination": trip.headsign or idx.stops[trip.times[-1].stop_id].name,
                    "from_stop_id": orig_stop.stop_id,
                    "from_station": orig_stop.name,
                    "to_stop_id": dest_stop.stop_id,
                    "to_station": dest_stop.name,
                    "stations": [idx.stops[st.stop_id].name for st in trip.times[i : j + 1]],
                    "stops": j - i,
                    "scheduled_departure": _local(sched_dep),
                    "board_at": _local(exp_dep),
                    "arrive_at": _local(exp_arr),
                    "ride_minutes": round((exp_arr - exp_dep).total_seconds() / 60.0, 1),
                    "live": live,
                    "delayed": bool(delay_min is not None and delay_min > 0),
                    "delay_minutes": delay_min,
                    "timing_source": "live" if live else "metra_gtfs",
                    **({"flag_stop": True} if st_orig.pickup == 3 or st_dest.dropoff == 3 else {}),
                    "_dep_utc": exp_dep,
                },
            )
    return best[1] if best else None


def _station_row(stop: Stop, dist_m: float | None = None) -> dict[str, Any]:
    item = stop.summary()
    item.pop("descriptive_name")
    if dist_m is not None:
        item["distance_m"] = round(dist_m)
    return item


def find_stations(
    query: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    line: str | None = None,
    radius_m: float = 2000,
    limit: int = 10,
) -> dict[str, Any]:
    """Search Metra stations by name, line, and/or distance from a point (no key)."""
    notes = ensure_static()
    idx = index()
    route = idx.resolve_line(line) if line else None
    limit = max(1, min(int(limit), 50))
    if query:
        pool = idx.match_stations(query, route)
        if lat is not None and lon is not None:
            scored = sorted(((s, geo.distance_m(lat, lon, s.lat, s.lon)) for s in pool), key=lambda p: p[1])
            rows = [_station_row(s, d) for s, d in scored[:limit]]
        else:
            rows = [_station_row(s) for s in sorted(pool, key=lambda s: s.name)[:limit]]
    elif lat is not None and lon is not None:
        hits = idx.nearest(lat, lon, route=route, radius_m=radius_m, limit=limit)
        rows = [_station_row(s, d) for s, d in hits]
        if not rows and idx.stops:
            closest, dist = idx.nearest(lat, lon, limit=1)[0]
            notes.append(f"No Metra station within {radius_m:.0f} m; the closest is {closest.name} at {dist:.0f} m.")
    else:
        pool = [s for s in idx.stops.values() if route is None or route in s.lines]
        rows = [_station_row(s) for s in sorted(pool, key=lambda s: s.name)[:limit]]
    return {"line": route, "stations": rows, "notes": notes}


def stations_near(lat: float, lon: float, radius_m: float = 1500, limit: int = 5) -> list[dict[str, Any]]:
    """Metra stations near a point from the schedule already on disk; never downloads."""
    limit = max(1, min(int(limit), 50))
    return [_station_row(s, d) for s, d in index().nearest(lat, lon, radius_m=radius_m, limit=limit)]
