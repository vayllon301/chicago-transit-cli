from __future__ import annotations

import asyncio
import json
from datetime import datetime

import httpx
import pytest
from mcp import Client

from chicago_transit import cli, config, snapshot, timeutil
from chicago_transit.errors import ConfigError
from chicago_transit.mcp_server import server

from .conftest import load
from .test_metra import METRA_KEY, at, feed, schedule_zip, trip_update


def _call(name: str, args: dict):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _wire_cta(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))
    http.add("/routes.aspx", load("routes.json"))
    http.add("/alerts.aspx", load("alerts.json"))
    http.add("/station_information.json", load("divvy_station_information.json"))
    http.add("/station_status.json", load("divvy_station_status.json"))


def test_saved_place_parses_metra_and_accessibility_fields(monkeypatch):
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps(
            {
                "home": {
                    "metra_station": "NAPERVILLE",
                    "metra_line": "BNSF",
                    "metra_to": "inbound",
                    "accessible": True,
                }
            }
        ),
    )
    place = config.get_place("home")
    assert place is not None
    assert place.metra_station == "NAPERVILLE"
    assert place.metra_line == "BNSF"
    assert place.metra_to == "inbound"
    assert place.accessible is True
    assert place.to_dict()["accessible"] is True

    monkeypatch.setenv("CHICAGO_TRANSIT_PLACES", json.dumps({"bad": {"accessible": "yes"}}))
    with pytest.raises(ConfigError, match="boolean"):
        config.saved_places()


def test_snapshot_auto_includes_metra_timetable_for_saved_place(http, monkeypatch):
    _wire_cta(http)
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    monkeypatch.setattr(timeutil, "now", lambda: at(6, 45))
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps(
            {
                "home": {
                    "lat": 41.8787,
                    "lon": -87.6403,
                    "station": "40380",
                    "lines": ["Brown"],
                    "metra_station": "CUS",
                    "metra_line": "BNSF",
                    "metra_to": "Aurora",
                }
            }
        ),
    )

    res = snapshot.commute_snapshot()
    assert "metra" in res
    assert res["metra"]["source"] == "timetable"
    assert res["metra"]["station"]["stop_id"] == "CUS"
    assert res["metra"]["station"]["pinned"] is True
    assert res["metra"]["departures"][0]["train"] == "1201"
    assert res["metra"]["departures"][0]["live"] is False

    # Can explicitly omit Metra with include_metra=False
    no_m = snapshot.commute_snapshot(include_metra=False)
    assert "metra" not in no_m


def test_snapshot_suburban_metra_only_place_skips_far_l_station(http, monkeypatch):
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    http.add("/station_information.json", load("divvy_station_information.json"))
    http.add("/station_status.json", load("divvy_station_status.json"))
    monkeypatch.setattr(timeutil, "now", lambda: at(6, 0))
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps(
            {
                "home": {
                    "metra_station": "NAPERVILLE",
                    "metra_line": "BNSF",
                    "metra_to": "inbound",
                }
            }
        ),
    )

    res = snapshot.commute_snapshot(include_divvy=False)
    assert "station" not in res  # Naperville is >35 km from nearest 'L' station
    assert "arrivals" not in res
    assert res["metra"]["station"]["stop_id"] == "NAPERVILLE"
    assert res["metra"]["departures"][0]["train"] == "1200"


def test_snapshot_metra_live_with_key_and_compact_mcp(http, monkeypatch, capsys):
    _wire_cta(http)
    monkeypatch.setenv("METRA_API_KEY", METRA_KEY)
    monkeypatch.setattr(timeutil, "now", lambda: at(6, 45))
    http.add("/gtfs/schedule.zip", httpx.Response(200, content=schedule_zip()))
    http.add("/tripupdates", feed(trip_update("BNSF_BN1201_V2_A", ("CUS", "delay", 5 * 60)), ts=at(6, 45)))
    http.add("/alerts", feed(ts=at(6, 45)))

    c = _call("commute_snapshot", {"place": "41.8787,-87.6403", "include_metra": True, "metra_line": "BNSF"}).structured_content
    assert c["metra"]["source"] == "live"
    assert c["metra"]["departures"][0]["live"] is True
    assert c["metra"]["departures"][0]["delay"] == 5

    assert cli.main(["snapshot", "41.8787,-87.6403", "--metra", "--metra-line", "BNSF"]) == 0
    out = capsys.readouterr().out
    assert "Metra:" in out and "[live]" in out and "1201" in out


def test_snapshot_accessibility_keeps_station_elevator_outages_visible(http, monkeypatch):
    _wire_cta(http)
    # alerts.json has an active elevator outage (118678) at Washington/Wabash (41700).
    default_res = snapshot.commute_snapshot("Washington/Wabash", include_divvy=False)
    assert "118678" not in {a["id"] for a in default_res["alerts"]}
    assert default_res["notices_hidden"] >= 1

    acc_res = snapshot.commute_snapshot("Washington/Wabash", include_divvy=False, include_accessibility=True)
    assert "118678" in {a["id"] for a in acc_res["alerts"]}
    assert acc_res["station"]["accessible"] is True

    # Also auto-enabled via saved place accessible=True
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps({"home": {"station": "41700", "accessible": True}}),
    )
    saved_res = snapshot.commute_snapshot(include_divvy=False)
    assert "118678" in {a["id"] for a in saved_res["alerts"]}
