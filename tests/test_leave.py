from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import httpx
import pytest
from mcp import Client

from chicago_transit import cli, gtfs, leave, net, timeutil
from chicago_transit.errors import Ambiguous, MissingAPIKey, NotFound, UpstreamError
from chicago_transit.mcp_server import server

from .conftest import BUS_KEY, TRAIN_KEY, load

FROZEN_NOW = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timeutil.CHICAGO)


@pytest.fixture(autouse=True)
def freeze_clock(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(timeutil, "now", lambda: FROZEN_NOW)


def _make_eta(
    *,
    sta_id: str = "40090",
    stp_id: str = "30018",
    sta_nm: str = "Damen",
    stp_de: str = "Service toward Kimball",
    rn: str = "401",
    rt: str = "Brn",
    dest_nm: str = "Kimball",
    tr_dr: str = "1",
    prdt: str = "2026-11-30T08:00:00",
    arr_t: str = "2026-11-30T08:12:00",
    is_app: str = "0",
    is_sch: str = "0",
    is_dly: str = "0",
    is_flt: str = "0",
) -> dict[str, Any]:
    return {
        "staId": sta_id,
        "stpId": stp_id,
        "staNm": sta_nm,
        "stpDe": stp_de,
        "rn": rn,
        "rt": rt,
        "destSt": "30249",
        "destNm": dest_nm,
        "trDr": tr_dr,
        "prdt": prdt,
        "arrT": arr_t,
        "isApp": is_app,
        "isSch": is_sch,
        "isDly": is_dly,
        "isFlt": is_flt,
        "flags": None,
        "lat": "41.96628",
        "lon": "-87.67864",
        "heading": "270",
    }


def _train_payload(etas: list[dict[str, Any]], tmst: str = "2026-11-30T08:00:00") -> dict[str, Any]:
    return {"ctatt": {"tmst": tmst, "errCd": "0", "errNm": None, "eta": etas}}


def _empty_alerts() -> dict[str, Any]:
    return {"CTAAlerts": {"TimeStamp": "2026-11-30T08:00:00", "ErrorCode": "0", "ErrorMessage": None, "Alert": []}}


def _write_gtfs_stops() -> None:
    d = gtfs.gtfs_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "stops.txt").write_text(
        "stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon,location_type,wheelchair_boarding\n"
        '1850,1850,"Clark & Lake","Clark & Lake, Northbound, NE Corner",41.88570,-87.63090,0,1\n'
        '1851,1851,"Clark & Madison","Clark & Madison, Northbound, NE Corner",41.88200,-87.63090,0,1\n',
        encoding="utf-8",
    )
    gtfs.reset()


def _mcp_call(name: str, args: dict[str, Any]):
    async def go():
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            result = await client.call_tool(name, args)
            return tools, result

    return asyncio.run(go())


# -- train timing, decision clock, rounding, classifications and selection --------------------


def test_train_classifications_wait_tight_missed_and_backup(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _make_eta(rn="401", arr_t="2026-11-30T08:04:00"),  # 4m -> missed (<6m walk)
                _make_eta(rn="402", arr_t="2026-11-30T08:07:00"),  # 7m -> tight (1m margin < 2m buffer)
                _make_eta(rn="403", arr_t="2026-11-30T08:11:00"),  # 11m -> wait (leave in 3m at 08:03)
                _make_eta(rn="404", arr_t="2026-11-30T08:19:00"),  # 19m -> backup (+8m)
            ]
        ),
    )
    http.add("/alerts.aspx", _empty_alerts())

    res = leave.when_to_leave("Damen", line="brown", to="kimball", walk_minutes=6, buffer_minutes=2)
    assert res["mode"] == "train"
    assert res["as_of"] == "2026-11-30T08:00:00-06:00"
    assert res["feed_as_of"] == "2026-11-30T08:00:00-06:00"
    assert res["walk"] == {"minutes": 6.0, "source": "given"}
    assert res["buffer_minutes"] == 2.0
    assert res["lead_minutes"] == 8.0
    assert len(res["recommendations"]) == 1

    rec_grp = res["recommendations"][0]
    assert rec_grp["line"] == "Brown"
    assert rec_grp["direction"] == "Kimball-bound"
    assert rec_grp["action"] == "wait"
    assert rec_grp["confidence"] == "high"
    assert rec_grp["recommended"]["run"] == "403"
    assert rec_grp["recommended"]["leave_at"] == "2026-11-30T08:03:00-06:00"
    assert rec_grp["recommended"]["leave_in_minutes"] == 3.0
    assert rec_grp["recommended"]["margin_minutes"] == 2.0
    assert rec_grp["tight_option"]["run"] == "402"
    assert rec_grp["tight_option"]["leave_at"] == "2026-11-30T08:00:00-06:00"
    assert rec_grp["tight_option"]["leave_in_minutes"] == 0.0
    assert rec_grp["tight_option"]["margin_minutes"] == 1.0
    assert rec_grp["backup"]["run"] == "404"
    assert rec_grp["wait_if_missed_minutes"] == 8.0
    statuses = [d["status"] for d in rec_grp["departures"]]
    assert statuses == ["missed", "tight", "wait", "wait"]
    assert rec_grp["departures"][0]["leave_at"] is None
    assert rec_grp["departures"][0]["margin_minutes"] == -2.0
    assert "or rush now for 08:07" in rec_grp["advice"]
    assert "+8 min" in rec_grp["advice"]


def test_decision_clock_overrides_stale_feed_timestamp(http):
    # Feed stamped 08:00 with an 08:08 train and 6m lead (4m walk + 2m buffer).
    # Asking at 08:03 must NOT say "leave in 2 min" — the 08:02 deadline already passed!
    http.add("/ttarrivals.aspx", _train_payload([_make_eta(rn="401", arr_t="2026-11-30T08:08:00")], tmst="2026-11-30T08:00:00"))
    asked_at = datetime(2026, 11, 30, 8, 3, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=4, buffer_minutes=2, include_alerts=False, now=asked_at)
    assert res["as_of"] == "2026-11-30T08:03:00-06:00"
    assert res["feed_as_of"] == "2026-11-30T08:00:00-06:00"
    grp = res["recommendations"][0]
    assert grp["action"] == "rush"
    assert grp["confidence"] == "medium"  # feed is >2 min stale
    assert grp["recommended"]["leave_at"] == "2026-11-30T08:03:00-06:00"
    assert grp["recommended"]["leave_in_minutes"] == 0.0
    assert grp["recommended"]["margin_minutes"] == 1.0
    assert any("behind current time" in n for n in res["notes"])

    # Asking at 08:05 -> only 3 min left for a 4 min walk -> missed!
    later = datetime(2026, 11, 30, 8, 5, 0, tzinfo=timeutil.CHICAGO)
    res_missed = leave.when_to_leave("Damen", line="brown", walk_minutes=4, buffer_minutes=2, include_alerts=False, now=later)
    assert res_missed["recommendations"][0]["action"] == "none"
    assert res_missed["recommendations"][0]["departures"][0]["status"] == "missed"


