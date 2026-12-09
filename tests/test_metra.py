from __future__ import annotations

import asyncio
import io
import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from google.transit import gtfs_realtime_pb2 as rt
from mcp import Client

from chicago_transit import cli, compact, metra, net, places, timeutil
from chicago_transit.errors import Ambiguous, MissingAPIKey, NotFound, UpstreamError
from chicago_transit.mcp_server import server

FIXTURES = Path(__file__).parent / "fixtures" / "metra_gtfs"
METRA_KEY = "metra-token-for-tests"
CHI = timeutil.CHICAGO
MONDAY = datetime(2026, 12, 7, tzinfo=CHI)  # a weekday with regular service


def at(hh: int, mm: int, day: datetime = MONDAY) -> datetime:
    return day.replace(hour=hh, minute=mm)


def unix(dt: datetime) -> int:
    return int(dt.timestamp())


def schedule_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for f in sorted(FIXTURES.iterdir()):
            zf.writestr(f"{f.name}", f.read_text(encoding="utf-8"))
    return buf.getvalue()


@pytest.fixture
def schedule(http):
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    return http


def feed(*entities: rt.FeedEntity, ts: datetime = MONDAY) -> httpx.Response:
    msg = rt.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.timestamp = unix(ts)
    for e in entities:
        msg.entity.append(e)
    return httpx.Response(200, content=msg.SerializeToString())


def trip_update(trip_id: str, *stops: tuple, canceled: bool = False) -> rt.FeedEntity:
    e = rt.FeedEntity(id=trip_id)
    e.trip_update.trip.trip_id = trip_id
    if canceled:
        e.trip_update.trip.schedule_relationship = rt.TripDescriptor.CANCELED
    for stop_id, kind, value in stops:
        stu = e.trip_update.stop_time_update.add()
        stu.stop_id = stop_id
        if kind == "skip":
            stu.schedule_relationship = rt.TripUpdate.StopTimeUpdate.SKIPPED
        elif kind == "delay":
            stu.departure.delay = value
        elif kind == "time":
            stu.departure.time = value
        elif kind == "arrival_delay":
            stu.arrival.delay = value
    return e


@pytest.fixture
def metra_key(monkeypatch):
    monkeypatch.setenv("METRA_API_KEY", METRA_KEY)


# -- static schedule --------------------------------------------------------------------------


def test_sync_reads_metra_csv_with_spaces(schedule):
    result = metra.sync()
    assert result["stations"] == 9 and result["trips"] == 7
    idx = metra.index()
    assert idx.stops["CUS"].lines == ["BNSF", "MD-N"]
    assert idx.trips["BNSF_BN1200_V4_A"].direction == 1
    assert idx.trips["BNSF_BN1299_V1_A"].times[0].departure == 24 * 3600 + 30 * 60
    assert metra.train_number("BNSF_BN1200_V4_A") == "1200"
    assert metra.train_number("UP-N_UN301_V1_A") == "301"


def test_timetable_without_key_is_marked_scheduled(schedule):
    r = metra.departures("Union Station", now=at(6, 50))
    trains = [(d["train"], d["line"], d["destination"]) for d in r["departures"]]
    assert trains == [("1201", "BNSF", "Aurora"), ("2101", "MD-N", "Fox Lake")]
    first = r["departures"][0]
    assert first["live"] is False and first["status"] == "scheduled" and first["delay_minutes"] is None
    assert first["scheduled"] == "2026-12-07T07:00:00-06:00" and first["minutes"] == 10
    assert any("METRA_API_KEY" in n for n in r["notes"])
    # The inbound train ends at Union Station, so it is not a departure from there.
    assert "1200" not in [d["train"] for d in r["departures"]]


