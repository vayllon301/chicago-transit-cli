from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from mcp import Client

from chicago_transit import alerts, cli, config, geocode, places, train
from chicago_transit.errors import Ambiguous, ConfigError, NotFound
from chicago_transit.mcp_server import server

from .conftest import load


def _call(name: str, args: dict):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


# -- config & favorites -----------------------------------------------------------------------


def test_config_toml_and_env_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[places.home]
address = "233 S Wacker Dr, Chicago, IL"
lat = 41.8789
lon = -87.6359
station = 40380
lines = ["Brown", "Orange"]
bus_stops = [1850, "1851"]
bus_routes = ["22"]

[places.gym]
station = "Belmont"
lines = ["Red"]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CHICAGO_TRANSIT_CONFIG", str(cfg))

    loaded = config.saved_places()
    assert set(loaded) == {"home", "gym"}
    assert loaded["home"].station == "40380"
    assert loaded["home"].bus_stops == ("1850", "1851")
    assert config.get_place("HOME") == loaded["home"]

    # CHICAGO_TRANSIT_PLACES overrides matching aliases and adds new ones without dropping others
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps(
            {
                "home": {"station": "41700", "lines": ["Green", "Brown"]},
                "theater": {"address": "102 N Chicago St, Joliet, IL"},
            }
        ),
    )
    merged = config.saved_places()
    assert set(merged) == {"home", "gym", "theater"}
    assert merged["home"].station == "41700"
    assert merged["home"].lines == ("Green", "Brown")
    assert merged["gym"].station == "Belmont"
    assert merged["theater"].address == "102 N Chicago St, Joliet, IL"