def test_bus_countdown_only_reconstructs_from_own_tmstmp(http):
    # Vehicle A has only countdown "8" from older tmstmp 08:00:00 (-> 08:08:00).
    # Vehicle B has newer tmstmp 08:02:00. Asking at 08:03:00: A is 5 min away, NOT 7 min away!
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "1001",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "8",
                },
                {
                    "tmstmp": "20261130 08:02:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "1002",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:15:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "13",
                },
            ]
        }
    }
    http.add("/getpredictions", payload)
    asked_at = datetime(2026, 11, 30, 8, 3, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=4, buffer_minutes=2, include_alerts=False, now=asked_at)
    deps = {d["vehicle"]: d for d in res["recommendations"][0]["departures"]}
    assert deps["1001"]["arrival"] == "2026-11-30T08:08:00-06:00"
    assert deps["1001"]["arrives_in_minutes"] == 5.0
    assert deps["1001"]["status"] == "tight"
    assert deps["1001"]["margin_minutes"] == 1.0


def test_bus_countdown_without_own_tmstmp_is_unknown_not_borrowed(http):
    # Vehicle 1001 has only a 6-min countdown and no tmstmp/prdtm; it must NOT borrow 1002's 08:10 tmstmp.
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "1001",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "6",
                },
                {
                    "tmstmp": "20261130 08:10:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "1002",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:25:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "15",
                },
            ]
        }
    }
    http.add("/getpredictions", payload)
    now_dt = datetime(2026, 11, 30, 8, 10, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=1, buffer_minutes=1, include_alerts=False, now=now_dt)
    grp = res["recommendations"][0]
    by_vid = {d["vehicle"]: d for d in grp["departures"]}
    assert by_vid["1001"]["status"] == "unknown"
    assert by_vid["1001"]["leave_at"] is None
    assert grp["recommended"]["vehicle"] == "1002"


def test_fresh_bus_row_does_not_mask_stale_recommended_vehicle(http):
    # At 08:10, recommended vehicle 1001's prediction is 10 min old (08:00), while vehicle 1002 is fresh (08:10).
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "1001",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:20:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "20",
                },
                {
                    "tmstmp": "20261130 08:10:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "1002",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:30:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "20",
                },
            ]
        }
    }
    http.add("/getpredictions", payload)
    now_dt = datetime(2026, 11, 30, 8, 10, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=4, include_alerts=False, now=now_dt)
    assert res["feed_as_of"] == "2026-11-30T08:10:00-06:00"
    grp = res["recommendations"][0]
    assert grp["recommended"]["vehicle"] == "1001"
    assert grp["confidence"] == "medium"
    assert any("10 min old" in n for n in grp["notes"])


def test_bus_missing_destination_not_backup_and_simultaneous_departure_skips_to_later_backup(http):
    # Vehicles at 08:05 (Howard), 08:05 (Howard simultaneous), 08:10 (missing destination), 08:15 (Howard).
    # Backup must skip both the simultaneous 08:05 vehicle and the 08:10 missing-destination vehicle -> 08:15 (+10 min)!
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "3001",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:05:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "5",
                },
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "3002",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:05:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "5",
                },
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "3003",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "",
                    "prdtm": "20261130 08:10:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "10",
                },
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "3004",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:15:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "15",
                },
            ]
        }
    }
    http.add("/getpredictions", payload)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=2, buffer_minutes=1, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["recommended"]["vehicle"] == "3001"
    assert grp["backup"]["vehicle"] == "3004"
    assert grp["wait_if_missed_minutes"] == 10.0
    assert "+10 min" in grp["advice"]


def test_dst_fall_back_stale_observation_cannot_jump_into_future_fold(http):
    # At 01:30 CST (fold=1), a bus prediction stamped 01:50 with a 5-min countdown must come from
    # the earlier CDT hour (01:50 CDT -> arrival 01:55 CDT, 35 min ago -> missed), NOT 01:50 CST!
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261101 01:50:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "4001",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "5",
                }
            ]
        }
    }
    http.add("/getpredictions", payload)
    now_cst = datetime(2026, 11, 1, 1, 30, 0, tzinfo=timeutil.CHICAGO, fold=1)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=2, buffer_minutes=1, include_alerts=False, now=now_cst)
    assert res["feed_as_of"] == "2026-11-01T01:50:00-05:00"
    grp = res["recommendations"][0]
    assert grp["action"] == "none"
    assert grp["departures"][0]["arrival"] == "2026-11-01T01:55:00-05:00"
    assert grp["departures"][0]["arrives_in_minutes"] == -35.0
    assert grp["departures"][0]["status"] == "missed"


def test_future_observation_timestamp_rejected_on_ordinary_time(http):
    # At 08:00, a bus row stamped 08:20 (+20 min in the future) with a 5-min countdown must NOT anchor an 08:25 wait.
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:20:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "5001",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "5",
                }
            ]
        }
    }
    http.add("/getpredictions", payload)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=2, buffer_minutes=1, include_alerts=False)
    assert res["feed_as_of"] is None
    grp = res["recommendations"][0]
    assert grp["action"] == "none"
    assert grp["departures"][0]["status"] == "unknown"


def test_two_blank_destinations_do_not_match_as_branch_compatible_backup(http):
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "6001",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "",
                    "prdtm": "20261130 08:06:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "6",
                },
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "6002",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "",
                    "prdtm": "20261130 08:16:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "16",
                },
            ]
        }
    }
    http.add("/getpredictions", payload)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=2, buffer_minutes=1, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["recommended"]["vehicle"] == "6001"
    assert grp["backup"] is None
    assert grp["wait_if_missed_minutes"] is None


def test_bus_missing_tmstmp_preserves_none_feed_as_of_and_downgrades_confidence(http):
    # Absolute 08:05 arrival with no tmstmp -> feed_as_of is None (NOT 08:00 query time) and confidence is medium.
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "7001",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:05:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "5",
                }
            ]
        }
    }
    http.add("/getpredictions", payload)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=2, buffer_minutes=1, include_alerts=False)
    assert res["as_of"] == "2026-11-30T08:00:00-06:00"
    assert res["feed_as_of"] is None
    grp = res["recommendations"][0]
    assert grp["recommended"]["vehicle"] == "7001"
    assert grp["confidence"] == "medium"
    assert any("no valid observation timestamp" in n for n in grp["notes"])


def test_conservative_rounding_never_turns_missed_into_leave_now_or_rounds_wait_up(http):
    # 6.04 min walk = 362.4 s -> ceil to 363 s.
    # Arrival at 361 s (08:06:01) with 0 buffer MUST be missed, not leave_now!
    # Arrival at 363 s (08:06:03) is leave_now (0.0 min).
    # Arrival at 512 s (08:08:32) -> leave_in = 149 s = 2.4833 min -> floor to 2.4 min (NOT 2.5!).
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _make_eta(rn="401", arr_t="2026-11-30T08:06:01"),
                _make_eta(rn="402", arr_t="2026-11-30T08:06:03"),
                _make_eta(rn="403", arr_t="2026-11-30T08:08:32"),
            ]
        ),
    )
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=6.04, buffer_minutes=0, include_alerts=False)
    by_run = {d["run"]: d for d in res["recommendations"][0]["departures"]}
    assert by_run["401"]["status"] == "missed"
    assert by_run["401"]["margin_minutes"] == -0.1  # never -0.0
    assert by_run["402"]["status"] == "leave_now"
    assert by_run["402"]["leave_in_minutes"] == 0.0
    assert by_run["403"]["status"] == "wait"
    assert by_run["403"]["leave_in_minutes"] == 2.4