def test_calendar_exceptions_and_after_midnight(schedule):
    holiday = datetime(2026, 12, 25, tzinfo=CHI)
    r = metra.departures("CUS", now=at(6, 0, holiday))
    assert [d["train"] for d in r["departures"]] == ["1401"]  # regular service removed, holiday trip added
    # 24:30 on Monday's service day is 00:30 on Tuesday.
    r = metra.departures("CUS", now=datetime(2026, 12, 8, 0, 20, tzinfo=CHI))
    assert [d["train"] for d in r["departures"]] == ["1299"]
    assert r["departures"][0]["scheduled"] == "2026-12-08T00:30:00-06:00"


def test_destination_and_direction_filters(schedule):
    assert [d["train"] for d in metra.departures("Western Avenue", to="Aurora", now=at(6, 30))["departures"]] == ["1201"]
    assert [d["train"] for d in metra.departures("Western Avenue", to="inbound", now=at(6, 30))["departures"]] == ["1200"]
    assert [d["train"] for d in metra.departures("Western Avenue", to="outbound", now=at(6, 30))["departures"]] == ["1201"]
    assert [d["train"] for d in metra.departures("ogilvie", to="Evanston", now=at(7, 0))["departures"]] == ["301"]
    with pytest.raises(NotFound, match="Kenosha"):
        metra.departures("CUS", to="Kenosha", now=at(6, 30))


def test_flag_stop_marked(schedule):
    d = metra.departures("Western Springs", to="outbound", now=at(7, 0))["departures"][0]
    assert d["train"] == "1201" and d["flag_stop"] is True


def test_station_and_line_resolution(schedule):
    metra.ensure_static()
    idx = metra.index()
    assert idx.resolve_station("ogilvie").stop_id == "OTC"
    assert idx.resolve_station("otc").stop_id == "OTC"
    assert idx.resolve_line("up north") == "UP-N"
    assert idx.resolve_line("Burlington Northern") == "BNSF"
    with pytest.raises(Ambiguous) as exc:
        idx.resolve_station("western")
    assert "BNWESTERN" in str(exc.value) and "WESTERNAVE" in str(exc.value)
    assert idx.resolve_station("western", route="MD-N").stop_id == "WESTERNAVE"
    with pytest.raises(NotFound, match="Lines: BNSF"):
        idx.resolve_line("Purple")
    with pytest.raises(NotFound):
        idx.resolve_station("Kenosha")


def test_find_stations_near(schedule):
    r = metra.find_stations(lat=41.8789, lon=-87.6359, radius_m=1000)
    assert [s["stop_id"] for s in r["stations"]] == ["CUS", "OTC"]
    assert r["stations"][0]["distance_m"] < 300
    far = metra.find_stations(lat=41.70, lon=-87.50, radius_m=500)
    assert far["stations"] == [] and "closest" in far["notes"][0]


def test_stale_schedule_is_used_when_refresh_fails(schedule, monkeypatch):
    metra.sync()
    meta_path = metra._current_dir() / "meta.json"
    meta = json.loads(meta_path.read_text())
    meta["synced_at"] = timeutil.iso(timeutil.now() - timedelta(days=3))
    meta_path.write_text(json.dumps(meta))
    schedule.add("/gtfs/schedule.zip", httpx.Response(503))
    r = metra.departures("CUS", now=at(6, 50))
    assert r["departures"] and any("Could not refresh" in n for n in r["notes"])
    calls = len(schedule.params("/gtfs/schedule.zip"))
    metra.departures("CUS", now=at(6, 50))
    assert len(schedule.params("/gtfs/schedule.zip")) == calls  # no retry storm


def test_bad_download_keeps_working_copy(schedule):
    metra.sync()
    schedule.add("/gtfs/schedule.zip", httpx.Response(200, content=b"not a zip"))
    with pytest.raises(UpstreamError, match="not a zip"):
        metra.sync()
    assert metra.available() and metra.index().stops["CUS"]


def test_no_schedule_and_no_network(http):
    with pytest.raises(UpstreamError, match="could not download"):
        metra.departures("CUS")


# -- realtime ---------------------------------------------------------------------------------


