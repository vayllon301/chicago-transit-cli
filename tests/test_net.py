import httpx
import pytest

from chicago_transit import bus, net
from chicago_transit.errors import UpstreamError

from .conftest import BUS_KEY


def test_keyed_request_does_not_follow_redirects(http):
    http.add("/getroutes", lambda r: httpx.Response(302, headers={"Location": f"http://plain.example/x?{r.url.query.decode()}"}))
    with pytest.raises(UpstreamError) as info:
        bus.routes()
    assert "302" in str(info.value) and BUS_KEY not in str(info.value)
    assert [r.url.host for r in http.requests] == ["www.ctabustracker.com"]


def test_keyless_request_still_follows_redirects(http):
    http.add("/old.json", httpx.Response(301, headers={"Location": "https://example.org/new.json"}))
    http.add("/new.json", {"ok": True})
    assert net.get_json("https://example.org/old.json", service="test") == {"ok": True}


def test_oversized_json_is_refused(http, monkeypatch):
    monkeypatch.setattr(net, "MAX_JSON_BYTES", 1000)
    http.add("/big.json", ["x" * 2000])
    with pytest.raises(UpstreamError, match="too large"):
        net.get_json("https://example.org/big.json", service="test")
    http.add("/error.json", httpx.Response(500, text="x" * 2000))
    with pytest.raises(UpstreamError, match="HTTP 500"):
        net.get_json("https://example.org/error.json", service="test")


def test_cache_is_bounded_by_bytes(http, monkeypatch):
    monkeypatch.setattr(net, "_CACHE_MAX_BYTES", 1000)
    http.add("/feed.json", ["x" * 300])
    for n in range(10):
        net.get_json("https://example.org/feed.json", {"n": n}, ttl=3600, service="test")
    assert sum(entry[2] for entry in net._cache.values()) <= 1000
    assert net.get_json("https://example.org/feed.json", {"n": 9}, ttl=3600, service="test") == ["x" * 300]
    assert len(http.requests) == 10  # the newest entry is still served from cache


def test_oversized_download_is_refused_and_cleaned_up(http, monkeypatch, tmp_path):
    monkeypatch.setattr(net, "MAX_DOWNLOAD_BYTES", 1000)
    http.add("/feed.zip", httpx.Response(200, content=b"z" * 5000))
    dest = tmp_path / "feed.zip"
    with pytest.raises(UpstreamError, match="too large"):
        net.download("https://example.org/feed.zip", dest, service="test")
    assert list(tmp_path.iterdir()) == []