def test_estimated_walk_preserves_second_precision_and_rounds_up(http):
    # Damen Brown is at (41.966286, -87.678639). Pick a point straight south so exact walk is ~362.4s (6.04m).
    from chicago_transit import geo, stations

    damen = stations.index().by_map_id["40090"]
    # Choose speed=1.25 m/s so walk_s = distance_m * 1.25 / 1.25 = distance_m seconds!
    # 0.00326 deg lat ~ 362.5 m -> ceil(362.5) = 363 s (6.05 m -> display 6.1 m).
    origin_lat = damen.lat - 0.00326
    exact_dist = geo.distance_m(origin_lat, damen.lon, damen.lat, damen.lon)
    expected_s = leave._ceil_seconds(exact_dist)
    assert exact_dist > 360.0 and expected_s > 361

    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _make_eta(rn="401", arr_t=f"2026-11-30T08:06:{expected_s - 361:02d}"),  # 1s short -> missed
                _make_eta(rn="402", arr_t=f"2026-11-30T08:06:{expected_s - 360:02d}"),  # exact -> leave_now
            ]
        ),
    )
    res = leave.when_to_leave(
        "Damen",
        line="brown",
        origin=f"{origin_lat:.6f},{damen.lon:.6f}",
        buffer_minutes=0,
        walk_speed_mps=1.25,
        include_alerts=False,
    )
    by_run = {d["run"]: d for d in res["recommendations"][0]["departures"]}
    assert by_run["401"]["status"] == "missed"
    assert by_run["402"]["status"] == "leave_now"


def test_bus_short_turn_backup_requires_compatible_destination(http):
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "2001",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:10:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "10",
                },
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "2002",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Harrison",
                    "prdtm": "20261130 08:13:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "13",
                },
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "2003",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:21:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "21",
                },
            ]
        }
    }
    http.add("/getpredictions", payload)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=4, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["recommended"]["vehicle"] == "2001"
    assert grp["backup"]["vehicle"] == "2003"
    assert grp["wait_if_missed_minutes"] == 11.0
    assert any("Other destination(s) in this direction: Harrison" in n for n in grp["notes"])


def test_train_leave_now_window_and_zero_buffer(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _make_eta(rn="401", arr_t="2026-11-30T08:05:30"),  # missed (<6m)
                _make_eta(rn="402", arr_t="2026-11-30T08:06:30"),  # leave_in 0.5m -> leave_now
            ]
        ),
    )
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=6, buffer_minutes=0, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["action"] == "leave_now"
    assert grp["recommended"]["run"] == "402"
    assert grp["recommended"]["status"] == "leave_now"
    assert grp["recommended"]["leave_in_minutes"] == 0.5
    assert grp["recommended"]["leave_at"] == "2026-11-30T08:00:30-06:00"
    assert grp["tight_option"] is None
    assert http.params("/alerts.aspx") == []  # include_alerts=False skips alerts call


def test_train_rush_fallback_when_only_tight_available(http):
    http.add("/ttarrivals.aspx", _train_payload([_make_eta(rn="401", arr_t="2026-11-30T08:07:00")]))
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=6, buffer_minutes=2, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["action"] == "rush"
    assert grp["recommended"]["run"] == "401"
    assert grp["recommended"]["margin_minutes"] == 1.0
    assert grp["tight_option"] is None
    assert "Rush now" in grp["advice"]
    assert "no later matching train predicted" in grp["advice"]


def test_train_all_missed_returns_action_none_with_long_walk_note(http):
    http.add("/ttarrivals.aspx", _train_payload([_make_eta(rn="401", arr_t="2026-11-30T08:10:00")]))
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=15, buffer_minutes=2, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["action"] == "none"
    assert grp["confidence"] is None
    assert grp["recommended"] is None
    assert any("15-30 min" in n for n in grp["notes"])


def test_ghost_trains_schedule_fault_excluded_and_live_preferred(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _make_eta(rn="401", arr_t="2026-11-30T08:09:00", is_sch="1", is_flt="1"),  # excluded fault
                _make_eta(rn="402", arr_t="2026-11-30T08:11:00", is_sch="1", is_flt="0"),  # timetable only
                _make_eta(rn="403", arr_t="2026-11-30T08:14:00", is_sch="0", is_flt="0"),  # tracked live
                _make_eta(rn="404", arr_t="2026-11-30T08:22:00", is_sch="1", is_flt="0"),  # next scheduled backup
            ]
        ),
    )
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=5, buffer_minutes=2, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["recommended"]["run"] == "403"
    assert grp["confidence"] == "high"
    assert grp["backup"]["run"] == "404"
    assert grp["wait_if_missed_minutes"] == 8.0
    assert grp["departures"][0]["status"] == "excluded"
    assert grp["departures"][0]["excluded_reason"] == "schedule_fault"
    assert any("Passed over earlier timetable-only" in n for n in grp["notes"])
    assert any("Excluded 1 schedule fault" in n for n in grp["notes"])


def test_scheduled_only_fallback_sets_low_confidence(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload([_make_eta(rn="401", arr_t="2026-11-30T08:12:00", is_sch="1", is_flt="0")]),
    )
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=5, buffer_minutes=2, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["recommended"]["run"] == "401"
    assert grp["confidence"] == "low"
    assert "scheduled, not tracked yet" in grp["advice"]
    assert any("timetable" in n for n in grp["notes"])


def test_delayed_train_lowers_confidence_and_keeps_backup(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _make_eta(rn="401", arr_t="2026-11-30T08:10:00", is_dly="1"),
                _make_eta(rn="402", arr_t="2026-11-30T08:15:00", is_dly="0"),
            ]
        ),
    )
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=5, buffer_minutes=2, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["recommended"]["run"] == "401"
    assert grp["recommended"]["delayed"] is True
    assert grp["confidence"] == "low"
    assert grp["backup"]["run"] == "402"
    assert grp["wait_if_missed_minutes"] == 5.0
    assert any("flagged delayed" in n for n in grp["notes"])


# -- DST spring-forward and fall-back ---------------------------------------------------------


def test_dst_spring_forward_and_nonexistent_wall_time(http):
    # 2026-03-08: 02:00 CST jumps to 03:00 CDT.
    # At 01:55 CST, a train arriving at 03:05 CDT is 10 real minutes away; 02:30 does not exist.
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _make_eta(rn="401", prdt="2026-03-08T01:55:00", arr_t="2026-03-08T03:05:00"),
                _make_eta(rn="402", prdt="2026-03-08T01:55:00", arr_t="2026-03-08T02:30:00"),
            ],
            tmst="2026-03-08T01:55:00",
        ),
    )
    now_dt = datetime(2026, 3, 8, 1, 55, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=6, buffer_minutes=2, include_alerts=False, now=now_dt)
    by_run = {d["run"]: d for d in res["recommendations"][0]["departures"]}
    assert by_run["401"]["arrives_in_minutes"] == 10.0
    assert by_run["401"]["leave_in_minutes"] == 2.0
    assert by_run["401"]["leave_at"] == "2026-03-08T01:57:00-06:00"
    assert by_run["402"]["status"] == "unknown"