def test_live_delays_propagate_and_header_auth(schedule, metra_key):
    schedule.add(
        "/tripupdates",
        feed(
            trip_update("BNSF_BN1201_V2_A", ("CUS", "delay", 300)),  # 5 min late leaving CUS
            trip_update("MD-N_MN2101_V1_A", canceled=True),
        ),
    )
    r = metra.departures("Western Avenue", to="outbound", now=at(7, 0))
    d = r["departures"][0]
    assert d["train"] == "1201" and d["live"] is True
    assert d["delay_minutes"] == 5 and d["status"] == "5 min late"
    assert d["expected"] == "2026-12-07T07:13:00-06:00"
    req = [q for q in schedule.requests if q.url.path.endswith("/tripupdates")][0]
    assert req.headers["authorization"] == f"Bearer {METRA_KEY}"
    assert "Chrome/" in req.headers["user-agent"] and "chicago-transit-cli" in req.headers["user-agent"]
    assert METRA_KEY not in str(req.url)

    r = metra.departures("CUS", now=at(6, 50))
    by_train = {d["train"]: d for d in r["departures"]}
    assert by_train["2101"]["canceled"] is True and by_train["2101"]["status"] == "canceled"
    assert by_train["2101"]["minutes"] is None
    assert by_train["1201"]["status"] == "5 min late"


def test_live_absolute_time_skipped_stop_and_on_time(schedule, metra_key):
    schedule.add(
        "/tripupdates",
        feed(
            trip_update("BNSF_BN1200_V4_A", ("NAPERVILLE", "time", unix(at(6, 12)))),
            trip_update("BNSF_BN1201_V2_A", ("BNWESTERN", "skip", None)),
            trip_update("UP-N_UN301_V1_A"),  # reporting, no stop estimate: on schedule
        ),
    )
    nap = metra.departures("Naperville", to="inbound", now=at(6, 0))["departures"][0]
    assert nap["expected"] == "2026-12-07T06:12:00-06:00" and nap["status"] == "2 min late"
    wa = metra.departures("Western Avenue", to="outbound", now=at(7, 0))["departures"][0]
    assert wa["skipped"] is True and wa["status"] == "skips this stop"
    otc = metra.departures("OTC", now=at(7, 0))["departures"][0]
    assert otc["live"] is True and otc["status"] == "on time"


def test_late_train_still_listed_after_scheduled_time(schedule, metra_key):
    schedule.add("/tripupdates", feed(trip_update("BNSF_BN1201_V2_A", ("CUS", "delay", 20 * 60))))
    r = metra.departures("CUS", now=at(7, 10))
    late = {d["train"]: d for d in r["departures"]}["1201"]  # scheduled 07:00, now expected 07:20
    assert late["minutes"] == 10 and late["status"] == "20 min late"


def test_realtime_failure_falls_back_to_timetable(schedule, metra_key):
    schedule.add("/tripupdates", httpx.Response(403, text="Forbidden"))
    r = metra.departures("CUS", now=at(6, 50))
    assert r["departures"] and all(not d["live"] for d in r["departures"])
    assert any("was refused" in n for n in r["notes"])
    assert all(METRA_KEY not in n for n in r["notes"])


def test_keyed_metra_request_never_follows_redirect(schedule, metra_key):
    schedule.add("/tripupdates", httpx.Response(302, headers={"location": "https://evil.example/steal"}))
    with pytest.raises(UpstreamError) as exc:
        metra._feed("tripupdates")
    assert "302" in str(exc.value) and METRA_KEY not in str(exc.value)
    assert not any(r.url.host == "evil.example" for r in schedule.requests)


def test_garbage_feed_is_an_upstream_error(schedule, metra_key):
    schedule.add("/tripupdates", httpx.Response(200, content=b"\xff\xff\xff not protobuf"))
    with pytest.raises(UpstreamError, match="GTFS-Realtime"):
        metra._feed("tripupdates")


def test_trains_and_alerts_need_key(schedule):
    with pytest.raises(MissingAPIKey, match="METRA_API_KEY"):
        metra.trains()
    with pytest.raises(MissingAPIKey):
        metra.alerts()


