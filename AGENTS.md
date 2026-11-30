# Working on chitransit (for any agent)

Public OSS repo (MIT). CLI + MCP server over CTA and City of Chicago transit feeds. Everything
here is public: no private notes, no keys, no personal data.

## Layout

| Path | What |
|---|---|
| `src/chitransit/train.py` | Train Tracker: arrivals, positions, follow |
| `src/chitransit/bus.py` | Bus Tracker v3 |
| `src/chitransit/alerts.py` | Customer Alerts and route status |
| `src/chitransit/loop.py` | `loop_status`: Loop trains, subways, downtown alerts |
| `src/chitransit/stations.py` | 'L' station index, fuzzy search, Loop geography; bundled `data/l_stops.json` |
| `src/chitransit/divvy.py`, `ridership.py`, `gtfs.py`, `places.py` | Divvy, Data Portal, GTFS bus stops, nearby |
| `src/chitransit/history.py` | SQLite recorder and headway/summary queries |
| `src/chitransit/cli.py`, `mcp_server.py` | The two front ends; keep them thin |
| `docs/DATA_SOURCES.md` | Endpoints, keys, limits, quirks, with check dates |
| `tests/` | Offline tests; `tests/fixtures/` holds responses in each API's documented shape |

## Rules

- Keys travel in query strings. Never log or print request URLs, never put a URL in an error,
  keep `httpx`/`httpcore` loggers at WARNING (`net.py`). Tests assert keys never appear in errors.
- Every network call goes through `net.get_json` / `net.download`.
- CTA JSON gives one-item lists as objects: wrap with `net.as_list`.
- CTA times are Chicago local without offset: parse with `timeutil.parse_cta`, emit ISO with offset.
- Facts about a data source go in `docs/DATA_SOURCES.md` with the date checked; mark what was
  read from docs but not exercised live.
- Station names are matched heuristically. Do not keep patching the scorer for one query: add an
  alias in `stations.ALIASES` or let the ambiguity error list candidates.
- New MCP tools: read-only, annotated, errors as `ToolError` via `_run`, results as plain dicts.

## Checks

```bash
uv sync
uv run pytest -q
uv run chitransit doctor     # live checks; train/bus probes only run when keys are set
```

Refresh the bundled station list with `uv run chitransit sync` and copy the synced
`l_stops.json` into `src/chitransit/data/` when CTA changes stations.

## Status

v0.1.0 (2026-11-30). Train and bus calls are built from the official docs and tested on fixtures;
they have not been run against the live APIs yet (no key on the build machine). Alerts, route
status, stations, GTFS, Divvy and ridership were exercised live.

Next: verify Train/Bus Tracker live with real keys; Metra GTFS-RT; PyPI release.