def test_dst_fall_back_crossing_repeated_hour_and_second_hour(http):
    # 2026-11-01: 01:00-01:59 repeats (CDT -05:00 fold=0, then CST -06:00 fold=1).
    # Crossing: 01:55 CDT -> 01:05 CST is +10 min (NOT -50 min!).
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [_make_eta(rn="401", prdt="2026-11-01T01:55:00", arr_t="2026-11-01T01:05:00")],
            tmst="2026-11-01T01:55:00",
        ),
    )
    now_cdt = datetime(2026, 11, 1, 1, 55, 0, tzinfo=timeutil.CHICAGO, fold=0)
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=6, buffer_minutes=2, include_alerts=False, now=now_cdt)
    rec = res["recommendations"][0]["recommended"]
    assert rec["arrival"] == "2026-11-01T01:05:00-06:00"
    assert rec["arrives_in_minutes"] == 10.0
    assert rec["leave_in_minutes"] == 2.0
    assert rec["leave_at"] == "2026-11-01T01:57:00-05:00"

    # Inside the second 1 AM hour (CST fold=1): 01:10 CST -> 01:20 CST is +10 min.
    net.clear_cache()
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [_make_eta(rn="402", prdt="2026-11-01T01:10:00", arr_t="2026-11-01T01:20:00")],
            tmst="2026-11-01T01:10:00",
        ),
    )
    now_cst = datetime(2026, 11, 1, 1, 10, 0, tzinfo=timeutil.CHICAGO, fold=1)
    res2 = leave.when_to_leave("Damen", line="brown", walk_minutes=6, buffer_minutes=2, include_alerts=False, now=now_cst)
    rec2 = res2["recommendations"][0]["recommended"]
    assert rec2["arrival"] == "2026-11-01T01:20:00-06:00"
    assert rec2["arrives_in_minutes"] == 10.0
    assert rec2["leave_at"] == "2026-11-01T01:12:00-06:00"

    # Genuinely unresolvable ambiguous arrival (01:02 CST with arrT 01:55 -> -7m CDT or +53m CST) -> unknown.
    net.clear_cache()
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [_make_eta(rn="403", prdt="2026-11-01T01:02:00", arr_t="2026-11-01T01:55:00")],
            tmst="2026-11-01T01:02:00",
        ),
    )
    now_amb = datetime(2026, 11, 1, 1, 2, 0, tzinfo=timeutil.CHICAGO, fold=1)
    res3 = leave.when_to_leave("Damen", line="brown", walk_minutes=5, buffer_minutes=2, include_alerts=False, now=now_amb)
    assert res3["recommendations"][0]["action"] == "none"
    assert res3["recommendations"][0]["departures"][0]["status"] == "unknown"
    assert any("ambiguous DST" in n for n in res3["recommendations"][0]["notes"])


# -- direction/destination filtering, multi-branch backup & grouping --------------------------


def test_unfiltered_station_groups_by_line_and_direction(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))
    http.add("/alerts.aspx", load("alerts.json"))
    now_dt = datetime(2026, 11, 30, 8, 0, 30, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave("Clark/Lake", walk_minutes=2, buffer_minutes=1, now=now_dt)
    keys = [(g["line"], g["direction"]) for g in res["recommendations"]]
    assert keys == [
        ("Blue", "O'Hare-bound"),
        ("Brown", "Kimball-bound"),
        ("Orange", "Midway-bound"),
        ("Pink", "54th/Cermak-bound"),
    ]
    by_line = {g["line"]: g for g in res["recommendations"]}
    assert by_line["Blue"]["action"] == "none"  # 0.7 min < 2 min walk
    assert by_line["Brown"]["action"] == "leave_now"  # 3.5 min - 3 min lead = 0.5 min
    assert by_line["Brown"]["confidence"] == "high"  # State/Lake closure (112148) is about State/Lake, not Clark/Lake
    assert "112148" not in {a["id"] for a in res["alerts"]}
    assert by_line["Orange"]["action"] == "wait"
    assert by_line["Orange"]["confidence"] == "low"  # delayed
    assert by_line["Pink"]["action"] == "none"  # schedule_fault excluded


def test_to_filter_handles_short_turns_branches_loop_tracks_and_compound_track_queries(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                # Green southbound two branches at Clark/Lake Inner Loop (30074 E)
                _make_eta(sta_id="40380", stp_id="30074", sta_nm="Clark/Lake", rn="601", rt="G", dest_nm="Ashland/63rd", tr_dr="5", arr_t="2026-11-30T08:10:00"),
                _make_eta(sta_id="40380", stp_id="30074", sta_nm="Clark/Lake", rn="602", rt="G", dest_nm="Cottage Grove", tr_dr="5", arr_t="2026-11-30T08:15:00"),
                # Orange at Clark/Lake Inner Loop (30074 E), dest=Midway
                _make_eta(sta_id="40380", stp_id="30074", sta_nm="Clark/Lake", rn="701", rt="Org", dest_nm="Midway", tr_dr="5", arr_t="2026-11-30T08:12:00"),
                # Brown at Clark/Lake Outer Loop (30075 W), dest=Kimball
                _make_eta(sta_id="40380", stp_id="30075", sta_nm="Clark/Lake", rn="401", rt="Brn", dest_nm="Kimball", tr_dr="1", arr_t="2026-11-30T08:11:00"),
                # Blue short-turn to UIC-Halsted AND full-length to Forest Park (both 30374 S)
                _make_eta(sta_id="40380", stp_id="30374", sta_nm="Clark/Lake", rn="101", rt="Blue", dest_nm="UIC-Halsted", tr_dr="5", arr_t="2026-11-30T08:13:00"),
                _make_eta(sta_id="40380", stp_id="30374", sta_nm="Clark/Lake", rn="103", rt="Blue", dest_nm="Forest Park", tr_dr="5", arr_t="2026-11-30T08:18:00"),
                # Blue to O'Hare (30375 N)
                _make_eta(sta_id="40380", stp_id="30375", sta_nm="Clark/Lake", rn="102", rt="Blue", dest_nm="O'Hare", tr_dr="1", arr_t="2026-11-30T08:14:00"),
            ]
        ),
    )

    # Cottage Grove does NOT match Ashland/63rd
    cg = leave.when_to_leave("Clark/Lake", to="Cottage Grove", walk_minutes=3, include_alerts=False)
    assert [d["run"] for g in cg["recommendations"] for d in g["departures"]] == ["602"]

    # "Loop" does NOT falsely match Orange Midway train on Inner Loop track
    lp = leave.when_to_leave("Clark/Lake", to="Loop", walk_minutes=3, include_alerts=False)
    assert lp["recommendations"] == []
    assert any("No upcoming trains matched to='Loop'" in n for n in lp["notes"])

    # Track filters match track AND apply any additional destination constraints
    inner = leave.when_to_leave("Clark/Lake", to="Inner Loop", walk_minutes=3, include_alerts=False)
    assert {d["run"] for g in inner["recommendations"] for d in g["departures"]} == {"601", "602", "701"}
    inner_midway = leave.when_to_leave("Clark/Lake", to="Inner Loop Midway", walk_minutes=3, include_alerts=False)
    assert [d["run"] for g in inner_midway["recommendations"] for d in g["departures"]] == ["701"]
    inner_kimball = leave.when_to_leave("Clark/Lake", to="Inner Loop Kimball", walk_minutes=3, include_alerts=False)
    assert inner_kimball["recommendations"] == []
    outer = leave.when_to_leave("Clark/Lake", to="ccw", walk_minutes=3, include_alerts=False)
    assert {d["run"] for g in outer["recommendations"] for d in g["departures"]} == {"401"}

    # Named terminus "Forest Pk" matches ONLY the full-length Forest Park run, NEVER the UIC-Halsted short-turn!
    fp = leave.when_to_leave("Clark/Lake", to="Forest Pk", walk_minutes=3, include_alerts=False)
    assert [d["run"] for g in fp["recommendations"] for d in g["departures"]] == ["103"]

    # Compass "S" matches BOTH southbound Blue runs (short-turn and full-length)
    south = leave.when_to_leave("Clark/Lake", to="S", walk_minutes=3, include_alerts=False)
    assert [d["run"] for g in south["recommendations"] for d in g["departures"]] == ["101", "103"]

    # "ohare" matches "O'Hare" without apostrophe
    oh = leave.when_to_leave("Clark/Lake", to="ohare", walk_minutes=3, include_alerts=False)
    assert [d["run"] for g in oh["recommendations"] for d in g["departures"]] == ["102"]

    # Compass "N" matches only N platform (30375)
    north = leave.when_to_leave("Clark/Lake", to="N", walk_minutes=3, include_alerts=False)
    assert [d["run"] for g in north["recommendations"] for d in g["departures"]] == ["102"]


