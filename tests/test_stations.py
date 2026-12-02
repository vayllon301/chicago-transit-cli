import pytest

from chicago_transit import lines, stations
from chicago_transit.errors import Ambiguous, NotFound


@pytest.mark.parametrize(
    "query,line,expected",
    [
        ("Clark/Lake", None, "40380"),
        ("clark and lake", None, "40380"),
        ("clrak/lake", None, "40380"),
        ("Lake", None, "41660"),
        ("State St & Lake St", None, "40260"),
        ("adams wabash", None, "40680"),
        ("library", None, "40850"),
        ("harold washington", None, "40850"),
        ("O'Hare", None, "40890"),
        ("ohare airport", None, "40890"),
        ("merch mart", None, "40460"),
        ("wrigley field", None, "41420"),
        ("western", "brown", "41480"),
        ("western brown", None, "41480"),
        ("western forest park", None, "40220"),
        ("95th", None, "40450"),
        ("40380", None, "40380"),
    ],
)
def test_resolve(query, line, expected):
    station, _ = stations.index().resolve(query, line=line)
    assert station.map_id == expected


def test_resolve_platform_id_returns_stop():
    station, stop = stations.index().resolve("30075")
    assert station.map_id == "40380"
    assert stop is not None and stop.loop_track == "Outer Loop"


@pytest.mark.parametrize("query,count", [("western", 5), ("chicago", 3), ("halsted", 2), ("35th", 2)])
def test_ambiguous_names_list_candidates(query, count):
    with pytest.raises(Ambiguous) as info:
        stations.index().resolve(query)
    assert len(info.value.candidates) == count
    assert "map_id" in info.value.candidates[0]


def test_unknown_station():
    with pytest.raises(NotFound):
        stations.index().resolve("Hogwarts")
    with pytest.raises(NotFound):
        stations.index().resolve("49999")


def test_aliases_point_at_real_stations():
    names = {s.name for s in stations.index().stations}
    for name, code in stations.ALIASES.values():
        assert name in names
        if code:
            lines.get(code)


def test_loop_geography():
    idx = stations.index()
    loop = {s.name for s in idx.loop_elevated()}
    assert loop == {
        "Adams/Wabash", "Clark/Lake", "Harold Washington Library-State/Van Buren", "LaSalle/Van Buren",
        "Quincy/Wells", "State/Lake", "Washington/Wabash", "Washington/Wells",
    }
    subway = {(s.name, s.lines) for s in idx.downtown_subway() if set(s.lines) & lines.SUBWAY_LINES}
    assert ("Lake", ("Red",)) in subway and ("Washington", ("Blue",)) in subway
    assert ("Harrison", ("Red",)) not in subway


def test_inner_loop_is_clockwise_in_the_data():
    # Clockwise: north on Wells, east on Lake, south on Wabash, west on Van Buren.
    expected = {"Quincy/Wells": "N", "State/Lake": "E", "Adams/Wabash": "S", "LaSalle/Van Buren": "W"}
    idx = stations.index()
    for station in idx.loop_elevated():
        if station.name in expected:
            inner = [s for s in station.stops if s.loop_track == "Inner Loop"]
            assert inner and inner[0].direction == expected[station.name]


def test_nearest():
    nearest = stations.index().nearest(41.8857, -87.6309, limit=1)
    assert nearest[0][0].map_id == "40380"
    assert nearest[0][1] < 100


def test_rows_from_portal_reads_portal_shape():
    raw = [{
        "stop_id": "30075", "direction_id": "W", "stop_name": "Clark/Lake (Outer Loop)", "station_name": "Clark/Lake",
        "station_descriptive_name": "Clark/Lake (...)", "map_id": "40380", "ada": True, "red": False, "blue": False,
        "g": True, "brn": True, "p": False, "pexp": True, "y": False, "pnk": False, "o": False,
        "location": {"latitude": "41.885737", "longitude": "-87.630886"},
    }, {"stop_id": "", "map_id": "1"}]
    rows = stations.rows_from_portal(raw)
    assert len(rows) == 1
    assert rows[0]["lines"] == ["Brn", "G", "P"]
