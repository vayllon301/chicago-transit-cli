from __future__ import annotations

import asyncio
import json
from datetime import datetime

import httpx
import pytest
from mcp import Client

from chicago_transit import cli, gtfs, leave, timeutil
from chicago_transit.errors import NotFound
from chicago_transit.mcp_server import server

from .conftest import load
from .test_metra import METRA_KEY, MONDAY, at, feed, schedule_zip, trip_update, unix

FROZEN_NOW = datetime(2026, 12, 7, 6, 45, 0, tzinfo=timeutil.CHICAGO)


@pytest.fixture(autouse=True)
def freeze_clock(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(timeutil, "now", lambda: FROZEN_NOW)


def _train_payload(etas):
    return {"ctatt": {"tmst": "2026-12-07T06:45:00", "errCd": "0", "errNm": None, "eta": etas}}


def _eta(rn: str, rt: str, dest: str, arr_t: str, *, sta_id: str = "40380", stp_id: str = "30075", tr_dr: str = "1"):
    return {
        "staId": sta_id,
        "stpId": stp_id,
        "staNm": "Clark/Lake",
        "stpDe": f"Service toward {dest}",
        "rn": rn,
        "rt": rt,
        "destSt": "30249",
        "destNm": dest,
        "trDr": tr_dr,
        "prdt": "2026-12-07T06:45:00",
        "arrT": arr_t,
        "isApp": "0",
        "isSch": "0",
        "isDly": "0",
        "isFlt": "0",
    }


def _empty_alerts():
    return {"CTAAlerts": {"TimeStamp": "2026-12-07T06:45:00", "ErrorCode": "0", "ErrorMessage": None, "Alert": []}}


def _mcp_call(name: str, args: dict):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


# -- saved places & bus origin lookup in leave ------------------------------------------------


def test_leave_accepts_saved_place_as_station_estimates_walk_and_filters_lines(http, monkeypatch):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _eta("401", "Brn", "Kimball", "2026-12-07T06:58:00"),
                _eta("701", "Org", "Midway", "2026-12-07T06:59:00", tr_dr="5"),
                _eta("201", "Blue", "O'Hare", "2026-12-07T06:57:00"),
            ]
        ),
    )
    http.add("/alerts.aspx", _empty_alerts())
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps(
            {
                "home": {
                    "lat": 41.8825,
                    "lon": -87.6309,
                    "station": "40380",
                    "lines": ["Brown"],
                }
            }
        ),
    )

    res = leave.when_to_leave("home")
    assert res["mode"] == "train"
    assert res["target"]["station"]["map_id"] == "40380"
    assert res["walk"]["source"] == "estimated"
    assert res["walk"]["minutes"] > 0
    assert [g["line"] for g in res["recommendations"]] == ["Brown"]


def test_leave_from_saved_place_uses_pinned_station(http, monkeypatch):
    http.add("/ttarrivals.aspx", _train_payload([_eta("401", "Brn", "Kimball", "2026-12-07T06:59:00")]))
    http.add("/alerts.aspx", _empty_alerts())
    # Coords are right beside Quincy/Wells, but station is pinned to Clark/Lake (40380).
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps({"home": {"lat": 41.8787, "lon": -87.6337, "station": "40380", "lines": ["Brown"]}}),
    )

    res = leave.when_to_leave(origin="home")
    assert res["target"]["station"]["map_id"] == "40380"
    assert res["walk"]["source"] == "estimated"


def test_leave_bus_route_with_origin_uses_saved_bus_stops(http, monkeypatch):
    http.add(
        "/getpredictions",
        {
            "bustime-response": {
                "prd": [
                    {
                        "tmstmp": "20261207 06:45:00",
                        "typ": "A",
                        "stpnm": "Clark & Lake",
                        "stpid": "1850",
                        "vid": "4401",
                        "rt": "22",
                        "rtdir": "Northbound",
                        "des": "Howard",
                        "prdtm": "20261207 06:55:00",
                        "dly": False,
                        "dyn": 0,
                        "prdctdn": "10",
                    }
                ]
            }
        },
    )
    http.add("/alerts.aspx", _empty_alerts())
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps({"home": {"lat": 41.8857, "lon": -87.6309, "bus_stops": ["1850"], "bus_routes": ["22"]}}),
    )

    res = leave.when_to_leave(bus_route="22", origin="home", walk_minutes=3)
    assert res["mode"] == "bus"
    assert res["target"]["stops"][0]["stop_id"] == "1850"
    assert res["recommendations"][0]["action"] == "wait"
    assert any("saved bus stop" in n for n in res["notes"])