def test_unfiltered_multi_branch_backup_and_tight_require_compatible_destination(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                # Tight Cottage Grove at 08:06 should NOT become tight_option for Ashland/63rd!
                _make_eta(sta_id="40380", stp_id="30074", sta_nm="Clark/Lake", rn="600", rt="G", dest_nm="Cottage Grove", tr_dr="5", arr_t="2026-11-30T08:06:00"),
                _make_eta(sta_id="40380", stp_id="30074", sta_nm="Clark/Lake", rn="601", rt="G", dest_nm="Ashland/63rd", tr_dr="5", arr_t="2026-11-30T08:10:00"),
                _make_eta(sta_id="40380", stp_id="30074", sta_nm="Clark/Lake", rn="602", rt="G", dest_nm="Cottage Grove", tr_dr="5", arr_t="2026-11-30T08:15:00"),
                _make_eta(sta_id="40380", stp_id="30074", sta_nm="Clark/Lake", rn="603", rt="G", dest_nm="Ashland/63rd", tr_dr="5", arr_t="2026-11-30T08:22:00"),
            ]
        ),
    )
    res = leave.when_to_leave("Clark/Lake", line="green", walk_minutes=5, buffer_minutes=2, include_alerts=False)
    grp = res["recommendations"][0]
    assert grp["recommended"]["run"] == "601"
    assert grp["tight_option"] is None  # 600 is Cottage Grove, not Ashland/63rd
    assert grp["backup"]["run"] == "603"  # skips Cottage Grove 602!
    assert grp["wait_if_missed_minutes"] == 12.0
    assert any("Other destination(s) in this direction: Cottage Grove" in n for n in grp["notes"])


def test_purple_line_multi_branch_to_loop_excludes_howard_shuttle(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _make_eta(sta_id="40050", stp_id="30010", sta_nm="Davis", rn="501", rt="P", dest_nm="Howard", tr_dr="5", arr_t="2026-11-30T08:10:00"),
                _make_eta(sta_id="40050", stp_id="30010", sta_nm="Davis", rn="502", rt="P", dest_nm="Loop", tr_dr="5", arr_t="2026-11-30T08:16:00"),
            ]
        ),
    )
    res = leave.when_to_leave("Davis", line="purple", to="Loop", walk_minutes=3, include_alerts=False)
    assert [d["run"] for g in res["recommendations"] for d in g["departures"]] == ["502"]


# -- origin, walk estimation, auto-nearest station, platform ids ------------------------------


def test_origin_estimates_walk_and_picks_nearest_l_station(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload([_make_eta(sta_id="40380", stp_id="30075", sta_nm="Clark/Lake", rn="412", rt="Brn", arr_t="2026-11-30T08:15:00")]),
    )
    res = leave.when_to_leave(origin="41.8873,-87.6309", line="brown", include_alerts=False)
    assert res["target"]["station"]["map_id"] == "40380"
    assert res["walk"]["source"] == "estimated"
    assert 130 <= res["walk"]["distance_m"] <= 230
    assert res["walk"]["minutes"] > 0
    assert any("Picked nearest Brown Line 'L' station" in n for n in res["notes"])
    assert any("grid factor" in n for n in res["notes"])


def test_origin_plus_explicit_walk_uses_given_walk(http):
    http.add("/ttarrivals.aspx", _train_payload([_make_eta(sta_id="40380", stp_id="30075", sta_nm="Clark/Lake", rn="412", rt="Brn", arr_t="2026-11-30T08:15:00")]))
    res = leave.when_to_leave("Clark/Lake", origin="State/Lake", walk_minutes=7, include_alerts=False)
    assert res["walk"]["source"] == "given"
    assert res["walk"]["minutes"] == 7.0
    assert res["walk"]["distance_m"] > 0
    assert res["origin"]["label"] == "State/Lake"


def test_default_walk_zero_adds_note(http):
    http.add("/ttarrivals.aspx", _train_payload([_make_eta(arr_t="2026-11-30T08:10:00")]))
    res = leave.when_to_leave("Damen", line="brown", include_alerts=False)
    assert res["walk"] == {"minutes": 0.0, "source": "default"}
    assert any("assuming 0 min walk" in n for n in res["notes"])


