"""`chicago-transit init`: save home, work and the commute between them to config.toml."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any

from chicago_transit import config, gtfs, places, timetable, timeutil
from chicago_transit.errors import ChicagoTransitError, ConfigError

_KEYS = (
    (config.TRAIN_KEY_ENV, config.train_key, config.TRAIN_KEY_URL, "live 'L' arrivals"),
    (config.BUS_KEY_ENV, config.bus_key, config.BUS_KEY_URL, "bus arrivals"),
    (config.METRA_KEY_ENV, config.metra_key, config.METRA_KEY_URL, "live Metra delays"),
)


def _toml_table(header: str, values: dict[str, Any]) -> str:
    # JSON strings, numbers and booleans are valid TOML values.
    return "\n".join([f"[{header}]", *(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in values.items())]) + "\n"


def _place_table(query: str) -> tuple[dict[str, Any], str]:
    """Look the place up now, so a typo fails here and not on the first trip."""
    loc = places.resolve_location(query)
    if loc.source == "station" and loc.station is not None:
        return {"station": loc.station.map_id}, loc.label
    values: dict[str, Any] = {} if loc.source == "coords" else {"address": query.strip()}
    return {**values, "lat": round(loc.lat, 6), "lon": round(loc.lon, 6)}, loc.label


def _append(tables: list[str]) -> None:
    """Add tables to config.toml, leaving what is already there (comments included) untouched."""
    target = config.config_path()
    before = target.read_text(encoding="utf-8") if target.exists() else ""
    text = (before.rstrip("\n") + "\n\n" if before.strip() else "") + "\n".join(tables)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        # The file holds home coordinates: readable by its owner only.
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            fh.write(text)
        config.parse_config(text, str(target))
        os.replace(tmp, target.resolve() if target.is_symlink() else target)
    finally:
        tmp.unlink(missing_ok=True)


def run(
    *,
    home: str | None = None,
    work: str | None = None,
    arrive_by: str | None = None,
    sync: bool | None = None,
    ask: Callable[[str], str] | None = None,
    say: Callable[[str], None] = lambda text: None,
) -> dict[str, Any]:
    """Save what is given and, when `ask` is set, prompt for the rest. Existing entries are kept.
    `say` shows progress; its text can quote a feed, so the caller makes it safe to print."""
    if ask is None and not (home or work or arrive_by or sync):
        raise ValueError("Run `chicago-transit init` in a terminal, or pass --home, --work, --arrive-by and --sync.")
    known, trips = config.saved_places(), config.saved_trips()
    tables: list[str] = []
    saved: list[str] = []
    notes: list[str] = []

    for name, given in (("home", home), ("work", work)):
        if name in known:
            notes.append(f"Kept your existing {name!r}.")
            continue
        query = given
        while True:
            if query is None and ask is not None:
                query = ask(f"{name.title()} (address, 'L' station or LAT,LON; Enter to skip): ")
            if not (query or "").strip():
                break
            try:
                values, label = _place_table(str(query))
            except ChicagoTransitError as exc:
                if ask is None or given is not None:
                    raise
                say(str(exc))
                query = None
                continue
            tables.append(_toml_table(f"places.{name}", values))
            saved.append(f"{name}: {label}")
            break

    have = {*known, *(s.split(":")[0] for s in saved)}
    if "commute" in trips:
        notes.append("Kept your existing 'commute' trip.")
    elif {"home", "work"} <= have:
        while True:
            when = arrive_by
            if when is None and ask is not None:
                when = ask("Be at work by (e.g. 09:00; Enter for no fixed time): ")
            when = (when or "").strip()
            try:
                if when:
                    timeutil.parse_future(when)
                break
            except ValueError as exc:
                if ask is None or arrive_by is not None:
                    raise
                say(str(exc))
        tables.append(_toml_table("trips.commute", {"from": "home", "to": "work", **({"arrive_by": when} if when else {})}))
        saved.append("trip 'commute': home → work" + (f", arriving by {when}" if when else ""))
    elif arrive_by:
        raise ValueError("--arrive-by needs both home and work.")

    if tables:
        try:
            _append(tables)
        except OSError as exc:
            raise ConfigError(f"Could not write {config.config_path()}: {exc.strerror}") from None

    if sync is None and ask is not None and not timetable.covers(timeutil.now()):
        sync = ask("Download the CTA timetable, about 50 MB, so 'L' times work without a key? [Y/n] ").strip().lower() in ("", "y", "yes")
    if sync:
        say("Downloading the CTA timetable (about 50 MB; takes around a minute)...")
        gtfs.sync()
    return {
        "config": str(config.config_path()),
        "saved": saved,
        "timetable": "ready" if timetable.covers(timeutil.now()) else "not synced (chicago-transit sync --gtfs)",
        "keys": {name: "set" if get() else f"missing: {url} ({what})" for name, get, url, what in _KEYS},
        "notes": notes,
    }
