"""Errors with messages written for the person or agent who has to act on them."""

from __future__ import annotations

from typing import Any


class ChicagoTransitError(Exception):
    """Base class for every error this package raises on purpose."""


class MissingAPIKey(ChicagoTransitError):
    def __init__(self, service: str, env_var: str, url: str):
        self.service = service
        self.env_var = env_var
        super().__init__(
            f"{service} needs a free API key. Get one at {url} and set it in the {env_var} environment variable."
        )


class UpstreamError(ChicagoTransitError):
    """The data source answered with an error, or could not be reached."""

    def __init__(self, service: str, message: str, code: str | None = None):
        self.service = service
        self.code = code
        prefix = f"{service} error {code}" if code else f"{service} error"
        super().__init__(f"{prefix}: {message}")


class NotFound(ChicagoTransitError):
    pass


class ConfigError(ChicagoTransitError):
    """Invalid user configuration (config.toml or CHICAGO_TRANSIT_PLACES)."""


class Ambiguous(ChicagoTransitError):
    def __init__(self, message: str, candidates: list[dict[str, Any]]):
        self.candidates = candidates
        lines = "; ".join(
            f"{c.get('map_id') or c.get('stop_id')} {c.get('descriptive_name') or c['name']}" for c in candidates
        )
        super().__init__(f"{message} Candidates: {lines}")