def test_leave_bus_route_with_origin_resolves_nearby_gtfs_stops(http):
    d = gtfs.gtfs_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "stops.txt").write_text(
        "stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon,location_type,wheelchair_boarding\n"
        '1850,1850,"Clark & Lake","Clark & Lake, Northbound",41.88570,-87.63090,0,1\n'
        '1851,1851,"Dearborn & Lake","Dearborn & Lake, Southbound",41.88570,-87.62950,0,1\n',
        encoding="utf-8",
    )
    gtfs.reset()
    http.add(
        "/getpredictions",
        {
            "bustime-response": {
                "prd": [
                    {
                        "tmstmp": "20261207 06:45:00",
                        "typ": "A",
                        "stpnm": "Clark & Lake",
                        "stpid": "1850",
                        "vid": "4401",
                        "rt": "22",
                        "rtdir": "Northbound",
                        "des": "Howard",
                        "prdtm": "20261207 06:56:00",
                        "dly": False,
                        "dyn": 0,
                        "prdctdn": "11",
                    }
                ],
                "error": [{"stpid": "1851", "msg": "No arrival times"}],
            }
        },
    )
    http.add("/alerts.aspx", _empty_alerts())

    res = leave.when_to_leave(bus_route="22", origin="41.8845,-87.6309")
    assert res["mode"] == "bus"
    # Narrowed to stop 1850 which actually returned route 22 predictions
    assert [s["stop_id"] for s in res["target"]["stops"]] == ["1850"]
    assert res["recommendations"][0]["route"] == "22"
    assert not any("No arrival times" in n for n in res["notes"])


def test_leave_bus_route_with_origin_without_gtfs_errors_clearly():
    with pytest.raises(NotFound, match="sync --gtfs"):
        leave.when_to_leave(bus_route="22", origin="41.8845,-87.6309", include_alerts=False)


# -- Metra in leave ---------------------------------------------------------------------------


def test_leave_metra_timetable_wait_backup_and_default_buffer(http, capsys):
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))

    # At 06:45, BNSF #1201 departs CUS at 07:00 (15 min away). With 10 min walk + 3 min buffer = 13 min -> leave in 2m at 06:47.
    res = leave.when_to_leave(metra_station="Union Station", to="Aurora", walk_minutes=10)
    assert res["mode"] == "metra"
    assert res["source"] == "timetable"
    assert res["buffer_minutes"] == 3.0
    assert res["lead_minutes"] == 13.0
    assert res["target"]["station"]["stop_id"] == "CUS"
    assert len(res["recommendations"]) == 1
    grp = res["recommendations"][0]
    assert grp["line"] == "BNSF"
    assert grp["action"] == "wait"
    assert grp["confidence"] == "low"  # timetable-only
    assert grp["recommended"]["train"] == "1201"
    assert grp["recommended"]["leave_at"] == "2026-12-07T06:47:00-06:00"
    assert grp["recommended"]["leave_in_minutes"] == 2.0
    assert grp["recommended"]["live"] is False
    assert "[timetable]" in grp["advice"]

    # CLI table & compact work cleanly
    assert cli.main(["leave", "--metra", "Union Station", "--to", "Aurora", "--walk", "10"]) == 0
    table_out = capsys.readouterr().out
    assert "Union Station" in table_out and "[timetable]" in table_out and "1201" in table_out


def test_leave_metra_live_delay_cancellation_and_flag_stop(http, monkeypatch):
    monkeypatch.setenv("METRA_API_KEY", METRA_KEY)
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    # BNSF #1201 (07:00 CUS) is 12 min late -> departs 07:12; MD-N #2101 (07:15) is canceled.
    http.add(
        "/tripupdates",
        feed(
            trip_update("BNSF_BN1201_V2_A", ("CUS", "delay", 12 * 60)),
            trip_update("MD-N_MN2101_V1_A", canceled=True),
            ts=at(6, 45),
        ),
    )
    http.add("/alerts", feed(ts=at(6, 45)))

    res = leave.when_to_leave(metra_station="Union Station", walk_minutes=10, now=at(6, 45))
    assert res["source"] == "live"
    by_line = {g["line"]: g for g in res["recommendations"]}
    bnsf = by_line["BNSF"]
    assert bnsf["action"] == "wait"
    assert bnsf["recommended"]["train"] == "1201"
    assert bnsf["recommended"]["departure"] == "2026-12-07T07:12:00-06:00"
    assert bnsf["recommended"]["delay_minutes"] == 12
    assert bnsf["recommended"]["delayed"] is True
    assert bnsf["recommended"]["leave_at"] == "2026-12-07T06:59:00-06:00"

    mdn = by_line["MD-N"]
    assert mdn["action"] == "none"
    assert mdn["departures"][0]["status"] == "excluded"
    assert mdn["departures"][0]["excluded_reason"] == "canceled"


