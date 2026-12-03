from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from mcp import Client

from chicago_transit import cli, snapshot
from chicago_transit.errors import NotFound
from chicago_transit.mcp_server import server

from .conftest import load


def _alerts_mixed():
    payload = load("alerts.json")
    payload["CTAAlerts"]["Alert"].append(
        {
            "AlertId": "300001",
            "Headline": "Significant Delays on Brown Line",
            "ShortDescription": "Signal problem causing delays.",
            "FullDescription": {"#cdata-section": "<p>Signal issue.</p>"},
            "SeverityScore": "75",
            "SeverityCSS": "major",
            "Impact": "Significant Delays",
            "EventStart": "2026-12-01T08:00:00",
            "EventEnd": None,
            "TBD": "1",
            "MajorAlert": "1",
            "ImpactedService": {
                "Service": {"ServiceType": "R", "ServiceName": "Brown Line", "ServiceId": "Brn"}
            },
            "ttim": "1",
        }
    )
    return payload


def _wire_all_feeds(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))
    http.add("/routes.aspx", load("routes.json"))
    http.add("/alerts.aspx", _alerts_mixed())
    http.add("/station_information.json", load("divvy_station_information.json"))
    http.add("/station_status.json", load("divvy_station_status.json"))
    http.add("/getpredictions", load("bus_predictions.json"))
    http.add("/search", load("nominatim_wacker.json"))


def _call(name: str, args: dict):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def test_commute_snapshot_defaults_to_home_favorite(http, monkeypatch: pytest.MonkeyPatch):
    _wire_all_feeds(http)
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps(
            {
                "home": {
                    "address": "233 S Wacker Dr, Chicago, IL",
                    "lat": 41.8857,
                    "lon": -87.6309,
                    "station": "40380",
                    "lines": ["Brown", "Orange"],
                    "bus_stops": ["1850"],
                    "bus_routes": ["22"],
                }
            }
        ),
    )

    result = snapshot.commute_snapshot(include_bus=True)
    assert result["place"]["alias"] == "home"
    assert result["station"]["map_id"] == "40380"
    assert result["station"]["pinned"] is True
    assert set(result["line_status"]) == {"Brown", "Orange"}
    assert all(a["line"] in {"Brown", "Orange"} for a in result["arrivals"])
    # Disruption 300001 shown; non-disruptions (State/Lake info, Clark/Lake info, Washington/Wabash elevator) hidden
    assert [a["id"] for a in result["alerts"]] == ["300001"]
    assert result["notices_hidden"] >= 2
    assert result["divvy"]
    assert result["bus_arrivals"]
    assert result["warnings"] == []

    # With disruptions_only=False, all notices are shown and notices_hidden == 0
    all_alerts = snapshot.commute_snapshot(disruptions_only=False)
    assert all_alerts["notices_hidden"] == 0
    assert len(all_alerts["alerts"]) > len(result["alerts"])


def test_commute_snapshot_with_street_address(http):
    _wire_all_feeds(http)
    result = snapshot.commute_snapshot("233 S Wacker Dr, Chicago, IL")
    assert result["place"]["source"] == "geocode"
    assert result["place"]["label"] == "233 South Wacker Drive, Chicago, IL"
    assert result["station"]["map_id"] == "40040"  # Quincy/Wells is right next to Willis Tower
    assert result["station"]["distance_m"] < 250
    assert "bus_arrivals" not in result
    assert result["warnings"] == []


def test_commute_snapshot_requires_place_or_home():
    with pytest.raises(NotFound, match="home"):
        snapshot.commute_snapshot()


def test_commute_snapshot_degraded_without_keys(http, no_keys):
    _wire_all_feeds(http)
    result = snapshot.commute_snapshot("Clark/Lake", include_bus=True)
    assert "arrivals" not in result
    assert result["line_status"]
    assert result["divvy"]
    assert any("CTA_TRAIN_API_KEY" in w for w in result["warnings"])
    assert any("Bus arrivals unavailable" in w for w in result["warnings"])


def test_commute_snapshot_degraded_when_divvy_and_alerts_fail(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))
    http.add("/routes.aspx", load("routes.json"))
    http.add("/alerts.aspx", httpx.Response(503))
    http.add("/station_information.json", httpx.Response(500))
    http.add("/station_status.json", httpx.Response(500))

    result = snapshot.commute_snapshot("Clark/Lake")
    assert result["arrivals"]
    assert result["line_status"]
    assert "alerts" not in result
    assert "divvy" not in result
    assert any("Alerts unavailable" in w for w in result["warnings"])
    assert any("Divvy unavailable" in w for w in result["warnings"])


def test_commute_snapshot_favorite_falls_back_to_station_if_geocode_fails(http, monkeypatch: pytest.MonkeyPatch):
    _wire_all_feeds(http)
    http.add("/search", httpx.Response(503))
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps({"home": {"address": "233 S Wacker Dr, Chicago, IL", "station": "40380"}}),
    )
    result = snapshot.commute_snapshot("home")
    assert result["station"]["map_id"] == "40380"
    assert result["arrivals"]
    assert any("pinned station" in w for w in result["warnings"])


def test_commute_snapshot_bus_uses_gtfs_when_no_saved_stops(http, tmp_path):
    _wire_all_feeds(http)
    gtfs_dir = tmp_path / "home" / "gtfs"
    gtfs_dir.mkdir(parents=True)
    (gtfs_dir / "stops.txt").write_text(
        "stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon,location_type,parent_station,wheelchair_boarding\n"
        '1850,1850,"Clark & Lake","Clark & Lake, Northbound",41.8857,-87.6309,0,,1\n',
        encoding="utf-8",
    )
    result = snapshot.commute_snapshot("Clark/Lake", include_divvy=False, include_bus=True)
    assert "divvy" not in result
    assert result["bus_arrivals"]
    assert http.params("/getpredictions")[0]["stpid"] == "1850"
    assert result["warnings"] == []


def test_mcp_and_cli_commute_snapshot(http, monkeypatch: pytest.MonkeyPatch, capsys):
    _wire_all_feeds(http)
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps({"home": {"lat": 41.8857, "lon": -87.6309, "station": "40380", "lines": ["Brown"]}}),
    )

    c = _call("commute_snapshot", {}).structured_content
    v = _call("commute_snapshot", {"verbose": True}).structured_content
    assert c["station"]["map_id"] == "40380"
    assert {"line", "dest", "min", "live", "delayed"} <= set(c["arrivals"][0].keys())
    assert c["notices_hidden"] >= 1
    assert {"name", "dist_m", "bikes", "ebikes", "docks"} <= set(c["divvy"][0].keys())
    assert "warnings" not in c  # omitted when empty in compact output
    assert isinstance(v["place"], dict) and len(json.dumps(c)) < len(json.dumps(v))

    # CLI table, --json, --compact, and `commute` alias
    assert cli.main(["snapshot"]) == 0
    table_out = capsys.readouterr().out
    assert "Clark/Lake" in table_out and "notices" in table_out.lower() or "notice(s) hidden" in table_out

    assert cli.main(["commute", "--compact"]) == 0
    raw = capsys.readouterr().out.strip()
    assert "\n" not in raw
    assert json.loads(raw)["station"]["map_id"] == "40380"
