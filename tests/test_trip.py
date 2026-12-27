from __future__ import annotations

import asyncio
import io
import json
import zipfile
from datetime import datetime

import httpx
from mcp import Client

from chicago_transit import cli, gtfs, rail_graph, stations, timeutil, trip
from chicago_transit.mcp_server import server

from .conftest import load
from .test_metra import METRA_KEY, at, feed, schedule_zip, trip_update

OFFPEAK = datetime(2026, 12, 6, 14, 0, tzinfo=timeutil.CHICAGO)  # Sunday 14:00
RUSH = datetime(2026, 12, 7, 8, 0, tzinfo=timeutil.CHICAGO)      # Monday 08:00


def _empty_alerts():
    return {"CTAAlerts": {"TimeStamp": "2026-12-07T08:00:00", "ErrorCode": "0", "ErrorMessage": None, "Alert": []}}


def _call(name: str, args: dict):
    async def go():
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            res = await client.call_tool(name, args)
            return tools, res

    return asyncio.run(go())


# -- rail_graph topology & GTFS rail_times ----------------------------------------------------


def test_rail_graph_covers_all_144_bundled_stations():
    idx = stations.index()
    assert rail_graph.all_graph_station_ids() == set(idx.by_map_id)


def test_gtfs_sync_extracts_rail_times_and_rail_graph_uses_them(http):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "stops.txt",
            "stop_id,stop_name,stop_lat,stop_lon,location_type,wheelchair_boarding\n"
            "1850,Clark & Lake,41.8857,-87.6309,0,1\n",
        )
        zf.writestr("trips.txt", "route_id,service_id,trip_id\nRed,WK,t1\nRed,WK,t2\n")
        zf.writestr(
            "stop_times.txt",
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
            "t1,08:00:00,08:00:00,30290,1\n"   # Lake (41660)
            "t1,08:02:15,08:02:15,30212,2\n"   # Monroe (41090)
            "t2,08:10:00,08:10:00,30290,1\n"
            "t2,08:12:35,08:12:35,30212,2\n",
        )
    http.add("/google_transit.zip", httpx.Response(200, content=buf.getvalue()))
    res = gtfs.sync()
    assert res["rail_segments"] == 1
    times = gtfs.rail_times()
    assert times["Red:41660:41090"] == 145  # median of 135 and 155

    idx = stations.index()
    sec, src = rail_graph.segment_seconds("Red", "41660", "41090", idx, times, frozenset())
    assert sec == 145 and src == "gtfs"


def test_gtfs_sync_finds_stop_time_columns_by_name(http):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("stops.txt", "stop_id,stop_name,stop_lat,stop_lon\n1850,Clark & Lake,41.8857,-87.6309\n")
        zf.writestr("trips.txt", "route_id,service_id,trip_id\nRed,WK,t1\n22,WK,bus\n")
        zf.writestr(
            "stop_times.txt",
            "stop_id,stop_headsign,arrival_time,departure_time,stop_sequence,trip_id\n"
            '30290,"Loop, then south",08:00:00,08:00:00,1, t1 \n'
            "\n"  # blank line
            "30290,,08:01:00\n"  # cut short, before trip_id
            "1850,,08:01:00,08:01:00,1,bus\n"
            "30212,,08:02:15,08:02:15,2,t1,extra\n",
        )
    with zipfile.ZipFile(buf) as zf:
        trips, stops = gtfs._read_rail_trips(zf, {n: n for n in zf.namelist()})
    assert trips == {"t1": ("Red", "WK")}
    assert [(s.seq, s.map_id, s.dep, s.headsign) for s in stops.pop("t1")] == [
        (1, "41660", 28800, "Loop, then south"),
        (2, "41090", 28935, ""),
    ]
    assert not stops


# -- CTA 'L' routing --------------------------------------------------------------------------


def test_trip_direct_cta_with_live_arrivals(http):
    http.add(
        "/ttarrivals.aspx",
        {
            "ctatt": {
                "tmst": "2026-12-07T08:00:00",
                "errCd": "0",
                "errNm": None,
                "eta": [
                    {
                        "staId": "40380",
                        "stpId": "30074",
                        "staNm": "Clark/Lake",
                        "stpDe": "Inner Loop",
                        "rn": "705",
                        "rt": "Org",
                        "destNm": "Midway",
                        "trDr": "5",
                        "prdt": "2026-12-07T08:00:00",
                        "arrT": "2026-12-07T08:06:00",
                        "isApp": "0",
                        "isSch": "0",
                        "isDly": "0",
                        "isFlt": "0",
                    }
                ],
            }
        },
    )
    http.add("/alerts.aspx", _empty_alerts())

    res = trip.plan_trip("Clark/Lake", "Midway", include_metra=False, now=RUSH)
    assert res["count"] >= 1
    opt = res["options"][0]
    assert opt["transfers"] == 0
    assert opt["timing_source"] == "live"
    assert opt["leave_at"] == "2026-12-07T08:04:00-06:00"
    assert opt["leave_in_minutes"] == 4.0
    assert opt["legs"][0]["line"] == "Orange"
    assert opt["legs"][0]["board_at"] == "2026-12-07T08:06:00-06:00"
    assert opt["legs"][0]["live"] is True
    assert opt["accessibility"]["all_accessible"] is True