def test_platform_stop_id_and_platform_line_mismatch(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_single.json"))
    now_dt = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave("30166", walk_minutes=2, include_alerts=False, now=now_dt)
    assert res["target"]["platform"]["stop_id"] == "30166"
    assert http.params("/ttarrivals.aspx")[0]["stpid"] == "30166"

    with pytest.raises(NotFound, match="not served by the Blue Line"):
        leave.when_to_leave("30075", line="blue", walk_minutes=2, include_alerts=False)


def test_numeric_bus_stop_id_passed_as_station_gives_helpful_hint():
    with pytest.raises(NotFound, match="--bus-stop 1850"):
        leave.when_to_leave("1850", walk_minutes=3)


# -- alerts integration -----------------------------------------------------------------------


def test_train_alerts_scoping_directional_delay_and_state_lake_closure(http):
    # Blue at Clark/Lake gets Clark/Lake station alert + Blue line ttim alert, NOT elevators elsewhere or State/Lake
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [_make_eta(sta_id="40380", stp_id="30375", sta_nm="Clark/Lake", rn="121", rt="Blue", dest_nm="O'Hare", tr_dr="1", arr_t="2026-11-30T08:15:00")]
        ),
    )
    http.add("/alerts.aspx", load("alerts.json"))
    res = leave.when_to_leave("Clark/Lake", line="blue", walk_minutes=4)
    ids = {a["id"] for a in res["alerts"]}
    assert ids == {"118659", "118774"}
    assert res["alerts"][0]["scope"] == "station"
    assert res["alerts"][1]["scope"] == "line"
    assert res["recommendations"][0]["confidence"] == "medium"
    assert any("Train Tracker" in n for n in res["recommendations"][0]["notes"])

    # State/Lake picks up the headline-only State/Lake closure as a station alert
    res_sl = leave.when_to_leave("State/Lake", line="brown", walk_minutes=4)
    assert any(a["id"] == "112148" and a["scope"] == "station" for a in res_sl["alerts"])

    # Line-only alert naming one terminus ("Trains to Howard delayed") MUST NOT be dropped at Addison!
    alerts_with_howard = load("alerts.json")
    alerts_with_howard["CTAAlerts"]["Alert"].append(
        {
            "AlertId": "999888",
            "Headline": "Trains to Howard delayed",
            "Impact": "Significant Delays",
            "SeverityScore": "70",
            "MajorAlert": "1",
            "ttim": "1",
            "ImpactedService": {"Service": {"ServiceType": "R", "ServiceId": "Red", "ServiceName": "Red Line"}},
        }
    )
    net.clear_cache()
    http.add("/alerts.aspx", alerts_with_howard)
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [_make_eta(sta_id="41420", stp_id="30273", sta_nm="Addison", rn="801", rt="Red", dest_nm="Howard", tr_dr="1", arr_t="2026-11-30T08:15:00")]
        ),
    )
    res_red = leave.when_to_leave("Addison", line="red", walk_minutes=4)
    assert [a["id"] for a in res_red["alerts"]] == ["999888"]  # Berwyn elevator (T:40340) excluded, Howard delay KEPT!
    assert res_red["alerts"][0]["scope"] == "line"
    assert res_red["recommendations"][0]["confidence"] == "medium"


def test_purple_express_ttim_alert_affects_purple_group(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload([_make_eta(sta_id="40050", stp_id="30010", sta_nm="Davis", rn="502", rt="P", dest_nm="Loop", tr_dr="5", arr_t="2026-11-30T08:15:00")]),
    )
    http.add(
        "/alerts.aspx",
        {
            "CTAAlerts": {
                "ErrorCode": "0",
                "Alert": [
                    {
                        "AlertId": "999",
                        "Headline": "Purple Line Express Delays",
                        "Impact": "Minor Delays",
                        "SeverityScore": "40",
                        "MajorAlert": "0",
                        "ttim": "1",
                        "ImpactedService": {"Service": {"ServiceType": "R", "ServiceId": "Pexp", "ServiceName": "Purple Express"}},
                    }
                ],
            }
        },
    )
    res = leave.when_to_leave("Davis", line="purple", walk_minutes=4)
    assert len(res["alerts"]) == 1
    assert res["recommendations"][0]["confidence"] == "medium"


def test_alerts_failure_degrades_gracefully(http):
    http.add("/ttarrivals.aspx", _train_payload([_make_eta(arr_t="2026-11-30T08:15:00")]))
    http.add("/alerts.aspx", httpx.Response(503, text="down"))
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=4)
    assert res["recommendations"][0]["recommended"]["run"] == "401"
    assert res["alerts"] == []
    assert any("Alerts unavailable" in n for n in res["notes"])


# -- bus mode ---------------------------------------------------------------------------------


def test_bus_mode_default_buffer_canceled_and_alerts(http):
    payload = load("bus_predictions.json")
    payload["bustime-response"]["prd"].extend(
        [
            {
                **payload["bustime-response"]["prd"][0],
                "vid": "9001",
                "prdtm": "20261130 08:06:05",
                "prdctdn": "6",
                "dyn": 1,  # canceled
            },
            {
                **payload["bustime-response"]["prd"][0],
                "vid": "9002",
                "prdtm": "20261130 08:07:05",
                "prdctdn": "7",
                "dyn": 4,  # drop-off only
            },
            {
                **payload["bustime-response"]["prd"][0],
                "vid": "9003",
                "prdtm": "20261130 08:14:05",
                "prdctdn": "14",
                "dly": False,
                "dyn": 0,
            },
        ]
    )
    http.add("/getpredictions", payload)
    http.add("/alerts.aspx", load("alerts.json"))

    now_dt = datetime(2026, 11, 30, 8, 0, 5, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave(bus_stop="1850", bus_route="22", to="northbound", walk_minutes=4, now=now_dt)
    assert res["mode"] == "bus"
    assert res["as_of"] == "2026-11-30T08:00:05-06:00"
    assert res["feed_as_of"] == "2026-11-30T08:00:05-06:00"
    assert res["buffer_minutes"] == 1.0
    assert res["lead_minutes"] == 5.0
    assert len(res["recommendations"]) == 1

    grp = res["recommendations"][0]
    assert grp["route"] == "22"
    assert grp["direction"] == "Northbound"
    assert grp["stop_id"] == "1850"
    assert grp["stop"] == "Clark & Lake"
    assert grp["recommended"]["vehicle"] == "1310"
    assert grp["recommended"]["leave_in_minutes"] == 4.0
    assert grp["recommended"]["leave_at"] == "2026-11-30T08:04:05-06:00"
    assert grp["confidence"] == "low"  # 1310 is delayed
    assert grp["backup"]["vehicle"] == "9003"
    assert grp["wait_if_missed_minutes"] == 5.0
    assert any("canceled" in n for n in grp["notes"])
    assert any("drop off only" in n for n in grp["notes"])
    assert [a["id"] for a in res["alerts"]] == ["93306"]
    assert res["alerts"][0]["scope"] == "bus_route"


def test_bus_mode_origin_walk_and_unmatched_or_missing_stop_ids(http):
    _write_gtfs_stops()
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Lake",
                    "stpid": "1850",
                    "vid": "8184",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:12:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "12",
                },
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Madison",
                    "stpid": "1851",
                    "vid": "8185",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:10:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "10",
                },
                {
                    # Unexpected stop id not requested -> must be ignored, never given 0m walk!
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Wrong Stop",
                    "stpid": "9999",
                    "vid": "8999",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:03:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "3",
                },
                {
                    # Missing stop id on multi-stop query -> must be ignored, NOT assigned to 1850!
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Unknown Stop",
                    "stpid": "",
                    "vid": "8998",
                    "rt": "22",
                    "rtdir": "Northbound",
                    "des": "Howard",
                    "prdtm": "20261130 08:09:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "9",
                },
            ]
        }
    }
    http.add("/getpredictions", payload)

    # Single stop with origin
    single = leave.when_to_leave(bus_stop="1850", origin="41.8830,-87.6309", include_alerts=False)
    assert single["walk"]["source"] == "estimated"
    assert single["walk"]["minutes"] > 0
    assert single["lead_minutes"] == round(single["walk"]["minutes"] + 1.0, 1)
    # On single-stop query, missing stpid row 8998 IS attributed to 1850 (the only stop), while 9999 & 1851 are ignored
    vids_single = {d["vehicle"] for g in single["recommendations"] for d in g["departures"]}
    assert vids_single == {"8184", "8998"}
    assert any("unrequested stop" in n for n in single["notes"])

    # Multiple stops with origin -> per-stop walk times, missing & unexpected stop rows ignored
    multi = leave.when_to_leave(bus_stop=["1850", "1851"], origin="41.8825,-87.6309", include_alerts=False)
    assert multi["walk"]["minutes"] is None
    assert "1850" in multi["walk"]["by_stop"] and "1851" in multi["walk"]["by_stop"]
    assert multi["walk"]["by_stop"]["1851"]["minutes"] < multi["walk"]["by_stop"]["1850"]["minutes"]
    by_stop = {g["stop_id"]: g for g in multi["recommendations"]}
    assert set(by_stop) == {"1850", "1851"}
    assert by_stop["1851"]["walk_minutes"] < by_stop["1850"]["walk_minutes"]
    assert all(d["vehicle"] not in {"8998", "8999"} for g in multi["recommendations"] for d in g["departures"])
    assert any("missing stop_id" in n for n in multi["notes"])
    assert any("unrequested stop" in n for n in multi["notes"])


