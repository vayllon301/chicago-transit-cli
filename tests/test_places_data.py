import json

from chicago_transit import divvy, gtfs, places, ridership

from .conftest import load


def _divvy(http):
    http.add("/station_information.json", load("divvy_station_information.json"))
    http.add("/station_status.json", load("divvy_station_status.json"))


def test_divvy_near(http):
    _divvy(http)
    result = divvy.stations_near(41.8857, -87.6309, radius_m=500)
    assert 1 <= result["count"] <= 4
    dists = [s["distance_m"] for s in result["stations"]]
    assert dists == sorted(dists) and dists[-1] <= 500
    status = {s["station_id"]: s for s in load("divvy_station_status.json")["data"]["stations"]}
    info = {s["name"]: s for s in load("divvy_station_information.json")["data"]["stations"]}
    for row in result["stations"]:
        live = status[info[row["name"]]["station_id"]]
        assert row["classic_bikes"] == live["num_bikes_available"] - live["num_ebikes_available"]


def test_locate():
    assert places.locate("41.8857, -87.6309")[:2] == (41.8857, -87.6309)
    lat, lon, label = places.locate("Clark/Lake")
    assert label == "Clark/Lake" and 41.88 < lat < 41.89


def test_nearby_without_gtfs(http):
    _divvy(http)
    result = places.nearby(41.8857, -87.6309, radius_m=300)
    assert result["l_stations"][0]["name"] == "Clark/Lake"
    assert "divvy" in result and "bus_stops" not in result
    assert any("sync --gtfs" in n for n in result["notes"])


def test_bus_stop_search(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "gtfs").mkdir(parents=True)
    (home / "gtfs" / "stops.txt").write_text(
        "stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon,location_type,parent_station,wheelchair_boarding\n"
        '1106,1106,"Michigan & Washington","Michigan & Washington, Southbound, Westside",41.8834,-87.6246,0,,1\n'
        '1107,1107,"Michigan & Washington","Michigan & Washington, Northbound, Eastside",41.8832,-87.6243,0,,1\n'
        '2909,2909,"111th Street & Michigan","111th Street & Michigan, Eastbound",41.6925,-87.6216,0,,1\n'
        '30074,30074,"Clark/Lake (Inner Loop)","",41.8857,-87.6309,0,40380,1\n',
        encoding="utf-8",
    )
    result = gtfs.find_bus_stops(query="michigan & washington")
    assert [s["stop_id"] for s in result["stops"]] == ["1106", "1107"]
    near = gtfs.find_bus_stops(lat=41.8857, lon=-87.6309, radius_m=1000)
    assert {s["stop_id"] for s in near["stops"]} == {"1106", "1107"}  # rail stop 30074 excluded


def test_station_ridership_default_window(http):
    def respond(request):
        params = dict(request.url.params)
        return load("soda_latest.json") if "$select" in params else load("soda_daily.json")

    http.add("/5neh-572f.json", respond)
    result = ridership.station("clark/lake", include_rows=True)
    assert result["to"] == "2026-09-30" and result["from"] == "2026-09-01"
    assert result["total_rides"] == 44000 and result["avg_weekday"] == 14500
    assert result["avg_saturday"] == 8000 and len(result["rows"]) == 4
    where = http.params("/5neh-572f.json")[-1]["$where"]
    assert "station_id = '40380'" in where and "2026-09-01T00:00:00" in where


def test_bus_ridership_validates_route(http):
    import pytest

    from chicago_transit.errors import NotFound

    with pytest.raises(NotFound):
        ridership.bus_route("22' OR '1'='1")
    assert http.requests == []


def test_monthly_ridership_defaults_to_twelve_months(http):
    def respond(request):
        params = dict(request.url.params)
        if "$select" in params:
            return [{"latest": "2026-09-01T00:00:00.000"}]
        return []

    http.add("/t2rn-p8d7.json", respond)
    result = ridership.station("clark/lake", monthly=True)
    assert result["from"] == "2025-10-01" and result["to"] == "2026-09-01"
    assert ridership._months_before(ridership.date(2026, 1, 15), 11) == ridership.date(2025, 2, 1)


def test_station_id_is_validated_before_soql(http, tmp_path):
    import pytest

    from chicago_transit import stations
    from chicago_transit.errors import NotFound

    rows, _ = stations.load_rows()
    for row in rows:
        if row["map_id"] == "40380":
            row["map_id"] = "40380' OR station_id != '"
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "l_stops.json").write_text(json.dumps(rows), encoding="utf-8")
    stations.reset_index()
    with pytest.raises(NotFound, match="not a CTA map id"):
        ridership.station("Clark/Lake")
    assert http.requests == []


def test_gtfs_sync_refuses_an_oversized_member(http, tmp_path, monkeypatch):
    import io
    import zipfile

    import httpx
    import pytest

    from chicago_transit.errors import UpstreamError

    def feed(stops: str) -> httpx.Response:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("stops.txt", stops)
        return httpx.Response(200, content=buf.getvalue())

    header = "stop_id,stop_name,stop_lat,stop_lon\n"
    http.add("/google_transit.zip", feed(header + "1106,Michigan & Washington,41.8834,-87.6246\n"))
    assert gtfs.sync()["bus_stops"] == 1
    monkeypatch.setattr(gtfs, "MAX_MEMBER_BYTES", 10_000)
    http.add("/google_transit.zip", feed(header + "0" * 1_000_000))
    with pytest.raises(UpstreamError, match="too large"):
        gtfs.sync()
    assert gtfs.find_bus_stops(query="michigan")["count"] == 1  # the previous feed is kept
    assert not (tmp_path / "home" / "google_transit.zip").exists()
