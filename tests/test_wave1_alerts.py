from __future__ import annotations

import asyncio
import json

import pytest
from mcp import Client

from chicago_transit import alerts, cli
from chicago_transit.mcp_server import server

from .conftest import load


def _alerts_with_disruptions():
    payload = load("alerts.json")
    payload["CTAAlerts"]["Alert"].extend(
        [
            {
                "AlertId": "200001",
                "Headline": "Significant Delays on Brown Line",
                "ShortDescription": "Brown Line trains are operating with significant delays due to signal problems.",
                "FullDescription": {"#cdata-section": "<p>Signal issue near Armitage causing 20 min delays.</p>"},
                "SeverityScore": "75",
                "SeverityCSS": "major",
                "Impact": "Significant Delays",
                "EventStart": "2026-12-01T08:00:00",
                "EventEnd": None,
                "TBD": "1",
                "MajorAlert": "1",
                "AlertURL": {"#cdata-section": "https://www.transitchicago.com/alerts/200001"},
                "ImpactedService": {
                    "Service": {"ServiceType": "R", "ServiceName": "Brown Line", "ServiceId": "Brn"}
                },
                "ttim": "1",
            },
            {
                "AlertId": "200002",
                "Headline": "Minor Delays on Red Line",
                "ShortDescription": "Red Line trains are operating with minor delays.",
                "FullDescription": {"#cdata-section": "<p>Minor delays near Belmont.</p>"},
                "SeverityScore": "45",
                "SeverityCSS": "minor",
                "Impact": "Minor Delays",
                "EventStart": "2026-12-01T08:10:00",
                "EventEnd": None,
                "TBD": "1",
                "MajorAlert": "0",
                "AlertURL": {"#cdata-section": "https://www.transitchicago.com/alerts/200002"},
                "ImpactedService": {
                    "Service": [
                        {"ServiceType": "R", "ServiceName": "Red Line", "ServiceId": "Red"},
                        {"ServiceType": "T", "ServiceName": "Belmont", "ServiceId": "41320"},
                    ]
                },
                "ttim": "0",
            },
            {
                "AlertId": "200003",
                "Headline": "Temporary Reroute on Green Line",
                "ShortDescription": "Green Line trains rerouted due to emergency response.",
                "FullDescription": {"#cdata-section": "<p>Emergency response.</p>"},
                "SeverityScore": "35",
                "SeverityCSS": "minor",
                "Impact": "Temporary Reroute",
                "EventStart": "2026-12-01T08:15:00",
                "EventEnd": None,
                "TBD": "1",
                "MajorAlert": "0",
                "ImpactedService": {
                    "Service": {"ServiceType": "R", "ServiceName": "Green Line", "ServiceId": "G"}
                },
                "ttim": "0",
            },
        ]
    )
    return payload


def _call(name: str, args: dict):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"MajorAlert": "1", "SeverityScore": "75", "Impact": "Significant Delays"}, "disruption"),
        ({"MajorAlert": "0", "SeverityScore": "45", "Impact": "Minor Delays"}, "disruption"),
        ({"MajorAlert": "0", "SeverityScore": "35", "Impact": "Temporary Reroute"}, "disruption"),
        ({"MajorAlert": "1", "SeverityScore": "30", "Impact": "Planned Work"}, "disruption"),
        ({"MajorAlert": "0", "SeverityScore": "25", "Impact": "Planned Work", "Headline": "Delays overnight"}, "planned"),
        ({"MajorAlert": "0", "SeverityScore": "20", "Impact": "Planned Reroute"}, "planned"),
        ({"MajorAlert": "0", "SeverityScore": "9", "Impact": "Bus Stop Relocation", "SeverityCSS": "planned"}, "planned"),
        ({"MajorAlert": "0", "SeverityScore": "5", "Impact": "Elevator Status"}, "accessibility"),
        ({"MajorAlert": "0", "SeverityScore": "5", "Impact": "Escalator Status"}, "accessibility"),
        ({"MajorAlert": "0", "SeverityScore": "12", "Impact": "Special Note", "SeverityCSS": "special-note"}, "info"),
    ],
)
def test_classify_alert_categories(raw, expected):
    assert alerts.classify(raw) == expected


def test_alerts_severity_and_category_filters(http):
    http.add("/alerts.aspx", _alerts_with_disruptions())

    all_rail = alerts.alerts()
    by_id = {a["id"]: a for a in all_rail["alerts"]}
    assert by_id["200001"]["category"] == "disruption"
    assert by_id["200002"]["category"] == "disruption"
    assert by_id["200003"]["category"] == "disruption"
    assert by_id["118774"]["category"] == "planned"
    assert by_id["118678"]["category"] == "accessibility"
    assert by_id["112148"]["category"] == "info"

    disruptions = alerts.alerts(disruptions_only=True)
    assert {a["id"] for a in disruptions["alerts"]} == {"200001", "200002", "200003"}
    assert disruptions["filters"]["disruptions_only"] is True

    severe = alerts.alerts(min_severity=40)
    assert {a["id"] for a in severe["alerts"]} == {"200001", "200002"}
    assert severe["filters"]["min_severity"] == 40

    planned = alerts.alerts(category="planned")
    assert [a["id"] for a in planned["alerts"]] == ["118774"]

    with pytest.raises(ValueError, match="Unknown alert category"):
        alerts.alerts(category="bogus")


def test_mcp_service_alerts_filters_and_compact(http):
    http.add("/alerts.aspx", _alerts_with_disruptions())

    res = _call("service_alerts", {"disruptions_only": True})
    assert not res.is_error
    payload = res.structured_content
    assert {a["id"] for a in payload["alerts"]} == {"200001", "200002", "200003"}
    first = payload["alerts"][0]
    assert set(first.keys()) == {"id", "category", "impact", "severity", "headline", "lines"}
    assert "details" not in first

    res_details = _call("service_alerts", {"min_severity": 70, "include_details": True})
    assert not res_details.is_error
    item = res_details.structured_content["alerts"][0]
    assert item["id"] == "200001"
    assert "Armitage" in item["details"]


def test_cli_alerts_disruptions_and_category(http, capsys):
    http.add("/alerts.aspx", _alerts_with_disruptions())

    assert cli.main(["alerts", "--disruptions", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {a["id"] for a in out["alerts"]} == {"200001", "200002", "200003"}

    assert cli.main(["alerts", "--min-severity", "45", "--compact"]) == 0
    raw = capsys.readouterr().out.strip()
    assert "\n" not in raw
    comp = json.loads(raw)
    assert {a["id"] for a in comp["alerts"]} == {"200001", "200002"}
    assert "summary" not in comp["alerts"][0]

    assert cli.main(["alerts", "--category", "accessibility"]) == 0
    table_out = capsys.readouterr().out
    assert "accessibility" in table_out
    assert "Elevator" in table_out
