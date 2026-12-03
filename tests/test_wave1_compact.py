from __future__ import annotations

import asyncio
import json

from mcp import Client

from chicago_transit import cli
from chicago_transit.mcp_server import server

from .conftest import load


def _call(name: str, args: dict):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def test_mcp_train_arrivals_compact_vs_verbose(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))

    compact_res = _call("train_arrivals", {"station": "Clark/Lake"})
    assert not compact_res.is_error
    c = compact_res.structured_content
    assert set(c["station"].keys()) == {"map_id", "name", "lines"}
    assert len(c["arrivals"]) == 4

    # Compact arrival keys preserve live-vs-scheduled contract and schedule_fault when true
    live_train = next(a for a in c["arrivals"] if a["live"] is True and not a["delayed"])
    assert set(live_train.keys()) == {"line", "dest", "min", "live", "delayed"}
    assert "schedule_fault" not in live_train

    sched_train = next(a for a in c["arrivals"] if a["live"] is False)
    assert sched_train["live"] is False
    assert sched_train["schedule_fault"] is True

    verbose_res = _call("train_arrivals", {"station": "Clark/Lake", "verbose": True})
    assert not verbose_res.is_error
    v = verbose_res.structured_content
    assert "descriptive_name" in v["station"]
    assert "platform" in v["arrivals"][0]
    assert "stop_id" in v["arrivals"][0]
    assert "arrival" in v["arrivals"][0]
    assert len(json.dumps(c)) < len(json.dumps(v))


def test_mcp_divvy_compact_vs_verbose(http):
    http.add("/station_information.json", load("divvy_station_information.json"))
    http.add("/station_status.json", load("divvy_station_status.json"))

    c = _call("divvy_near", {"location": "Clark/Lake"}).structured_content
    v = _call("divvy_near", {"location": "Clark/Lake", "verbose": True}).structured_content

    assert c["near"] == "Clark/Lake"
    first = c["stations"][0]
    assert {"name", "dist_m", "bikes", "ebikes", "docks"} <= set(first.keys())
    assert "capacity" not in first and "renting" not in first and "last_reported" not in first

    v_first = v["stations"][0]
    assert "classic_bikes" in v_first and "distance_m" in v_first and "capacity" in v_first
    assert first["bikes"] == v_first["classic_bikes"]
    assert first["dist_m"] == v_first["distance_m"]
    assert len(json.dumps(c)) < len(json.dumps(v))


def test_mcp_alerts_compact_vs_verbose(http):
    http.add("/alerts.aspx", load("alerts.json"))

    c = _call("service_alerts", {"line": "brown"}).structured_content
    v = _call("service_alerts", {"line": "brown", "verbose": True}).structured_content

    first = c["alerts"][0]
    assert {"id", "category", "impact", "severity", "headline", "lines"} <= set(first.keys())
    assert "summary" not in first and "url" not in first and "details" not in first
    assert "summary" in v["alerts"][0] and "url" in v["alerts"][0]
    assert len(json.dumps(c)) < len(json.dumps(v))


def test_mcp_other_tools_compact_vs_verbose(http):
    http.add("/ttpositions.aspx", load("tt_positions.json"))
    http.add("/ttfollow.aspx", load("tt_follow.json"))
    http.add("/alerts.aspx", load("alerts.json"))
    http.add("/routes.aspx", load("routes.json"))
    http.add("/getpredictions", load("bus_predictions.json"))
    http.add("/getvehicles", load("bus_vehicles.json"))
    http.add("/station_information.json", load("divvy_station_information.json"))
    http.add("/station_status.json", load("divvy_station_status.json"))

    ls_c = _call("line_status", {}).structured_content
    ls_v = _call("line_status", {"verbose": True}).structured_content
    assert "status" in ls_c and "Red" in ls_c["status"]
    assert "routes" in ls_v

    loop_c = _call("loop_status", {}).structured_content
    loop_v = _call("loop_status", {"verbose": True}).structured_content
    assert "train_list" not in loop_c["elevated_loop"]
    assert "train_list" in loop_v["elevated_loop"]
    assert "station_alerts" in loop_c and "stations" not in loop_c

    st_c = _call("find_station", {"query": "Clark/Lake"}).structured_content
    st_v = _call("find_station", {"query": "Clark/Lake", "verbose": True}).structured_content
    assert "platforms" not in st_c["stations"][0]
    assert "platforms" in st_v["stations"][0]

    pos_c = _call("train_positions", {}).structured_content
    assert {"line", "run", "dest", "next", "delayed"} <= set(pos_c["trains"][0].keys())

    fol_c = _call("follow_train", {"run": "412"}).structured_content
    assert {"station", "min", "live", "delayed"} == set(fol_c["upcoming"][0].keys())

    bus_c = _call("bus_arrivals", {"stop_ids": ["1850"]}).structured_content
    assert {"route", "dir", "dest", "stop", "min", "delayed"} <= set(bus_c["predictions"][0].keys())

    bv_c = _call("bus_vehicles", {"routes": ["22"]}).structured_content
    assert {"route", "bus", "dest", "lat", "lon", "delayed"} == set(bv_c["vehicles"][0].keys())

    near_c = _call("nearby", {"location": "Clark/Lake"}).structured_content
    assert "dist_m" in near_c["l_stations"][0]
    assert "bikes" in near_c["divvy"][0]


def test_cli_json_stays_full_while_compact_shrinks(http, capsys):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))

    assert cli.main(["arrivals", "Clark/Lake", "--json"]) == 0
    full_text = capsys.readouterr().out
    full = json.loads(full_text)
    assert "destination" in full["arrivals"][0] and "platform" in full["arrivals"][0]

    assert cli.main(["arrivals", "Clark/Lake", "--compact"]) == 0
    compact_text = capsys.readouterr().out.strip()
    assert "\n" not in compact_text
    comp = json.loads(compact_text)
    assert "dest" in comp["arrivals"][0] and "platform" not in comp["arrivals"][0]
    assert len(compact_text) < len(full_text)