def test_leave_metra_saved_place_and_nearest(http, monkeypatch):
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps(
            {
                "suburb": {
                    "lat": 41.7740,
                    "lon": -88.1446,
                    "metra_station": "NAPERVILLE",
                    "metra_line": "BNSF",
                    "metra_to": "inbound",
                }
            }
        ),
    )

    res = leave.when_to_leave(metra_station="suburb", now=at(6, 0))
    assert res["target"]["station"]["stop_id"] == "NAPERVILLE"
    assert res["filters"] == {"line": "BNSF", "to": "inbound"}
    assert res["walk"]["source"] == "estimated"
    assert res["recommendations"][0]["recommended"]["train"] == "1200"

    # metra_station="nearest" with explicit origin
    near_res = leave.when_to_leave(metra_station="nearest", origin="41.8787,-87.6403", to="Aurora", now=at(6, 45))
    assert near_res["target"]["station"]["stop_id"] == "CUS"
    assert any("Picked nearest" in n for n in near_res["notes"])


def test_leave_metra_validation_errors():
    with pytest.raises(ValueError, match="not both"):
        leave.when_to_leave("Clark/Lake", metra_station="CUS")
    with pytest.raises(ValueError, match="not both"):
        leave.when_to_leave(bus_stop="1850", metra_station="CUS")
    with pytest.raises(ValueError, match="not Metra"):
        leave.when_to_leave(bus_route="22", metra_station="CUS")
    with pytest.raises(ValueError, match="origin"):
        leave.when_to_leave(metra_station="nearest")


# -- compact output for when_to_leave (MCP + CLI) ---------------------------------------------


def test_mcp_and_cli_when_to_leave_compact_vs_verbose(http, capsys):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _eta("401", "Brn", "Kimball", "2026-12-07T06:58:00"),
                _eta("402", "Brn", "Kimball", "2026-12-07T07:08:00"),
            ]
        ),
    )
    http.add("/alerts.aspx", _empty_alerts())

    c = _mcp_call("when_to_leave", {"station": "Clark/Lake", "line": "brown", "to": "kimball", "walk_minutes": 5}).structured_content
    v = _mcp_call("when_to_leave", {"station": "Clark/Lake", "line": "brown", "to": "kimball", "walk_minutes": 5, "verbose": True}).structured_content

    assert c["mode"] == "train"
    assert "departures" not in c["recommendations"][0]
    assert "departures" in v["recommendations"][0]
    assert c["recommendations"][0]["recommended"]["leave_in_minutes"] == 6.0
    assert c["recommendations"][0]["wait_if_missed_minutes"] == 10.0
    assert len(json.dumps(c)) < len(json.dumps(v))

    assert cli.main(["leave", "Clark/Lake", "--line", "brown", "--to", "kimball", "--walk", "5", "--compact"]) == 0
    raw = capsys.readouterr().out.strip()
    assert "\n" not in raw
    parsed = json.loads(raw)
    assert "departures" not in parsed["recommendations"][0]


def test_leave_metra_flag_stop_and_never_skips_earlier_unupdated_train(http, monkeypatch):
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    # Western Springs (WESTSPRING) is a flag stop on BNSF #1201 (07:20).
    res = leave.when_to_leave(metra_station="WESTSPRING", to="Aurora", walk_minutes=5, now=at(7, 5))
    grp = res["recommendations"][0]
    assert grp["recommended"]["flag_stop"] is True
    assert "flag stop" in grp["advice"]
    assert any("signal the engineer" in n for n in grp["notes"])

    # With live feed active where only the later train (MD-N) reports live or BNSF has no update yet,
    # an earlier scheduled Metra train is still recommended (confidence="medium", never skipped).
    monkeypatch.setenv("METRA_API_KEY", METRA_KEY)
    http.add("/tripupdates", feed(ts=at(6, 45)))
    http.add("/alerts", feed(ts=at(6, 45)))
    live_res = leave.when_to_leave(metra_station="CUS", line="BNSF", to="Aurora", walk_minutes=5, now=at(6, 45))
    bnsf = live_res["recommendations"][0]
    assert bnsf["recommended"]["train"] == "1201"
    assert bnsf["recommended"]["live"] is False
    assert bnsf["confidence"] == "medium"


def test_leave_metra_key_never_leaks_on_upstream_error(http, monkeypatch):
    monkeypatch.setenv("METRA_API_KEY", METRA_KEY)
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    http.add("/tripupdates", httpx.Response(403, text=f"denied {METRA_KEY}"))
    http.add("/alerts", httpx.Response(403, text=f"denied {METRA_KEY}"))

    res = leave.when_to_leave(metra_station="CUS", to="Aurora", walk_minutes=5, now=at(6, 45))
    serialized = json.dumps(res)
    assert METRA_KEY not in serialized
    assert res["source"] == "timetable"

