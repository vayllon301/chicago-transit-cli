from chitransit import alerts, loop

from .conftest import load


def test_default_alerts_skip_bus_only(http):
    http.add("/alerts.aspx", load("alerts.json"))
    result = alerts.alerts()
    ids = {a["id"] for a in result["alerts"]}
    assert "93306" not in ids  # bus stop change
    assert {"112148", "118678", "118774"} <= ids
    assert result["alerts"][0]["severity"] >= result["alerts"][-1]["severity"]


def test_alert_filters(http):
    http.add("/alerts.aspx", load("alerts.json"))
    brown = alerts.alerts(line="brown")
    assert {a["id"] for a in brown["alerts"]} >= {"112148", "118678"}
    assert all("Brown" in a["lines"] for a in brown["alerts"])
    wabash = alerts.alerts(station="Washington/Wabash")
    assert [a["id"] for a in wabash["alerts"]] == ["118678"]
    elevators = alerts.alerts(accessibility=True)
    assert elevators["alerts"] and all("Elevator" in a["headline"] for a in elevators["alerts"])
    bus22 = alerts.alerts(bus_route="22")
    assert [a["id"] for a in bus22["alerts"]] == ["93306"]


def test_alert_normalization(http):
    http.add("/alerts.aspx", load("alerts.json"))
    closure = next(a for a in alerts.alerts(detail=True)["alerts"] if a["id"] == "112148")
    assert closure["start"] == "2026-01-05T00:00:00-06:00" and closure["end"] is None and closure["open_ended"]
    assert closure["train_tracker_affected"]
    assert set(closure["lines"]) == {"Purple", "Pink", "Green", "Brown", "Orange"}
    assert "<" not in closure["details"]


def test_route_status(http):
    http.add("/routes.aspx", load("routes.json"))
    result = alerts.route_status()
    assert [r["route"] for r in result["routes"]] == ["Red", "Blue", "Brown", "Green", "Orange", "Pink", "Purple", "Yellow"]
    with_bus = alerts.route_status(rail_only=False)
    assert any(r["type"] == "bus" for r in with_bus["routes"])


def test_loop_status(http):
    http.add("/ttpositions.aspx", load("tt_positions.json"))
    http.add("/alerts.aspx", load("alerts.json"))
    http.add("/routes.aspx", load("routes.json"))
    result = loop.status()
    el = result["elevated_loop"]
    assert el["trains"] == 2  # Brown 412 to Washington/Wells, Orange 707 to Quincy/Wells
    assert el["by_line"]["Brown"]["outer_loop"] == 1 and el["by_line"]["Orange"]["inner_loop"] == 1
    assert result["downtown_subway"]["by_line"]["Red"]["trains"] == 1
    flagged = {s["name"]: s.get("alerts") for s in result["stations"]}
    assert flagged["State/Lake"]  # named in a headline that lists only lines
    assert flagged["Washington/Wabash"]
    assert not flagged["Lake"]  # "State/Lake" must not flag the Red Line's Lake station
    assert "Red" in result["line_status"] and "Yellow" not in result["line_status"]
    alert_ids = {a["id"] for a in result["alerts"]}
    assert "118796" not in alert_ids  # elevator at Berwyn is not downtown
    assert "93306" not in alert_ids


def test_loop_status_without_key(http, no_keys):
    http.add("/alerts.aspx", load("alerts.json"))
    http.add("/routes.aspx", load("routes.json"))
    result = loop.status()
    assert "elevated_loop" not in result
    assert any("CTA_TRAIN_API_KEY" in n for n in result["notes"])
    assert result["alerts"]