def test_config_validation_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text("[places.home\nbroken", encoding="utf-8")
    monkeypatch.setenv("CHICAGO_TRANSIT_CONFIG", str(bad_toml))
    with pytest.raises(ConfigError):
        config.saved_places()

    monkeypatch.setenv("CHICAGO_TRANSIT_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("CHICAGO_TRANSIT_PLACES", "{not json")
    with pytest.raises(ConfigError):
        config.saved_places()

    monkeypatch.setenv("CHICAGO_TRANSIT_PLACES", json.dumps({"home": {"lat": 41.88}}))
    with pytest.raises(ConfigError, match="lat and lon"):
        config.saved_places()


def test_favorite_aliases_accepted_everywhere(http, monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv(
        "CHICAGO_TRANSIT_PLACES",
        json.dumps(
            {
                "home": {
                    "address": "233 S Wacker Dr, Chicago, IL",
                    "lat": 41.8789,
                    "lon": -87.6359,
                    "station": "40380",
                    "lines": ["Brown"],
                },
                "north": {
                    "station": "Belmont",
                    "lines": ["Red", "Brown"],
                },
            }
        ),
    )
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))
    http.add("/alerts.aspx", load("alerts.json"))
    http.add("/station_information.json", load("divvy_station_information.json"))
    http.add("/station_status.json", load("divvy_station_status.json"))

    # locate()
    lat, lon, label = places.locate("home")
    assert (lat, lon) == (41.8789, -87.6359)
    assert "home" in label and "233 S Wacker Dr" in label

    # Ambiguous station name in favorite disambiguated by saved.lines
    st, _ = places.resolve_station("north")
    assert st.map_id == "41320"

    # train.arrivals() & alerts.alerts() accept aliases
    arr = train.arrivals("home")
    assert arr["station"]["map_id"] == "40380"
    al = alerts.alerts(station="home")
    assert al["filters"]["station"] == "Clark/Lake"

    # MCP saved_places, train_arrivals, nearby, divvy_near
    sp = _call("saved_places", {}).structured_content
    assert sp["count"] == 2 and "home" in sp["aliases"]
    assert _call("train_arrivals", {"station": "home"}).structured_content["station"]["map_id"] == "40380"
    assert "home" in _call("divvy_near", {"location": "home"}).structured_content["near"]
    assert "home" in _call("nearby", {"location": "home"}).structured_content["near"]

    # CLI places & station commands
    assert cli.main(["places"]) == 0
    assert "home" in capsys.readouterr().out
    assert cli.main(["station", "north", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["map_id"] == "41320"


# -- street-vs-station disambiguation & Nominatim geocoder ------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("233 S Wacker Dr", True),
        ("100 Lake St", True),
        ("1060 W Addison St", True),
        ("102 N Chicago St, Joliet, IL", True),
        ("Rialto Square Theatre, Joliet, IL", True),
        ("Lake Shore Dr", True),
        ("Michigan Ave", True),
        ("60606", True),
        ("Clark/Lake", False),
        ("State St & Lake St", False),
        ("McCormick Place", False),
        ("95th", False),
        ("95th/Dan Ryan", False),
        ("35th-Bronzeville-IIT", False),
        ("Wrigley Field", False),
        ("library", False),
    ],
)
def test_looks_like_address(text, expected):
    assert geocode.looks_like_address(text) is expected


def test_locate_cascade_prevents_false_fuzzy_station_match(http):
    http.add("/search", load("nominatim_wacker.json"))

    # "100 Lake St" would score 0.575 against Lake (41660) if station fuzzy ran first; must geocode instead!
    loc = places.resolve_location("100 Lake St")
    assert loc.source == "geocode"
    assert "233 South Wacker Drive, Chicago, IL" == loc.label
    assert len(http.requests) == 1

    # Verify compliant User-Agent and Chicagoland + Will County viewbox params
    req = http.requests[0]
    assert "chicago-transit-cli/" in req.headers["user-agent"]
    assert "github.com/vayllon301/chicago-transit-cli" in req.headers["user-agent"]
    params = dict(req.url.params)
    assert params["viewbox"] == geocode.VIEWBOX
    assert params["bounded"] == "1"
    assert params["countrycodes"] == "us"


def test_locate_suburban_venue_will_county(http):
    http.add("/search", load("nominatim_joliet.json"))
    loc = places.resolve_location("Rialto Square Theatre, Joliet, IL")
    assert loc.source == "geocode"
    assert loc.label == "Rialto Square Theatre, Joliet, IL"
    assert 41.52 < loc.lat < 41.53 and -88.09 < loc.lon < -88.08


def test_locate_exact_stations_skip_geocoder_and_ambiguous_raises(http):
    # Station ID and unambiguous names never hit Nominatim
    assert places.resolve_location("41320").source == "station"
    assert places.resolve_location("Clark/Lake").source == "station"
    assert places.resolve_location("State St & Lake St").source == "station"
    assert places.resolve_location("library").source == "station"
    assert places.resolve_location("95th").source == "station"
    assert http.requests == []

    # Ambiguous exact station name raises Ambiguous instead of geocoding randomly
    with pytest.raises(Ambiguous):
        places.resolve_location("Belmont")
    with pytest.raises(Ambiguous):
        places.resolve_location("Western")
    assert http.requests == []


def test_geocoder_persistent_cache_ttl_and_corruption(http, tmp_path: Path):
    http.add("/search", load("nominatim_wacker.json"))

    r1 = geocode.geocode("233 S Wacker Dr, Chicago, IL")
    assert not r1.cached
    assert len(http.requests) == 1
    assert geocode.cache_path().exists()

    # Second call (different casing/spacing) hits disk cache -> zero HTTP calls
    r2 = geocode.geocode("  233 s  wacker dr, chicago, il ")
    assert r2.cached
    assert (r2.lat, r2.lon, r2.label) == (r1.lat, r1.lon, r1.label)
    assert len(http.requests) == 1

    # Expired entry (> 30 days) refetches from Nominatim
    cache = json.loads(geocode.cache_path().read_text(encoding="utf-8"))
    for entry in cache.values():
        entry["cached_at"] = time.time() - (geocode.CACHE_TTL + 60)
    geocode.cache_path().write_text(json.dumps(cache), encoding="utf-8")

    r3 = geocode.geocode("233 S Wacker Dr, Chicago, IL")
    assert not r3.cached
    assert len(http.requests) == 2

    # Corrupt cache file is ignored gracefully
    geocode.cache_path().write_text("not valid json {{{", encoding="utf-8")
    r4 = geocode.geocode("233 S Wacker Dr, Chicago, IL")
    assert not r4.cached
    assert len(http.requests) == 3


def test_geocoder_rate_limit_applies_only_to_live_requests(http, monkeypatch: pytest.MonkeyPatch):
    http.add("/search", load("nominatim_wacker.json"))
    sleeps: list[float] = []
    monkeypatch.setattr(geocode, "MIN_INTERVAL", 1.0)
    monkeypatch.setattr(geocode.time, "sleep", lambda s: sleeps.append(s))
    geocode.reset_rate_limit()

    geocode.geocode("233 S Wacker Dr")
    assert sleeps == []  # first request does not sleep

    geocode.geocode("233 S Wacker Dr")
    assert sleeps == []  # cache hit does not sleep

    geocode.geocode("234 S Wacker Dr")
    assert len(sleeps) == 1 and sleeps[0] > 0  # second live request enforces interval


def test_geocoder_empty_response_raises_not_found(http):
    http.add("/search", [])
    with pytest.raises(NotFound, match="Could not find"):
        geocode.geocode("99999 Nonexistent Way, Chicago, IL")