def test_bus_mode_origin_without_gtfs_raises_clear_error():
    with pytest.raises(NotFound, match="sync --gtfs"):
        leave.when_to_leave(bus_stop="1850", origin="41.8830,-87.6309", include_alerts=False)


# -- deduplication & CLI star uniqueness ------------------------------------------------------


def test_duplicate_feed_rows_deduplicated_no_same_run_backup_and_single_star(http):
    dup = _make_eta(rn="401", arr_t="2026-11-30T08:12:00")
    http.add("/ttarrivals.aspx", _train_payload([dup, dict(dup)]))
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=4, buffer_minutes=2, include_alerts=False)
    grp = res["recommendations"][0]
    assert len(grp["departures"]) == 1
    assert grp["backup"] is None
    assert grp["wait_if_missed_minutes"] is None

    # Even if a synthetic response contains duplicate departure dicts, fmt_leave stars at most one row
    synthetic = json.loads(json.dumps(res))
    synthetic["recommendations"][0]["departures"].append(dict(synthetic["recommendations"][0]["departures"][0]))
    rendered = cli.fmt_leave(synthetic)
    assert rendered.count(" *") == 1


# -- validation & key safety ------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({}, "Give a station, bus_stop, or origin"),
        ({"station": "Clark/Lake", "bus_stop": "1850"}, "not both"),
        ({"bus_stop": "1850", "line": "red"}, "not bus stops"),
        ({"station": "Clark/Lake", "bus_route": "22"}, "only to bus stops"),
        ({"line": "red", "bus_route": "22"}, "not both"),
        ({"bus_route": "22"}, "Give bus_stop"),
        ({"station": "Clark/Lake", "to": "!!!"}, "Cannot read direction/destination"),
        ({"station": "Clark/Lake", "walk_minutes": -1}, "negative"),
        ({"station": "Clark/Lake", "walk_minutes": float("nan")}, "finite"),
        ({"station": "Clark/Lake", "walk_minutes": 1e308}, "at most"),
        ({"station": "Clark/Lake", "walk_minutes": True}, "number"),
        ({"station": "Clark/Lake", "buffer_minutes": -0.5}, "negative"),
        ({"station": "Clark/Lake", "buffer_minutes": 1e308}, "at most"),
        ({"station": "Clark/Lake", "walk_speed_mps": 0}, "at least"),
        ({"station": "Clark/Lake", "walk_speed_mps": 1e-308}, "at least"),
        ({"station": "Clark/Lake", "walk_speed_mps": 99}, "at most"),
    ],
)
def test_validation_rejects_bad_arguments(http, kwargs, match):
    with pytest.raises(ValueError, match=match):
        leave.when_to_leave(**kwargs)
    assert http.requests == []


def test_missing_keys_and_error_redaction(http, no_keys):
    with pytest.raises(MissingAPIKey, match="CTA_TRAIN_API_KEY"):
        leave.when_to_leave("Clark/Lake", walk_minutes=5)
    with pytest.raises(MissingAPIKey, match="CTA_BUS_API_KEY"):
        leave.when_to_leave(bus_stop="1850", walk_minutes=5)


def test_upstream_errors_never_leak_api_keys(http):
    http.add("/ttarrivals.aspx", {"ctatt": {"errCd": "500", "errNm": f"bad key={TRAIN_KEY}"}})
    with pytest.raises(UpstreamError) as train_err:
        leave.when_to_leave("Clark/Lake", walk_minutes=5, include_alerts=False)
    assert TRAIN_KEY not in str(train_err.value)

    http.add("/getpredictions", {"bustime-response": {"error": [{"msg": f"boom key={BUS_KEY}"}]}})
    with pytest.raises(UpstreamError) as bus_err:
        leave.when_to_leave(bus_stop="1850", walk_minutes=5, include_alerts=False)
    assert BUS_KEY not in str(bus_err.value)


def test_ambiguous_station_bubbles_up_candidates(http):
    with pytest.raises(Ambiguous, match="40220"):
        leave.when_to_leave("western", walk_minutes=5)
    assert http.requests == []


# -- CLI and MCP integration ------------------------------------------------------------------


def test_cli_leave_table_json_and_control_char_sanitization(http, capsys):
    payload = load("tt_arrivals_clark_lake.json")
    payload["ctatt"]["eta"][0]["destNm"] = "Kimball\x1b]0;pwn\x07"
    http.add("/ttarrivals.aspx", payload)
    http.add("/alerts.aspx", load("alerts.json"))

    assert cli.main(["leave", "Clark/Lake", "--line", "brown", "--walk", "1", "--buffer", "1"]) == 0
    out = capsys.readouterr().out
    assert "Clark/Lake" in out
    assert "Brown · Kimball-bound" in out
    assert "WAIT" in out
    assert "\\u001b]0;pwn\\u0007" in out
    assert not any(ch in out for ch in "\x1b\x07")

    assert cli.main(["leave", "Clark/Lake", "--line", "brown", "--walk", "1", "--json"]) == 0
    raw_out = capsys.readouterr().out
    assert not any(ch in raw_out for ch in "\x1b\x07")
    data = json.loads(raw_out)
    assert data["mode"] == "train"
    assert data["recommendations"][0]["recommended"]["run"] == "412"


def test_cli_leave_bus_mode(http, capsys):
    http.add("/getpredictions", load("bus_predictions.json"))
    http.add("/alerts.aspx", load("alerts.json"))
    assert cli.main(["leave", "--bus-stop", "1850", "--route", "22", "--walk", "4"]) == 0
    out = capsys.readouterr().out
    assert "Route 22 · Northbound" in out
    assert "1850" in out


