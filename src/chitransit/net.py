"""One shared HTTP client with a small in-process TTL cache.

Error messages never include request URLs, because CTA API keys travel in the query string.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from chitransit import __version__
from chitransit.errors import UpstreamError

# httpx logs each request URL at INFO, and CTA keys travel in the query string. Keep those
# loggers quiet so a host that turns on INFO logging (MCP servers do) never prints a key.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

USER_AGENT = f"chitransit/{__version__}"
TIMEOUT = httpx.Timeout(15.0, connect=10.0)

_lock = threading.Lock()
_client: httpx.Client | None = None
_transport: httpx.BaseTransport | None = None
_cache: dict[str, tuple[float, Any]] = {}
_CACHE_MAX = 512


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """Swap the transport (tests use httpx.MockTransport). Clears the cache."""
    global _client, _transport
    with _lock:
        if _client is not None:
            _client.close()
        _client = None
        _transport = transport
        _cache.clear()


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _get_client() -> httpx.Client:
    global _client
    with _lock:
        if _client is None:
            _client = httpx.Client(
                headers={"User-Agent": USER_AGENT},
                timeout=TIMEOUT,
                follow_redirects=True,
                transport=_transport,
            )
        return _client


def _cache_key(url: str, params: dict[str, Any] | None) -> str:
    items = sorted((params or {}).items())
    return url + "?" + "&".join(f"{k}={v}" for k, v in items)


def _request(url: str, params: dict[str, Any] | None, service: str) -> httpx.Response:
    try:
        response = _get_client().get(url, params=params)
    except httpx.TimeoutException:
        raise UpstreamError(service, "request timed out") from None
    except httpx.HTTPError as exc:
        raise UpstreamError(service, f"could not connect ({type(exc).__name__})") from None
    if response.status_code >= 400:
        raise UpstreamError(service, f"HTTP {response.status_code}")
    return response


def get_json(url: str, params: dict[str, Any] | None = None, *, ttl: float = 0, service: str) -> Any:
    """GET a JSON document, served from cache when a fresh copy exists."""
    key = _cache_key(url, params)
    if ttl > 0:
        with _lock:
            hit = _cache.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
    response = _request(url, params, service)
    try:
        data = json.loads(response.content.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise UpstreamError(service, "response was not valid JSON") from None
    if ttl > 0:
        with _lock:
            if len(_cache) >= _CACHE_MAX:
                now = time.monotonic()
                for stale in [k for k, (exp, _) in _cache.items() if exp <= now]:
                    del _cache[stale]
                if len(_cache) >= _CACHE_MAX:
                    _cache.clear()
            _cache[key] = (time.monotonic() + ttl, data)
    return data


def download(url: str, dest: Path, *, service: str) -> dict[str, str]:
    """Stream a large file to dest. Returns selected response headers."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with _get_client().stream("GET", url, timeout=httpx.Timeout(120.0, connect=10.0)) as response:
            if response.status_code >= 400:
                raise UpstreamError(service, f"HTTP {response.status_code}")
            with tmp.open("wb") as fh:
                for chunk in response.iter_bytes(1 << 16):
                    fh.write(chunk)
            headers = {k: response.headers.get(k, "") for k in ("last-modified", "content-length")}
    except httpx.HTTPError as exc:
        tmp.unlink(missing_ok=True)
        raise UpstreamError(service, f"download failed ({type(exc).__name__})") from None
    tmp.replace(dest)
    return headers


def redact(text: str, *secrets: str | None) -> str:
    """Remove API keys from text that came back from a server (some APIs echo parameters)."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def as_list(value: Any) -> list[Any]:
    """CTA's XML-to-JSON output gives a dict for one item and a list for several."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]