def test_trains_positions(schedule, metra_key):
    e = rt.FeedEntity(id="v1")
    e.vehicle.trip.trip_id = "BNSF_BN1201_V2_A"
    e.vehicle.position.latitude = 41.85
    e.vehicle.position.longitude = -87.70
    e.vehicle.stop_id = "BNWESTERN"
    e.vehicle.current_status = rt.VehiclePosition.STOPPED_AT
    e.vehicle.timestamp = unix(at(7, 8))
    other = rt.FeedEntity(id="v2")
    other.vehicle.trip.trip_id = "UP-N_UN301_V1_A"
    other.vehicle.trip.route_id = "UP-N"
    other.vehicle.position.latitude = 41.92
    other.vehicle.position.longitude = -87.67
    idle = rt.FeedEntity(id="v3")  # live feed shape for parked equipment: no trip, no label
    idle.vehicle.vehicle.id = "8531"
    idle.vehicle.position.latitude = 42.26
    idle.vehicle.position.longitude = -87.89
    schedule.add("/positions", feed(e, other, idle))
    r = metra.trains("BNSF")
    assert len(r["trains"]) == 1
    t = r["trains"][0]
    assert (t["train"], t["line"], t["destination"], t["stop"], t["stop_status"]) == (
        "1201", "BNSF", "Aurora", "Western Avenue", "stopped at"
    )
    assert t["updated"] == "2026-12-07T07:08:00-06:00"
    assert len(metra.trains()["trains"]) == 2


def test_alerts_filtering(schedule, metra_key, monkeypatch):
    monkeypatch.setattr(metra.timeutil, "now", lambda: at(8, 0))

    def alert(aid, header, routes=(), stops=(), start=None, end=None):
        e = rt.FeedEntity(id=aid)
        e.alert.header_text.translation.add(text=header, language="en")
        e.alert.description_text.translation.add(text=header + " details", language="en")
        e.alert.effect = rt.Alert.SIGNIFICANT_DELAYS
        for r in routes:
            e.alert.informed_entity.add(route_id=r)
        for s in stops:
            e.alert.informed_entity.add(stop_id=s)
        if start or end:
            p = e.alert.active_period.add()
            if start:
                p.start = unix(start)
            if end:
                p.end = unix(end)
        return e

    schedule.add(
        "/alerts",
        feed(
            alert("a1", "BNSF delays", routes=["BNSF"]),
            alert("a2", "Clybourn elevator out", stops=["CLYBOURN"]),
            alert("a3", "Weekend work on UP-N", routes=["UP-N"], start=at(8, 0) + timedelta(days=5)),
            alert("a4", "Expired", routes=["BNSF"], end=at(7, 0)),
        ),
    )
    assert [a["id"] for a in metra.alerts()["alerts"]] == ["a1", "a2"]
    assert [a["id"] for a in metra.alerts(line="BNSF")["alerts"]] == ["a1"]
    assert [a["id"] for a in metra.alerts(station="Clybourn")["alerts"]] == ["a2"]
    # A station-only alert counts for the lines serving that station (Clybourn is on UP-N).
    assert [a["id"] for a in metra.alerts(line="UP-N", include_upcoming=True)["alerts"]] == ["a2", "a3"]
    assert metra.alerts(line="UP-N", include_upcoming=True)["alerts"][1]["active"] is False
    a1 = metra.alerts(line="BNSF")["alerts"][0]
    assert a1["effect"] == "SIGNIFICANT_DELAYS" and a1["description"] == "BNSF delays details"
    c = compact.metra_alerts(metra.alerts(), include_details=False)
    assert c["count"] == 2 and "details" not in c["alerts"][0]


# -- front ends -------------------------------------------------------------------------------


def _call(name: str, args: dict):
    async def go():
        async with Client(server) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            return names, await client.call_tool(name, args)

    return asyncio.run(go())