def test_mcp_when_to_leave_registered_read_only_and_answers(http):
    http.add("/ttarrivals.aspx", _train_payload([_make_eta(arr_t="2026-11-30T08:12:00")]))
    http.add("/alerts.aspx", _empty_alerts())

    tools, result = _mcp_call(
        "when_to_leave",
        {"station": "Damen", "line": "brown", "to": "kimball", "walk_minutes": 5},
    )
    by_name = {t.name: t for t in tools}
    assert "when_to_leave" in by_name
    assert by_name["when_to_leave"].annotations.read_only_hint is True
    assert not result.is_error
    data = result.structured_content
    assert data["mode"] == "train"
    assert data["recommendations"][0]["action"] == "wait"
    assert data["recommendations"][0]["recommended"]["leave_in_minutes"] == 5.0


def test_mcp_when_to_leave_returns_tool_error_on_bad_input(http):
    _, result = _mcp_call("when_to_leave", {})
    assert result.is_error
    assert "Give a station, bus_stop, or origin" in result.content[0].text


# -- review fixes (2026-12-04) -----------------------------------------------------------------


def test_due_bus_with_future_observation_is_not_pushed_later(http):
    # At 08:00 a DUE bus stamped 08:02 (within tolerated skew), no prdtm: never "wait 2 min".
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:02:00",
                    "typ": "A",
                    "stpnm": "Clark & Division",
                    "stpid": "1850",
                    "vid": "4001",
                    "rt": "22",
                    "rtdir": "Southbound",
                    "des": "Harrison",
                    "prdtm": "",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "DUE",
                }
            ]
        }
    }
    http.add("/getpredictions", payload)
    now_dt = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=0, buffer_minutes=0, include_alerts=False, now=now_dt)
    dep = res["recommendations"][0]["departures"][0]
    assert dep["arrives_in_minutes"] == 0
    assert res["recommendations"][0]["action"] != "wait"


def test_named_terminus_abstains_on_row_without_destination(http):
    # Blue trDr=5 carries UIC-Halsted short turns: a row with no destNm must not count as Forest Park.
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [_make_eta(sta_id="40380", stp_id="30375", sta_nm="Clark/Lake", rn="221", rt="Blue", dest_nm="", tr_dr="5", arr_t="2026-11-30T08:08:00")]
        ),
    )
    now_dt = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave("Clark/Lake", line="blue", to="Forest Park", walk_minutes=2, include_alerts=False, now=now_dt)
    assert all(g.get("recommended") is None for g in res["recommendations"])


def test_state_lake_closure_not_shown_at_other_stations(http):
    http.add("/ttarrivals.aspx", _train_payload([_make_eta()]))  # Brown at Damen
    http.add("/alerts.aspx", load("alerts.json"))
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=2, now=datetime(2026, 11, 30, 8, 0, tzinfo=timeutil.CHICAGO))
    assert "112148" not in {a["id"] for a in res["alerts"]}


def test_cli_table_hides_already_departed_rows(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [
                _make_eta(rn="401", prdt="2026-11-30T07:59:00", arr_t="2026-11-30T07:59:48"),
                _make_eta(rn="402", prdt="2026-11-30T07:59:00", arr_t="2026-11-30T08:12:00"),
            ]
        ),
    )
    now_dt = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave("Damen", line="brown", walk_minutes=2, include_alerts=False, now=now_dt)
    assert any(d["arrives_in_minutes"] < 0 for d in res["recommendations"][0]["departures"])  # kept in JSON
    out = cli.fmt_leave(res)
    assert "-0.2 min" not in out and "12 min" in out


def test_data_dir_falls_back_to_legacy_chitransit_dir(tmp_path, monkeypatch):
    from chicago_transit import config

    monkeypatch.delenv("CHICAGO_TRANSIT_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))  # Windows base
    assert config.data_dir() == tmp_path / "chicago-transit"
    (tmp_path / "chitransit").mkdir()
    assert config.data_dir() == tmp_path / "chitransit"
    (tmp_path / "chicago-transit").mkdir()
    assert config.data_dir() == tmp_path / "chicago-transit"


def test_due_bus_with_future_prdtm_is_not_a_wait(http):
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:02:00",
                    "typ": "A",
                    "stpnm": "Clark & Division",
                    "stpid": "1850",
                    "vid": "4001",
                    "rt": "22",
                    "rtdir": "Southbound",
                    "des": "Harrison",
                    "prdtm": "20261130 08:02:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "DUE",
                },
                {
                    "tmstmp": "20261130 08:00:00",
                    "typ": "A",
                    "stpnm": "Clark & Division",
                    "stpid": "1850",
                    "vid": "4002",
                    "rt": "22",
                    "rtdir": "Southbound",
                    "des": "Harrison",
                    "prdtm": "20261130 08:10:00",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "10",
                },
            ]
        }
    }
    http.add("/getpredictions", payload)
    now_dt = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=0, buffer_minutes=0, include_alerts=False, now=now_dt)
    deps = res["recommendations"][0]["departures"]
    assert deps[0]["arrives_in_minutes"] == 0 and deps[0]["status"] != "wait"
    assert deps[1]["arrives_in_minutes"] == 10  # ordinary future prdtm untouched


@pytest.mark.parametrize(
    ("headline", "scope"),
    [
        ("State/Lake Elevated Station Temporary Closure", "other_station"),
        ("State/Lake Station Closed", "other_station"),
        ("Brown Line delayed due to State/Lake station closure", None),
        ("Trains to Howard delayed", None),
        ("Elevator at State/Lake station closed", None),
        ("State/Lake Red Station Closure", None),
    ],
)
def test_station_closure_headline_allowlist(headline, scope):
    from chicago_transit import alerts, stations

    alert = {"Headline": headline, "ImpactedService": {"Service": [{"ServiceType": "R", "ServiceId": "Brn"}, {"ServiceType": "R", "ServiceId": "Red"}]}}
    clark_lake = stations.index().by_map_id["40380"]
    assert alerts.station_scope(alert, clark_lake) == scope


def test_no_match_note_says_destination_unknown(http):
    http.add(
        "/ttarrivals.aspx",
        _train_payload(
            [_make_eta(sta_id="40380", stp_id="30375", sta_nm="Clark/Lake", rn="221", rt="Blue", dest_nm="", tr_dr="5", arr_t="2026-11-30T08:08:00")]
        ),
    )
    now_dt = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave("Clark/Lake", line="blue", to="Forest Park", walk_minutes=2, include_alerts=False, now=now_dt)
    text = " ".join(res["notes"])
    assert "destination unknown" in text and "Forest Park-bound" not in text


def test_numeric_zero_countdown_is_not_clamped_like_due(http):
    payload = {
        "bustime-response": {
            "prd": [
                {
                    "tmstmp": "20261130 08:01:00",
                    "typ": "A",
                    "stpnm": "Clark & Division",
                    "stpid": "1850",
                    "vid": "4001",
                    "rt": "22",
                    "rtdir": "Southbound",
                    "des": "Harrison",
                    "prdtm": "20261130 08:01:40",
                    "dly": False,
                    "dyn": 0,
                    "prdctdn": "0",
                }
            ]
        }
    }
    http.add("/getpredictions", payload)
    now_dt = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timeutil.CHICAGO)
    res = leave.when_to_leave(bus_stop="1850", walk_minutes=1, buffer_minutes=0, include_alerts=False, now=now_dt)
    dep = res["recommendations"][0]["departures"][0]
    assert dep["status"] != "missed"
    assert dep["arrival"].startswith("2026-11-30T08:01:40")
