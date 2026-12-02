import pytest

from chicago_transit import train
from chicago_transit.errors import MissingAPIKey, NotFound, UpstreamError

from .conftest import TRAIN_KEY, load


def test_arrivals_normalizes_and_flags(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_clark_lake.json"))
    result = train.arrivals("clark and lake")
    assert result["station"]["map_id"] == "40380"
    assert result["as_of"] == "2026-11-30T08:00:30-06:00"
    by_run = {a["run"]: a for a in result["arrivals"]}
    blue = by_run["121"]
    assert blue["line"] == "Blue" and blue["due"] and blue["status"] == "Due" and blue["minutes"] == 1
    brown = by_run["412"]
    assert brown["minutes"] == 4 and brown["direction"] == "Kimball-bound" and brown["track"] == "Outer Loop"
    assert brown["position"]["heading"] == 269
    orange = by_run["707"]
    assert orange["delayed"] and orange["status"] == "Delayed" and orange["minutes"] == 11
    pink = by_run["317"]
    assert not pink["live"] and pink["schedule_fault"] and pink["status"] == "15 min (scheduled)"
    assert "position" not in pink
    assert [a["run"] for a in result["arrivals"]] == ["121", "412", "707", "317"]
    assert any("timetable" in n for n in result["notes"])
    assert any("schedule_fault" in n for n in result["notes"])
    params = http.params("/ttarrivals.aspx")[0]
    assert params["mapid"] == "40380" and params["outputType"] == "JSON" and params["key"] == TRAIN_KEY


def test_arrivals_single_eta_dict_and_line_filter(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_single.json"))
    result = train.arrivals("library", line="orange", max_results=3)
    assert len(result["arrivals"]) == 1
    assert result["arrivals"][0]["track"] == "Inner Loop"
    params = http.params("/ttarrivals.aspx")[0]
    assert params["rt"] == "Org" and params["max"] == "3"


def test_arrivals_by_platform_uses_stpid(http):
    http.add("/ttarrivals.aspx", load("tt_arrivals_single.json"))
    result = train.arrivals("30166")
    assert result["platform"]["stop_id"] == "30166"
    assert http.params("/ttarrivals.aspx")[0]["stpid"] == "30166"


def test_arrivals_line_not_at_station(http):
    with pytest.raises(NotFound):
        train.arrivals("40380", line="red")
    assert http.requests == []


def test_arrivals_empty(http):
    http.add("/ttarrivals.aspx", load("tt_no_eta.json"))
    result = train.arrivals("Clark/Lake")
    assert result["arrivals"] == []
    assert any("No predictions" in n for n in result["notes"])


def test_missing_key(no_keys, http):
    with pytest.raises(MissingAPIKey) as info:
        train.arrivals("Clark/Lake")
    assert "CTA_TRAIN_API_KEY" in str(info.value)
    assert http.requests == []


def test_error_code_mapped_without_leaking_key(http):
    http.add("/ttarrivals.aspx", load("tt_error_key.json"))
    with pytest.raises(UpstreamError) as info:
        train.arrivals("Clark/Lake")
    assert info.value.code == "101"
    assert TRAIN_KEY not in str(info.value)


def test_http_error_does_not_leak_key(http):
    import httpx

    http.add("/ttpositions.aspx", httpx.Response(503, text="down"))
    with pytest.raises(UpstreamError) as info:
        train.positions()
    assert "503" in str(info.value) and TRAIN_KEY not in str(info.value)


def test_positions_handles_dict_and_list_and_empty_routes(http):
    http.add("/ttpositions.aspx", load("tt_positions.json"))
    result = train.positions()
    assert result["count"] == 5
    assert result["count_by_line"]["Brown"] == 2 and result["count_by_line"]["Orange"] == 1
    assert result["count_by_line"]["Blue"] == 0
    orange = next(t for t in result["trains"] if t["run"] == "707")
    assert orange["track"] == "Inner Loop" and orange["direction"] == "Midway-bound"
    no_gps = next(t for t in result["trains"] if t["run"] == "808")
    assert "lat" not in no_gps
    assert http.params("/ttpositions.aspx")[0]["rt"] == "red,blue,brn,g,org,p,pink,y"


def test_positions_are_cached_briefly(http):
    http.add("/ttpositions.aspx", load("tt_positions.json"))
    train.positions()
    train.positions()
    assert len(http.params("/ttpositions.aspx")) == 1
    train.positions(ttl=0)
    assert len(http.params("/ttpositions.aspx")) == 2


def test_follow(http):
    http.add("/ttfollow.aspx", load("tt_follow.json"))
    result = train.follow("#412")
    assert result["line"] == "Brown" and result["position"]["lat"] == 41.8787
    assert [u["station"] for u in result["upcoming"]] == ["Washington/Wells", "Merchandise Mart"]
    assert http.params("/ttfollow.aspx")[0]["runnumber"] == "412"


def test_follow_rejects_non_numeric(http):
    with pytest.raises(NotFound):
        train.follow("abc")


def test_unknown_error_text_is_redacted(http):
    http.add("/ttarrivals.aspx", {"ctatt": {"errCd": "500", "errNm": f"Invalid parameter: key={TRAIN_KEY}"}})
    with pytest.raises(UpstreamError) as info:
        train.arrivals("Clark/Lake")
    assert TRAIN_KEY not in str(info.value) and "***" in str(info.value)
