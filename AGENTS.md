# Working on chicago-transit-cli (for any agent)

Public OSS repo (MIT). CLI + MCP server over CTA and City of Chicago transit feeds. Everything
here is public: no private notes, no keys, no personal data.

## Layout

| Path | What |
|---|---|
| `src/chicago_transit/train.py` | Train Tracker: arrivals, positions, follow |
| `src/chicago_transit/bus.py` | Bus Tracker v3 |
| `src/chicago_transit/alerts.py` | Customer Alerts and route status |
| `src/chicago_transit/loop.py` | `loop_status`: Loop trains, subways, downtown alerts |
| `src/chicago_transit/leave.py` | `when_to_leave`: walk/buffer departure timing for 'L' trains, CTA buses, and Metra |
| `src/chicago_transit/rail_graph.py`, `trip.py` | CTA 'L' directed rail topology and A → B door-to-door rail trip planner ('L' + Metra) with ADA/elevator & closure checks |
| `src/chicago_transit/timetable.py` | 'L' timetable from synced GTFS (SQLite): next rides, keyless arrivals |
| `src/chicago_transit/onboard.py` | `init`: writes places and the commute trip to config.toml |
| `src/chicago_transit/stations.py` | 'L' station index, fuzzy search, Loop geography; bundled `data/l_stops.json` |
| `src/chicago_transit/divvy.py`, `ridership.py`, `gtfs.py`, `places.py`, `geocode.py` | Divvy, Data Portal, GTFS bus stops, nearby, Nominatim geocoding |
| `src/chicago_transit/metra.py` | Metra: static GTFS timetable (auto-downloaded) + GTFS-Realtime delays, positions, alerts |
| `src/chicago_transit/snapshot.py`, `compact.py` | Combined `commute_snapshot` and compact MCP/CLI formatters |
| `src/chicago_transit/history.py` | SQLite recorder and headway/summary queries |
| `src/chicago_transit/cli.py`, `mcp_server.py` | The two front ends; keep them thin |
| `docs/DATA_SOURCES.md` | Endpoints, keys, limits, quirks, with check dates |
| `tests/` | Offline tests; `tests/fixtures/` holds responses in each API's documented shape |

## Rules

- Keys travel in query strings. Never log or print request URLs, never put a URL in an error,
  keep `httpx`/`httpcore` loggers at WARNING (`net.py`). Tests assert keys never appear in errors.
- Every network call goes through `net.get_json` / `net.download`. They cap response, cache and
  download sizes, and a request that carries a key never follows a redirect.
- Feed text is untrusted. The CLI prints through `cli._safe`; validate anything from a feed or a
  synced file before it goes into SoQL, SQL or a path.
- History queries open the database read-only (`history.connect(create=False)`); only `record` writes.
- CTA JSON gives one-item lists as objects: wrap with `net.as_list`.
- CTA times are Chicago local without offset: parse with `timeutil.parse_cta`, emit ISO with offset.
- Facts about a data source go in `docs/DATA_SOURCES.md` with the date checked; mark what was
  read from docs but not exercised live.
- Station names are matched heuristically. Do not keep patching the scorer for one query: add an
  alias in `stations.ALIASES` or let the ambiguity error list candidates.
- New MCP tools: read-only, annotated, errors as `ToolError` via `_run`, results as plain dicts.
- Tool descriptions say what the tool returns by default (compact output, not `verbose`), when to
  use it and which tool to use instead, what it errors on and which key it needs. Every parameter
  has a description. Glama grades these (TDQS), and the weakest tool counts for 40% of that part.

## Checks

```bash
uv sync
uv run ruff check
uv run pytest -q
uv run chicago-transit doctor     # live checks; train/bus probes only run when keys are set
```

Refresh the bundled station list with `uv run chicago-transit sync` and copy the synced
`l_stops.json` into `src/chicago_transit/data/` when CTA changes stations.

## Status

v0.3.0 (2026-12-16). Exercised live: Train Tracker (arrivals, positions, follow, record,
history, MCP over stdio), Bus Tracker (routes, directions, stops, predictions, vehicles, MCP over
stdio), alerts, route status, stations, GTFS, Divvy, ridership, Metra static timetable.

Renamed from `chitransit` on 2026-12-02: that name belongs to a ChiTransit mobile app and to
sohammandal/chitransit. Distribution and repo `chicago-transit-cli`, import package
`chicago_transit`, command `chicago-transit`, env prefix `CHICAGO_TRANSIT_`.

Added in v0.2.0: Metra in `when_to_leave` and `commute_snapshot`, `SavedPlace` Metra and
`accessible` preferences, compact MCP/CLI projection and saved-place/GTFS-bus resolution in
`when_to_leave`, `gtfs.sync()` rail inter-station run times (`rail_times.json`), and A → B
door-to-door rail routing (`trip` / `plan_trip`) with Loop directionality, Metra + 'L' combos,
live next-train timing, station closure avoidance, and ADA/elevator outage checks.

Metra realtime (`tripupdates`, `positions`, `alerts`): exercised live 2026-12-09. The host's
gateway refuses non-browser User-Agents (see `docs/DATA_SOURCES.md`).

Added in v0.2.1: the `chicago-transit-cli` command, so `uvx chicago-transit-cli` works, and
`server.json` for the MCP registry.

Added in v0.3.0: `depart_at` / `arrive_by` / `prefer` / `reverse` in `trip` and `plan_trip`, the 'L'
timetable (keyless `arrivals` and `leave`), saved trips, `init`, `--watch`, ruff in CI. Trips rank by
arrival, an explicit walking limit is hard, and accessibility is null when elevators were not checked.

Releasing: bump `pyproject.toml`, `src/chicago_transit/__init__.py` and both versions in
`server.json`, then push a `v*` tag. `release.yml` publishes to PyPI (trusted publisher,
environment `pypi`), the MCP registry (GitHub OIDC) and GitHub releases. The registry checks the
`mcp-name` comment in `README.md`, so keep it.