def test_mcp_metra_tools(schedule, monkeypatch):
    monkeypatch.setattr(metra.timeutil, "now", lambda: at(6, 50))
    names, res = _call("metra_departures", {"station": "Union Station", "line": "BNSF"})
    assert {"metra_departures", "metra_trains", "metra_alerts", "find_metra_station"} <= names
    res = res.structured_content
    assert res["station"]["id"] == "CUS"
    dep = res["departures"][0]
    assert dep["train"] == "1201" and dep["live"] is False and dep["status"] == "scheduled"
    full = _call("metra_departures", {"station": "CUS", "verbose": True})[1].structured_content
    assert "trip_id" in full["departures"][0]
    st = _call("find_metra_station", {"near": "41.8789,-87.6359", "radius_m": 1000})[1].structured_content
    assert [s["id"] for s in st["stations"]] == ["CUS", "OTC"]
    res = _call("metra_trains", {})[1]
    assert res.is_error and "METRA_API_KEY" in res.content[0].text


def test_nearby_lists_metra_stations(schedule):
    metra.sync()
    r = places.nearby(41.8789, -87.6359, radius_m=600, include_divvy=False, include_bus=False)
    assert [s["stop_id"] for s in r["metra_stations"]] == ["CUS", "OTC"]
    assert compact.nearby(r)["metra_stations"][0] == {"id": "CUS", "name": "Chicago Union Station", "lines": ["BNSF", "MD-N"], "dist_m": r["metra_stations"][0]["distance_m"]}


