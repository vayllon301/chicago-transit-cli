import pytest

from chitransit import bus
from chitransit.errors import MissingAPIKey, NotFound, UpstreamError

from .conftest import BUS_KEY, load


def test_predictions(http):
    http.add("/getpredictions", load("bus_predictions.json"))
    result = bus.predictions(["1850"], routes="22", top=2)
    first, second = result["predictions"]
    assert first["minutes"] == 0 and first["countdown"] == "DUE" and not first["delayed"]
    assert first["arrival"] == "2026-11-30T08:01:05-06:00"
    assert "load" not in first
    assert second["minutes"] == 9 and second["delayed"] and second["load"] == "HALF_EMPTY"
    params = http.params("/getpredictions")[0]
    assert params == {"stpid": "1850", "rt": "22", "top": "2", "tmres": "s", "key": BUS_KEY, "format": "json"}


def test_no_arrivals_is_empty_not_error(http):
    http.add("/getpredictions", load("bus_no_arrivals.json"))
    result = bus.predictions("1850")
    assert result["predictions"] == []
    assert result["notes"] == ["No arrival times (1850)"]


def test_bad_key(http):
    http.add("/getpredictions", load("bus_bad_key.json"))
    with pytest.raises(UpstreamError) as info:
        bus.predictions("1850")
    assert "CTA_BUS_API_KEY" in str(info.value) and BUS_KEY not in str(info.value)


def test_vehicles(http):
    http.add("/getvehicles", load("bus_vehicles.json"))
    result = bus.vehicles(routes=["22"])
    v = result["vehicles"][0]
    assert v["lat"] == 41.88563 and v["heading"] == 358 and v["speed_mph"] == 12
    assert "load" not in v  # N/A is dropped


def test_vehicles_needs_one_selector(http):
    with pytest.raises(NotFound):
        bus.vehicles()
    with pytest.raises(NotFound):
        bus.vehicles(routes="22", vehicle_ids="8184")


def test_directions(http):
    http.add("/getdirections", load("bus_directions.json"))
    assert bus.directions("22")["directions"] == ["Northbound", "Southbound"]


@pytest.mark.parametrize("bad", ["22;drop", "a b", "../x"])
def test_ids_are_validated(http, bad):
    with pytest.raises(NotFound):
        bus.predictions(bad)
    assert http.requests == []


def test_too_many_ids(http):
    with pytest.raises(NotFound):
        bus.predictions([str(i) for i in range(11)])


def test_missing_bus_key(http, no_keys):
    with pytest.raises(MissingAPIKey):
        bus.routes()