def test_trip_purple_express_rush_vs_offpeak_and_green_branches(no_keys):
    rush = trip.plan_trip("Davis", "Clark/Lake", include_alerts=False, include_metra=False, now=RUSH)
    assert rush["options"][0]["transfers"] == 0
    assert rush["options"][0]["legs"][0]["line"] == "Purple"
    assert any("Purple Line Express" in n for n in rush["notes"])

    offpeak = trip.plan_trip("Davis", "Clark/Lake", include_alerts=False, include_metra=False, now=OFFPEAK)
    assert offpeak["options"][0]["transfers"] == 1
    lines_used = [lg["line"] for lg in offpeak["options"][0]["legs"] if lg["mode"] == "train"]
    assert lines_used == ["Purple", "Red"]

    # Green Line southern branches require transfer at Garfield (40510)
    green = trip.plan_trip("King Drive", "Ashland/63rd", include_alerts=False, include_metra=False, now=OFFPEAK)
    assert green["options"][0]["transfers"] == 1
    xfer = next(lg for lg in green["options"][0]["legs"] if lg["mode"] == "transfer")
    assert xfer["map_id"] == "40510"


def test_trip_respects_loop_directionality_no_fake_reentry(no_keys):
    res = trip.plan_trip("Clark/Lake", "Washington/Wells", include_alerts=False, include_metra=False, now=OFFPEAK)
    # Brown Line exits Clark/Lake north to Merchandise Mart and does NOT turn back to Washington/Wells.
    for opt in res["options"]:
        for lg in opt["legs"]:
            if lg["mode"] == "train" and lg["line"] == "Brown":
                assert not (lg["from_map_id"] == "40380" and lg["to_map_id"] == "40730")


def test_trip_same_station_returns_empty_with_note(no_keys):
    res = trip.plan_trip("Clark/Lake", "Clark/Lake", include_alerts=False, include_metra=False, now=OFFPEAK)
    assert res["count"] == 0
    assert any("same station" in n for n in res["notes"])


# -- Accessibility & station closure checks ---------------------------------------------------


def test_trip_flags_elevator_outage_and_avoids_it_when_accessible(http, no_keys):
    # alerts.json has State/Lake closure (112148) and Washington/Wabash elevator outage (112150).
    http.add("/alerts.aspx", load("alerts.json"))

    # Default mode: reports the elevator outage at Washington/Wabash in accessibility.issues.
    res = trip.plan_trip("Washington/Wabash", "Midway", include_metra=False, now=OFFPEAK)
    opt = res["options"][0]
    assert opt["accessibility"]["all_accessible"] is False
    assert any("elevator" in issue.lower() for issue in opt["accessibility"]["issues"])

    # Accessible mode: bypasses Washington/Wabash and routes via a nearby accessible station without outages!
    acc = trip.plan_trip("Washington/Wabash", "Midway", accessible=True, include_metra=False, now=OFFPEAK)
    assert acc["accessible_only"] is True
    assert acc["count"] >= 1
    first_opt = acc["options"][0]
    assert first_opt["accessibility"]["all_accessible"] is True
    first_train = next(lg for lg in first_opt["legs"] if lg["mode"] == "train")
    assert first_train["from_map_id"] != "41700"  # bypassed Washington/Wabash
    assert first_train["from_map_id"] != "40260"  # bypassed closed State/Lake too!


# -- Metra & Metra+'L' routing ----------------------------------------------------------------