def test_cli_metra_departures(schedule, monkeypatch, capsys):
    monkeypatch.setattr(metra.timeutil, "now", lambda: at(6, 50))
    assert cli.main(["metra", "departures", "Union Station", "--to", "Aurora"]) == 0
    out = capsys.readouterr().out
    assert "1201" in out and "Aurora" in out and "scheduled" in out
    assert cli.main(["--compact", "metra", "dep", "CUS"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["departures"][0]["live"] is False


# -- review regressions -----------------------------------------------------------------------


def test_window_crossing_midnight_includes_next_service_day(schedule):
    # 00:15 belongs to Tuesday's service day; 24:30 (00:30) to Monday's.
    r = metra.departures("CUS", now=at(23, 50))
    assert [d["train"] for d in r["departures"]] == ["1203", "1299"]
    assert r["departures"][0]["scheduled"] == "2026-12-08T00:15:00-06:00"


def test_dated_update_only_applies_to_its_service_day(schedule, metra_key):
    tue = trip_update("BNSF_BN1201_V2_A", canceled=True)
    tue.trip_update.trip.start_date = "20261208"
    schedule.add("/tripupdates", feed(tue))
    d = {x["train"]: x for x in metra.departures("CUS", now=at(6, 50))["departures"]}["1201"]
    assert d["canceled"] is False and d["live"] is False
    mon = trip_update("BNSF_BN1201_V2_A", canceled=True)
    mon.trip_update.trip.start_date = "20261207"
    schedule.add("/tripupdates", feed(mon))
    net.clear_cache()
    d = {x["train"]: x for x in metra.departures("CUS", now=at(6, 50))["departures"]}["1201"]
    assert d["canceled"] is True


def test_service_day_anchor_on_dst_change():
    # 2026-11-01: clocks fall back at 02:00, so noon minus 12 h is 01:00 CDT, and 06:00 is wall time.
    base = metra._service_start(datetime(2026, 11, 1).date())
    assert metra._local(base + timedelta(hours=6)) == "2026-11-01T06:00:00-06:00"
    assert metra._local(base) == "2026-11-01T01:00:00-05:00"


def test_no_data_stop_does_not_inherit_upstream_delay(schedule, metra_key):
    e = trip_update("BNSF_BN1201_V2_A", ("CUS", "delay", 300))
    stu = e.trip_update.stop_time_update.add()
    stu.stop_id = "BNWESTERN"
    stu.schedule_relationship = rt.TripUpdate.StopTimeUpdate.NO_DATA
    schedule.add("/tripupdates", feed(e))
    d = metra.departures("Western Avenue", to="outbound", now=at(7, 0))["departures"][0]
    assert d["live"] is False and d["status"] == "scheduled" and d["expected"] == "2026-12-07T07:08:00-06:00"


def test_skipped_boarding_and_skipped_destination(schedule, metra_key):
    schedule.add("/tripupdates", feed(trip_update("BNSF_BN1201_V2_A", ("BNWESTERN", "skip", None), ("AURORA", "skip", None))))
    d = metra.departures("Western Avenue", to="outbound", now=at(7, 0))["departures"][0]
    assert d["skipped"] is True and d["minutes"] is None and d["expected"] is None
    trains = [x["train"] for x in metra.departures("CUS", to="Aurora", now=at(6, 50))["departures"]]
    assert "1201" not in trains


def test_window_applies_to_expected_time(schedule, metra_key):
    # Scheduled 07:00, now expected 09:15: inside a 3-hour lookback, outside a 60-minute window.
    schedule.add("/tripupdates", feed(trip_update("BNSF_BN1201_V2_A", ("CUS", "delay", 135 * 60))))
    near = metra.departures("CUS", now=at(6, 50), window_minutes=60)["departures"]
    assert "1201" not in [d["train"] for d in near]
    late = metra.departures("CUS", now=at(9, 0), window_minutes=60)["departures"]
    assert [d["train"] for d in late] == ["1201"] and late[0]["minutes"] == 15


def test_index_follows_a_newer_published_schedule(schedule):
    metra.sync()
    first, first_dir = metra.index(), metra._current_dir()
    metra.sync()
    metra.sync()
    assert metra.index() is not first and metra._current_dir() != first_dir


def test_schedule_without_stop_times_is_refused(schedule):
    metra.sync()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for f in sorted(FIXTURES.iterdir()):
            text = f.read_text(encoding="utf-8")
            if f.name == "stop_times.txt":
                text = text.splitlines()[0] + "\n"
            zf.writestr(f.name, text)
    schedule.add("/gtfs/schedule.zip", httpx.Response(200, content=buf.getvalue()))
    with pytest.raises(UpstreamError, match="stop times"):
        metra.sync()
    assert metra.index().trips["BNSF_BN1201_V2_A"].times


def test_alert_selectors_match_independently(schedule, metra_key, monkeypatch):
    monkeypatch.setattr(metra.timeutil, "now", lambda: at(8, 0))
    e = rt.FeedEntity(id="mixed")
    e.alert.header_text.translation.add(text="BNSF delays; Clybourn platform closed", language="en")
    e.alert.informed_entity.add(route_id="BNSF")
    e.alert.informed_entity.add(stop_id="CLYBOURN")
    schedule.add("/alerts", feed(e))
    assert [a["id"] for a in metra.alerts(station="Naperville")["alerts"]] == ["mixed"]
    assert [a["id"] for a in metra.alerts(line="UP-N")["alerts"]] == ["mixed"]
    assert metra.alerts(station="Ogilvie")["alerts"] == []


def test_nearby_never_downloads_the_schedule(http):
    r = places.nearby(41.8789, -87.6359, radius_m=600, include_divvy=False, include_bus=False)
    assert "metra_stations" not in r and any("sync --metra" in n for n in r["notes"])
    assert not any(q.url.path.endswith("schedule.zip") for q in http.requests)


def test_skip_by_stop_sequence_and_cancel_precedence(schedule, metra_key):
    e = trip_update("BNSF_BN1201_V2_A")
    stu = e.trip_update.stop_time_update.add()
    stu.stop_sequence = 5  # AURORA, named by sequence only
    stu.schedule_relationship = rt.TripUpdate.StopTimeUpdate.SKIPPED
    schedule.add("/tripupdates", feed(e))
    assert "1201" not in [d["train"] for d in metra.departures("CUS", to="Aurora", now=at(6, 50))["departures"]]
    canceled = trip_update("BNSF_BN1201_V2_A", ("AURORA", "skip", None), canceled=True)
    schedule.add("/tripupdates", feed(canceled))
    net.clear_cache()
    d = {x["train"]: x for x in metra.departures("CUS", to="Aurora", now=at(6, 50))["departures"]}
    assert d["1201"]["canceled"] is True  # a canceled train is reported, not hidden


def test_early_train_enters_the_window(schedule, metra_key):
    schedule.add("/tripupdates", feed(trip_update("BNSF_BN1201_V2_A", ("CUS", "time", unix(at(6, 55))))))
    r = metra.departures("CUS", now=at(6, 45), window_minutes=10)
    assert [d["train"] for d in r["departures"]] == ["1201"] and r["departures"][0]["status"] == "5 min early"


def test_failed_publish_keeps_previous_schedule(schedule, monkeypatch):
    metra.sync()
    before = metra._current_dir()
    real = Path.replace

    def flaky(self, target):
        if self.name == "current.tmp":
            raise OSError("disk full")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", flaky)
    with pytest.raises(OSError):
        metra.sync()
    monkeypatch.setattr(Path, "replace", real)
    assert metra._current_dir() == before and metra.available() and metra.index().stops["CUS"]
    assert [p.name for p in metra.metra_dir().glob("gen-*")] == [before.name]  # failed generation removed


def test_csv_row_with_extra_field_is_ignored_not_fatal(schedule, tmp_path):
    metra.sync()
    path = metra._current_dir() / "stops.txt"
    path.write_text(path.read_text() + "EXTRA, Extra Stop, ,41.9,-87.7,2, https://example.invalid,1, surplus\n")
    metra.reset()
    assert metra.index().stops["EXTRA"].name == "Extra Stop"


def test_stations_near_clamps_limit(schedule):
    metra.sync()
    assert len(metra.stations_near(41.8789, -87.6359, radius_m=1000, limit=-1)) == 1


def test_dated_update_brings_next_day_train_into_window(schedule, metra_key):
    early = trip_update("BNSF_BN1203_V1_A", ("CUS", "time", unix(at(23, 58))))
    early.trip_update.trip.start_date = "20261208"  # Tuesday's 00:15 train, predicted Monday 23:58
    schedule.add("/tripupdates", feed(early))
    r = metra.departures("CUS", now=at(23, 50), window_minutes=10)
    assert [d["train"] for d in r["departures"]] == ["1203"] and r["departures"][0]["minutes"] == 8


def test_undated_update_goes_to_the_run_inside_the_window(schedule, metra_key):
    schedule.add("/tripupdates", feed(trip_update("BNSF_BN1201_V2_A", canceled=True)))
    r = metra.departures("CUS", now=at(6, 50), window_minutes=24 * 60, limit=30)
    runs = [d for d in r["departures"] if d["train"] == "1201"]
    assert runs[0]["canceled"] is True  # Monday's 07:00; Tuesday's 07:00 is beyond the window


def test_unrelated_dated_update_does_not_hide_undated_early_train(schedule, metra_key):
    other = trip_update("UP-N_UN301_V1_A", ("OTC", "delay", 60))
    other.trip_update.trip.start_date = "20261208"
    schedule.add("/tripupdates", feed(trip_update("BNSF_BN1201_V2_A", ("CUS", "time", unix(at(6, 50)))), other))
    r = metra.departures("CUS", now=at(6, 45), window_minutes=10)
    assert [d["train"] for d in r["departures"]] == ["1201"]


def test_prune_spares_young_and_current_generations(schedule):
    import os
    import time as _time

    metra.sync()
    root = metra.metra_dir()
    stale = root / "gen-stale"
    stale.mkdir()
    old = _time.time() - 2 * metra.PRUNE_AFTER
    os.utime(stale, (old, old))
    in_flight = root / "gen-inflight"  # another process's download in progress
    in_flight.mkdir()
    metra.sync()
    names = {p.name for p in root.glob("gen-*")}
    assert "gen-stale" not in names and "gen-inflight" in names
    assert metra._current_dir().name in names and metra.index().stops["CUS"]
