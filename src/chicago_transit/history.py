"""Record live 'L' train positions to SQLite and answer questions about the past.

CTA serves only the present, so history starts when you run `chicago-transit record`. One
ttpositions request covers all eight lines, so polling every 60 s uses ~1,440 of the
100,000 requests a key gets per day.
"""

from __future__ import annotations

import math
import sqlite3
import statistics
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from chicago_transit import config, lines, places, stations, timeutil, train
from chicago_transit.errors import MissingAPIKey, NotFound, UpstreamError

MIN_INTERVAL = 15.0
SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    feed_ts TEXT,
    ok INTEGER NOT NULL,
    lines TEXT NOT NULL,
    n_trains INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS polls_ts ON polls(ts);
CREATE TABLE IF NOT EXISTS train_obs (
    poll_id INTEGER NOT NULL REFERENCES polls(id),
    ts INTEGER NOT NULL,
    line TEXT NOT NULL,
    run TEXT NOT NULL,
    destination TEXT,
    direction TEXT,
    next_map_id TEXT,
    next_stop_id TEXT,
    next_arrival TEXT,
    lat REAL,
    lon REAL,
    heading INTEGER,
    due INTEGER NOT NULL,
    delayed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS obs_line_ts ON train_obs(line, ts);
CREATE INDEX IF NOT EXISTS obs_station_ts ON train_obs(next_map_id, ts);
"""


def connect(path: Path | str | None = None, create: bool = True) -> sqlite3.Connection:
    db = Path(path) if path else config.history_db_path()
    if not create:
        if not db.exists():
            raise NotFound(f"No history database at {db}. Start one with `chicago-transit record` (needs {config.TRAIN_KEY_ENV}).")
        # Queries open the file read-only: no journal switch, no schema, no writes.
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("SELECT 1 FROM polls LIMIT 1")
        except sqlite3.DatabaseError:
            conn.close()
            raise NotFound(f"{db} is not a chicago-transit history database.") from None
        return conn
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    conn.commit()
    return conn


def _store(conn: sqlite3.Connection, ts: int, requested: str, data: dict[str, Any] | None, error: str | None) -> int:
    cur = conn.execute(
        "INSERT INTO polls(ts, feed_ts, ok, lines, n_trains, error) VALUES (?, ?, ?, ?, ?, ?)",
        (ts, data.get("as_of") if data else None, int(data is not None), requested, data["count"] if data else None, error),
    )
    poll_id = int(cur.lastrowid or 0)
    if data:
        conn.executemany(
            "INSERT INTO train_obs(poll_id, ts, line, run, destination, direction, next_map_id, next_stop_id,"
            " next_arrival, lat, lon, heading, due, delayed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    poll_id, ts, t["line"] or "?", str(t["run"]), t.get("destination"), t.get("direction"),
                    t.get("next_map_id"), t.get("next_stop_id"), t.get("next_arrival"), t.get("lat"), t.get("lon"),
                    t.get("heading"), int(t["due"]), int(t["delayed"]),
                )
                for t in data["trains"]
                if t.get("run")
            ],
        )
    conn.commit()
    return poll_id


def record(
    db_path: Path | str | None = None,
    interval: float = 60.0,
    line_filter: list[str] | str | None = None,
    max_polls: int | None = None,
    on_poll: Callable[[dict[str, Any]], None] | None = None,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """Poll train positions every `interval` seconds until stopped or max_polls is reached."""
    if not math.isfinite(interval) or interval < MIN_INTERVAL:
        raise ValueError(f"Poll at most every {MIN_INTERVAL:.0f} s to stay polite to CTA.")
    if not config.train_key():
        raise MissingAPIKey(train.SERVICE, config.TRAIN_KEY_ENV, config.TRAIN_KEY_URL)
    chosen = lines.parse_many(line_filter)
    requested = ",".join(line.positions_id for line in chosen)
    conn = connect(db_path)
    stop = stop or threading.Event()
    done = ok = 0
    next_at = time.monotonic()
    try:
        while max_polls is None or done < max_polls:
            ts = int(time.time())
            data: dict[str, Any] | None = None
            error: str | None = None
            try:
                data = train.positions([line.name for line in chosen], ttl=0)
            except UpstreamError as exc:
                error = str(exc)
                if exc.code == "101":
                    _store(conn, ts, requested, None, error)
                    raise
            _store(conn, ts, requested, data, error)
            done += 1
            ok += int(data is not None)
            if on_poll:
                on_poll({"ts": timeutil.iso(timeutil.from_unix(ts)), "ok": data is not None,
                         "trains": data["count"] if data else 0, "error": error})
            if max_polls is not None and done >= max_polls:
                break
            next_at += interval
            delay = next_at - time.monotonic()
            if delay < 0:
                next_at = time.monotonic()
                delay = 0
            if stop.wait(delay):
                break
    finally:
        conn.close()
    return {"polls": done, "ok": ok, "db": str(db_path or config.history_db_path())}


# -- queries --------------------------------------------------------------------------------


def _window(since: str | None, until: str | None) -> tuple[int, int]:
    now = timeutil.now()
    start = timeutil.parse_when(since or "24h", now)
    end = timeutil.parse_when(until, now) if until else now
    if start >= end:
        raise NotFound("The start of the window must be before its end.")
    return int(start.timestamp()), int(end.timestamp())


def _poll_times(
    conn: sqlite3.Connection, start: int, end: int, line: lines.Line | None = None
) -> tuple[list[int], int]:
    """Successful poll times and the poll count, counting only polls that asked for `line`."""
    rows = conn.execute("SELECT ts, ok, lines FROM polls WHERE ts BETWEEN ? AND ? ORDER BY ts", (start, end)).fetchall()
    if line is not None:
        rows = [r for r in rows if line.positions_id in str(r["lines"]).split(",")]
    return [r["ts"] for r in rows if r["ok"]], len(rows)


def _typical_interval(ok_ts: list[int]) -> float | None:
    gaps = [b - a for a, b in zip(ok_ts, ok_ts[1:]) if b > a]
    return float(statistics.median(gaps)) if gaps else None


def _outages(ok_ts: list[int], interval: float | None) -> list[tuple[int, int]]:
    if interval is None:
        return []
    limit = 3 * interval
    return [(a, b) for a, b in zip(ok_ts, ok_ts[1:]) if b - a > limit]


def summary(since: str | None = None, until: str | None = None, line: str | None = None, db_path: Path | str | None = None) -> dict[str, Any]:
    start, end = _window(since, until)
    wanted = lines.get(line) if line else None
    conn = connect(db_path, create=False)
    try:
        ok_ts, total = _poll_times(conn, start, end)
        interval = _typical_interval(ok_ts)
        outages = _outages(ok_ts, interval)
        query = (
            "SELECT line, COUNT(*) AS obs, COUNT(DISTINCT run) AS runs, SUM(delayed) AS delayed"
            " FROM train_obs WHERE ts BETWEEN ? AND ?"
        )
        params: list[Any] = [start, end]
        if wanted:
            query += " AND line = ?"
            params.append(wanted.name)
        query += " GROUP BY line ORDER BY line"
        per_line = {}
        for r in conn.execute(query, params).fetchall():
            line_def = lines.find(r["line"])
            n_ok = len(_poll_times(conn, start, end, line_def)[0]) if line_def else len(ok_ts)
            counts = [
                c["n"]
                for c in conn.execute(
                    "SELECT COUNT(*) AS n FROM train_obs WHERE ts BETWEEN ? AND ? AND line = ? GROUP BY poll_id",
                    (start, end, r["line"]),
                ).fetchall()
            ]
            per_line[r["line"]] = {
                "avg_trains_in_service": round(sum(counts) / n_ok, 1) if n_ok else None,
                "max_trains_in_service": max(counts) if counts else 0,
                "distinct_runs": r["runs"],
                "delayed_share": round(r["delayed"] / r["obs"], 4) if r["obs"] else None,
                "observations": r["obs"],
            }
    finally:
        conn.close()
    return {
        "from": timeutil.iso(timeutil.from_unix(start)),
        "to": timeutil.iso(timeutil.from_unix(end)),
        "polls": total,
        "polls_ok": len(ok_ts),
        "first_poll": timeutil.iso(timeutil.from_unix(ok_ts[0])) if ok_ts else None,
        "last_poll": timeutil.iso(timeutil.from_unix(ok_ts[-1])) if ok_ts else None,
        "typical_interval_s": interval,
        "outages": [
            {"from": timeutil.iso(timeutil.from_unix(a)), "to": timeutil.iso(timeutil.from_unix(b))} for a, b in outages
        ],
        "lines": per_line,
        "notes": [
            "delayed_share is the share of train observations CTA flagged isDly (not moving between track circuits).",
            "avg_trains_in_service averages over successful polls that requested the line, including polls with zero trains.",
        ],
    }


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def headways(
    station: str,
    line: str,
    since: str | None = None,
    until: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Time between consecutive trains passing a station, per direction, from recorded positions.

    A train passes station S when its next stop stops being S between two polls; the passage
    time is the midpoint of those polls, so it is accurate to about half the poll interval.
    """
    start, end = _window(since, until)
    wanted = lines.get(line)
    found, _ = places.resolve_station(station, line=wanted.name)
    conn = connect(db_path, create=False)
    try:
        ok_ts, _total = _poll_times(conn, start, end, wanted)
        interval = _typical_interval(ok_ts)
        if interval is None:
            raise NotFound("Not enough recorded polls in that window to measure headways.")
        outages = _outages(ok_ts, interval)
        continuity = 3 * interval
        passages: dict[str, list[float]] = defaultdict(list)
        prev = None
        # Walk the cursor: a long recording holds millions of rows for one line.
        for row in conn.execute(
            "SELECT ts, run, direction, next_map_id FROM train_obs WHERE line = ? AND ts BETWEEN ? AND ?"
            " ORDER BY run, ts",
            (wanted.name, start, end),
        ):
            if prev is not None and prev["run"] == row["run"] and row["ts"] - prev["ts"] <= continuity:
                if prev["next_map_id"] == found.map_id and row["next_map_id"] != found.map_id:
                    passages[prev["direction"] or "unknown"].append((prev["ts"] + row["ts"]) / 2)
            prev = row
    finally:
        conn.close()
    result: dict[str, Any] = {}
    for direction, times in sorted(passages.items()):
        times.sort()
        gaps = []
        skipped = 0
        for a, b in zip(times, times[1:]):
            if any(o_start < b and o_end > a for o_start, o_end in outages):
                skipped += 1
                continue
            gaps.append((b - a, a, b))
        minutes = [g[0] / 60 for g in gaps]
        entry: dict[str, Any] = {"trains_passed": len(times), "headways": len(gaps), "skipped_over_outages": skipped}
        if minutes:
            entry.update(
                {
                    "median_min": round(statistics.median(minutes), 1),
                    "p90_min": round(_percentile(minutes, 0.9), 1),
                    "max_min": round(max(minutes), 1),
                    "bunched_under_2min": sum(1 for m in minutes if m < 2),
                    "longest_gaps": [
                        {
                            "minutes": round(g / 60, 1),
                            "from": timeutil.iso(timeutil.from_unix(a)),
                            "to": timeutil.iso(timeutil.from_unix(b)),
                        }
                        for g, a, b in sorted(gaps, reverse=True)[:5]
                    ],
                }
            )
        result[direction] = entry
    return {
        "station": found.summary(),
        "line": wanted.name,
        "from": timeutil.iso(timeutil.from_unix(start)),
        "to": timeutil.iso(timeutil.from_unix(end)),
        "typical_interval_s": interval,
        "directions": result,
        "notes": [
            f"Passage times are accurate to about ±{interval / 2:.0f} s (half the poll interval).",
            "Gaps that span a recording outage are skipped, not counted as long headways.",
        ],
    }