def test_trip_direct_metra_and_metra_plus_l_combo(http, monkeypatch):
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    http.add("/alerts.aspx", _empty_alerts())
    monkeypatch.delenv("CTA_TRAIN_API_KEY", raising=False)

    # Direct Metra: Union Station -> Aurora (timetable)
    direct = trip.plan_trip("Union Station", "Aurora", now=at(6, 45))
    assert direct["count"] >= 1
    opt = direct["options"][0]
    assert opt["transfers"] == 0
    assert opt["timing_source"] == "timetable"
    assert opt["legs"][0]["mode"] == "metra"
    assert opt["legs"][0]["train"] == "1201"
    assert opt["legs"][0]["from_stop_id"] == "CUS"
    assert opt["legs"][0]["to_stop_id"] == "AURORA"

    # Metra + 'L' combo: Naperville (suburban Metra) -> O'Hare (CTA Blue Line)
    combo = trip.plan_trip("Naperville", "O'Hare", now=at(6, 0))
    assert combo["count"] >= 1
    c_opt = combo["options"][0]
    modes = [lg["mode"] for lg in c_opt["legs"]]
    assert "metra" in modes and "train" in modes and "transfer" in modes
    assert c_opt["legs"][0]["from_stop_id"] == "NAPERVILLE"
    assert c_opt["legs"][0]["to_stop_id"] == "CUS"
    last_train = [lg for lg in c_opt["legs"] if lg["mode"] == "train"][-1]
    assert last_train["line"] == "Blue" and last_train["to_map_id"] == "40890"


def test_trip_direct_metra_live_delay_updates_eta(http, monkeypatch):
    monkeypatch.setenv("METRA_API_KEY", METRA_KEY)
    monkeypatch.delenv("CTA_TRAIN_API_KEY", raising=False)
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    http.add("/tripupdates", feed(trip_update("BNSF_BN1201_V2_A", ("CUS", "delay", 10 * 60)), ts=at(6, 45)))
    http.add("/alerts", feed(ts=at(6, 45)))
    http.add("/alerts.aspx", _empty_alerts())

    res = trip.plan_trip("Union Station", "Aurora", now=at(6, 45))
    opt = res["options"][0]
    assert opt["timing_source"] == "live"
    assert opt["legs"][0]["delay_minutes"] == 10
    assert opt["legs"][0]["board_at"] == "2026-12-07T07:10:00-06:00"


# -- CLI & MCP integration --------------------------------------------------------------------


def test_cli_and_mcp_plan_trip(http, no_keys, capsys):
    http.add("/alerts.aspx", _empty_alerts())

    tools, c_res = _call("plan_trip", {"origin": "Clark/Lake", "destination": "Midway", "include_metra": False})
    by_name = {t.name: t for t in tools}
    assert "plan_trip" in by_name
    assert by_name["plan_trip"].annotations.read_only_hint is True
    assert by_name["plan_trip"].annotations.destructive_hint is False
    assert not c_res.is_error
    c = c_res.structured_content
    _, v_res = _call("plan_trip", {"origin": "Clark/Lake", "destination": "Midway", "include_metra": False, "verbose": True})
    v = v_res.structured_content
    assert c["count"] >= 1
    assert "stations" not in c["options"][0]["legs"][0]
    assert "stations" in v["options"][0]["legs"][0]
    assert len(json.dumps(c)) < len(json.dumps(v))

    assert cli.main(["trip", "Clark/Lake", "Midway", "--no-metra"]) == 0
    table_out = capsys.readouterr().out
    assert "Orange Line" in table_out and "Option 1:" in table_out

    assert cli.main(["trip", "Clark/Lake", "Midway", "--no-metra", "--compact"]) == 0
    raw = capsys.readouterr().out.strip()
    assert "\n" not in raw and json.loads(raw)["count"] >= 1


def test_trip_outbound_l_to_metra_and_saved_accessible_and_mcp_error(http, monkeypatch):
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    http.add("/alerts.aspx", load("alerts.json"))
    monkeypatch.delenv("CTA_TRAIN_API_KEY", raising=False)

    # 'L' -> Metra outbound combo: Damen (Blue) -> Aurora (via Union Station BNSF #1201 at 07:00)
    out_combo = trip.plan_trip("40590", "Aurora", now=at(6, 0))
    assert out_combo["count"] >= 1
    opt = out_combo["options"][0]
    modes = [lg["mode"] for lg in opt["legs"]]
    assert modes == ["train", "transfer", "metra"]
    assert opt["legs"][0]["line"] == "Blue"
    assert opt["legs"][-1]["train"] == "1201"
    assert opt["legs"][-1]["to_stop_id"] == "AURORA"

    # Saved place with accessible=True automatically enables accessible-only trip routing
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps({"home": {"station": "41700", "accessible": True}}),
    )
    acc_saved = trip.plan_trip("home", "Midway", include_metra=False, now=OFFPEAK)
    assert acc_saved["accessible_only"] is True
    assert acc_saved["options"][0]["accessibility"]["all_accessible"] is True

    # Ambiguous station in MCP plan_trip surfaces clean ToolError with candidates
    _, err_res = _call("plan_trip", {"origin": "western", "destination": "Midway"})
    assert err_res.is_error
    assert "40220" in err_res.content[0].text

