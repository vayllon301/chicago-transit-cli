from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from chicago_transit import geocode, gtfs, metra, net, stations

FIXTURES = Path(__file__).parent / "fixtures"
TRAIN_KEY = "train-key-for-tests"
BUS_KEY = "bus-key-for-tests"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeHTTP:
    """Route requests by path suffix to fixture payloads; record what was asked."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.requests: list[httpx.Request] = []

    def add(self, suffix: str, payload: Any) -> None:
        self.routes[suffix] = payload

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for suffix, payload in self.routes.items():
            if request.url.path.endswith(suffix):
                if callable(payload):
                    payload = payload(request)
                if isinstance(payload, httpx.Response):
                    return payload
                return httpx.Response(200, json=payload)
        return httpx.Response(404, json={"error": f"no fixture for {request.url.path}"})

    def params(self, suffix: str) -> list[dict[str, str]]:
        return [dict(r.url.params) for r in self.requests if r.url.path.endswith(suffix)]


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHICAGO_TRANSIT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CHICAGO_TRANSIT_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("CHICAGO_TRANSIT_PLACES", raising=False)
    monkeypatch.setenv("CTA_TRAIN_API_KEY", TRAIN_KEY)
    monkeypatch.setenv("CTA_BUS_API_KEY", BUS_KEY)
    monkeypatch.delenv("METRA_API_KEY", raising=False)
    monkeypatch.setattr(geocode, "MIN_INTERVAL", 0.0)
    geocode.reset_rate_limit()
    stations.reset_index()
    gtfs.reset()
    metra.reset()
    fake = FakeHTTP()
    net.set_transport(httpx.MockTransport(fake.handler))
    yield fake
    net.set_transport(None)
    geocode.reset_rate_limit()
    stations.reset_index()
    gtfs.reset()
    metra.reset()


@pytest.fixture
def http(isolated: FakeHTTP) -> FakeHTTP:
    return isolated


@pytest.fixture
def no_keys(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    monkeypatch.delenv("CTA_TRAIN_API_KEY", raising=False)
    monkeypatch.delenv("CTA_BUS_API_KEY", raising=False)
    return lambda: None
