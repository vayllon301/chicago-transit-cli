# chicago-transit-cli

<!-- mcp-name: io.github.vayllon301/chicago-transit-cli -->

Ask your AI assistant, or your terminal, how to get around Chicago: CTA 'L' trains and buses, Metra,
Divvy, service alerts and door-to-door rail trips. It is a command-line tool and an MCP server built on
the official feeds.

Try it now. This needs [uv](https://docs.astral.sh/uv/) and no API key:

```console
$ uvx --from git+https://github.com/vayllon301/chicago-transit-cli chicago-transit-cli trip "Wrigley Field, Chicago" "O'Hare"
Option 1: 74.8 min (1 transfer, estimated)
Leg        Route                Time                    Details
---------  -------------------  ----------------------  --------------------------------------
Walk       to Addison           2.9 min                 181 m
Red Line   Addison → Lake       3.5m wait + 15.1m ride  7 stops
Transfer   Lake → Washington    3.5 min walk            Lake/Washington Pedway transfer (free)
Blue Line  Washington → O'Hare  4m wait + 45.8m ride    17 stops
  ! accessibility: Washington (transfer) is not ADA accessible.
  ! [Minor Delays] Blue Line Delays
```

Add it to Claude Code (other clients [below](#mcp-server)):

```bash
claude mcp add chicago-transit -- uvx --from git+https://github.com/vayllon301/chicago-transit-cli chicago-transit-cli mcp
```

Then ask:

- "Is the Blue Line OK right now?"
- "How do I get from Wrigley Field to O'Hare without stairs?"
- "When is the next Metra from Union Station to Aurora, and when should I leave?"
- "Are there e-bikes near Millennium Park?"

## What works without a key

| No key | With free CTA and Metra keys |
|---|---|
| Door-to-door rail trips ('L' + Metra, transfers, closures, elevator outages), now or planned ahead | Trips timed against live trains |
| Scheduled 'L' times and "when should I leave?" for trains, after one `sync --gtfs` | Live "when should I leave?" for trains and buses |
| Line status, delays, reroutes, elevator outages | Live 'L' arrivals and the position of every train |
| Metra timetable on all 11 lines | Live Metra delays, cancellations and positions |
| Divvy bikes, e-bikes, scooters and docks | Bus arrivals and live bus positions |
| 'L' station and bus route ridership history, station search | A recorder for headways, gaps and bunching over time |

CTA only serves the present, so the recorder is how you answer "how bad was the Brown Line this
morning?" Requests go straight to the official feeds with your own keys: no proxy, no account with
anyone else.

## Install

Python 3.10 or newer. `uvx --from git+https://github.com/vayllon301/chicago-transit-cli chicago-transit-cli` runs it without installing. To keep it:

```bash
uv tool install git+https://github.com/vayllon301/chicago-transit-cli
chicago-transit init                  # asks for home, work and when you start; offers the CTA timetable
chicago-transit trip commute          # when to leave, and the next train if you miss it
chicago-transit doctor                # shows which keys are set and checks the feeds
```

## API keys

| Feature | Key | Get it |
|---|---|---|
| 'L' arrivals, positions, follow, `loop` trains, `record` | `CTA_TRAIN_API_KEY` | [Train Tracker API](https://www.transitchicago.com/developers/traintrackerapply/) (free) |
| Bus arrivals, vehicles, routes, stops | `CTA_BUS_API_KEY` | [Bus Tracker API](https://www.transitchicago.com/developers/bustracker/) (free, sign in at ctabustracker.com) |
| Live Metra delays, cancellations, train positions, alerts | `METRA_API_KEY` | [Metra GTFS-Realtime](https://metra.com/developers) (free, accept Metra's license) |
| Alerts, line status, stations, Divvy, ridership, GTFS bus stop search, Metra timetable | none | |

Set them as environment variables (see `.env.example`). Each CTA key allows 100,000 requests a day.
CTA keys travel in the query string, so chicago-transit never logs request URLs or puts them in errors;
the Metra key is sent as a bearer token.

## Command line

```bash
chicago-transit loop                                  # the Loop right now
chicago-transit snapshot                              # commute snapshot for saved "home" (adds Metra automatically if configured)
chicago-transit snapshot --metra --accessible         # include nearest Metra and keep station elevator outages visible
chicago-transit trip home "O'Hare"                    # door-to-door rail routing ('L' + Metra) with ETA, alerts and ADA/elevator check
chicago-transit trip home work --arrive-by 09:00       # latest departures that still make it; or --depart-at "fri 17:30"
chicago-transit trip commute --reverse                # a saved trip, backwards
chicago-transit trip home work --prefer least-walking --max-walk 8  # or fewest-transfers; --max-walk is a hard limit
chicago-transit trip commute --watch                  # refresh every 30 s (also arrivals, leave, loop, snapshot, bus arrivals, metra dep)
chicago-transit trip "Washington/Wabash" Midway --accessible  # avoid non-ADA stations and active elevator outages
chicago-transit arrivals "Clark/Lake"                 # next trains (names are fuzzy: "clark and lake" works)
chicago-transit arrivals western --line brown         # several stations share a name; pick by line
chicago-transit leave home                            # saved place: resolves pinned station, lines, and walk time
chicago-transit leave "Clark/Lake" --line brown --to kimball --walk 6
chicago-transit leave --from 41.881,-87.630 --line blue --to ohare
chicago-transit leave --from home --route 22 --to northbound  # bus timing using saved or nearby GTFS stops
chicago-transit leave --bus-stop 1850 --route 22 --walk 4
chicago-transit leave --metra "Union Station" --to Aurora --walk 12  # Metra departure timing (timetable, live with METRA_API_KEY)
chicago-transit positions --line red --line blue      # every train on those lines
chicago-transit follow 412                            # one train's upcoming stops
chicago-transit status                                # CTA's status line for each 'L' line
chicago-transit alerts --disruptions                  # active delays, suspensions and reroutes only
chicago-transit alerts --station "Washington/Wabash"  # alerts for a station (or --line, --bus-route, --elevators, --category)
chicago-transit places                                # list configured saved place aliases
chicago-transit stations library                      # search stations; --near LAT,LON or address; --loop
chicago-transit bus arrivals 1850 --route 22          # bus predictions at stop ids
chicago-transit bus vehicles 22 36                    # live buses on routes
chicago-transit bus stops 22 Northbound               # stop ids for a route and direction
chicago-transit sync --gtfs                           # download CTA GTFS (~50 MB): 'L' timetable and bus stop search
chicago-transit bus find "Michigan & Washington"      # bus stops by name, or --near
chicago-transit divvy "233 S Wacker Dr"               # Divvy near an address, saved place, station or LAT,LON
chicago-transit nearby 41.8789,-87.6359               # 'L', Metra, Divvy and bus stops around a point
chicago-transit ridership station "Clark/Lake"        # latest 30 published days; --monthly, --from, --to
chicago-transit ridership bus 22
chicago-transit metra dep "Union Station" --to Aurora # next Metra trains; timetable, live with METRA_API_KEY
chicago-transit metra dep Ogilvie --line UP-N         # filter by line (BNSF, UP-N, UP-NW, UP-W, MD-N, MD-W, ME, RI, SWS, NCS, HC)
chicago-transit metra dep Naperville --to inbound     # toward downtown (or outbound)
chicago-transit metra stations --near "Clark/Lake"    # Metra stations near a place, or by name/line
chicago-transit metra trains --line BNSF              # live Metra positions (needs METRA_API_KEY)
chicago-transit metra alerts --line ME                # Metra alerts (needs METRA_API_KEY)
```

Every command takes `--json` for full machine-readable output, or `--compact` for compact single-line JSON.

## Saved places (`config.toml`)

Define favorite aliases in `~/.config/chicago-transit/config.toml` (override with `CHICAGO_TRANSIT_CONFIG`, or
pass a JSON object via `CHICAGO_TRANSIT_PLACES` for hosted deployments):

```toml
[places.home]
address = "233 S Wacker Dr, Chicago, IL"
station = "40380"          # CTA map_id avoids ambiguous names like "Belmont" or "Western"
lines = ["Brown", "Orange"]
bus_stops = ["1850"]
bus_routes = ["22"]
metra_station = "CUS"      # optional: auto-included in `snapshot` and `leave --metra home`
metra_line = "BNSF"
metra_to = "Aurora"
accessible = false         # set true to keep station elevator alerts visible and default `trip` to ADA-accessible routes

[places.work]
lat = 41.8857
lon = -87.6309
station = "Clark/Lake"

[trips.commute]            # run with `chicago-transit trip commute`
from = "home"
to = "work"
arrive_by = "09:00"        # or depart_at; optional, like everything below
prefer = "earliest"        # earliest, fewest-transfers or least-walking
max_walk_minutes = 10
metra = false
accessible = false
```

`chicago-transit init` writes the basics for you. Options on the command line win over a saved trip's
settings, and `--reverse` ignores its saved time.

Saved aliases work everywhere a location or station is accepted (`snapshot`, `arrivals`, `nearby`,
`divvy`, `alerts --station`, etc.), and `commute_snapshot` defaults to `"home"` when configured.
Street addresses and Chicagoland venues (including Cook and Will counties) are geocoded via
OpenStreetMap Nominatim and cached locally for 30 days.

## MCP server

`chicago-transit mcp` runs an MCP server on stdio with 24 read-only tools. Tools return **compact JSON**
by default to save tokens; pass `verbose=true` to opt into the full payload.

| Tool | What it answers |
|---|---|
| `commute_snapshot` | One-call briefing: next 'L' trains, optional Metra, line status, active disruptions, nearby Divvy and bus |
| `saved_places` | Configured favorite place aliases (`home`, `work`, ...) |
| `loop_status` | What is happening in the Loop right now? |
| `when_to_leave` | When should I walk out the door for my next 'L' train, CTA bus, or Metra train? |
| `plan_trip` | How do I get from A to B by 'L'/Metra, now, at a later time or to arrive by one, and are elevators/stations open? |
| `train_arrivals` | When is the next train at a station or saved place? |
| `train_positions` | Where is every train (optionally near a place, or on the Loop)? |
| `follow_train` | Where is run 412 going and when does it get there? |
| `find_station` | Which station is "the library"? Ids, lines, platforms, accessibility |
| `line_status`, `service_alerts` | Is the Blue Line OK? Filter with `disruptions_only`, `min_severity`, `category` or `elevators` |
| `bus_arrivals`, `bus_vehicles`, `bus_route_info`, `find_bus_stops` | Buses |
| `nearby`, `divvy_near` | What is around an address, saved place, station or coordinate? Are there bikes? |
| `ridership_history` | How busy is a station or bus route, historically? |
| `history_summary`, `station_headways` | How did service actually run (needs the recorder) |
| `metra_departures` | When is the next Metra train from Union Station to Aurora? (timetable; live with `METRA_API_KEY`) |
| `find_metra_station` | Which Metra stations are near here, or on the UP-N? Stop ids, lines, fare zones |
| `metra_trains`, `metra_alerts` | Where are Metra trains right now, and what is disrupted? (needs `METRA_API_KEY`) |

The keys are optional: leave them out to use only the keyless features.

Claude Code:

```bash
claude mcp add chicago-transit \
  --env CTA_TRAIN_API_KEY=your-train-key --env CTA_BUS_API_KEY=your-bus-key \
  -- uvx --from git+https://github.com/vayllon301/chicago-transit-cli chicago-transit-cli mcp
```

Claude Desktop or any client with a JSON config:

```json
{
  "mcpServers": {
    "chicago-transit": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/vayllon301/chicago-transit-cli", "chicago-transit-cli", "mcp"],
      "env": { "CTA_TRAIN_API_KEY": "your-train-key", "CTA_BUS_API_KEY": "your-bus-key" }
    }
  }
}
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.chicago-transit]
command = "uvx"
args = ["--from", "git+https://github.com/vayllon301/chicago-transit-cli", "chicago-transit-cli", "mcp"]
env = { CTA_TRAIN_API_KEY = "your-train-key", CTA_BUS_API_KEY = "your-bus-key" }
```

## Reading the data correctly

- **Live vs scheduled.** Train Tracker mixes tracked trains with timetable entries. `live: false`
  means no train is being tracked yet for that slot; `schedule_fault: true` means its scheduled
  departure did not happen, so it may never run. Treat both as tentative.
- **Trip times.** Each train leg says where its time comes from: `live`, `timetable` or `estimated`
  (typical headways, when no timetable is synced). Trips starting more than 45 minutes from now never
  use live data. CTA republishes its timetable every few weeks; `doctor` says when yours has run out.
- **Accessibility** is three-way. `accessible: null` means no barrier is known but elevator status
  could not be confirmed (alerts unavailable, a later trip, or a Metra leg).
- **Minutes** follow CTA's advice: arrival time minus the time the prediction was made.
- **Positions** come from track circuits, not GPS, so they snap to the track. Buses report GPS.
- **The Loop.** Brown, Green, Orange, Pink and Purple trains use the elevated ring; Red and Blue
  cross downtown in subways. The Inner Loop track runs clockwise and the Outer Loop
  counterclockwise (from the platform directions in CTA's stop list). Per that list, Brown trains
  use the Outer Loop; Orange, Pink and Purple the Inner Loop; Green runs both ways along Lake
  Street and Wabash Avenue only.
  `loop_status` counts a train as on the Loop when its next stop is a Loop station.
- **Times** are ISO 8601 in America/Chicago.
- **Ridership** counts station entries (tap-ins) and is published with a lag of about two months.
- **Not available from CTA:** train crowding, an official CTA trip-planner API, or an archive of past arrivals.
  Bus Tracker v3 has a passenger-load field (`chicago-transit` passes it on when CTA fills it in), and `trip` / `plan_trip`
  computes rail itineraries locally from CTA 'L' topology, optional synced GTFS run times, Metra schedules and live arrivals.

## Try it on Glama

The [Glama listing](https://glama.ai/mcp/servers/vayllon301/chicago-transit-cli) shows the server's
tools and quality score, and lets you test it online with the MCP Inspector before installing.

[![chicago-transit-cli on Glama](https://glama.ai/mcp/servers/vayllon301/chicago-transit-cli/badges/score.svg)](https://glama.ai/mcp/servers/vayllon301/chicago-transit-cli)

## History recorder

```bash
chicago-transit record                       # polls all lines every 60 s into the data directory
chicago-transit history summary --since 24h  # trains in service, distinct runs, delay share, outages
chicago-transit history headways "Clark/Lake" --line brown --since 7d
```

One request covers all eight lines, so 60-second polling uses about 1,440 of a key's 100,000
daily requests. Headways come from the moment a train's next stop changes, so they are accurate
to about half the poll interval; gaps that span a recording outage are skipped.

To keep it running on Linux, a systemd user service works:

```ini
# ~/.config/systemd/user/chicago-transit-record.service
[Unit]
Description=chicago-transit train position recorder

[Service]
EnvironmentFile=%h/.config/chicago-transit/env
ExecStart=%h/.local/bin/chicago-transit record --quiet
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

Data lives in `$CHICAGO_TRANSIT_HOME`, else `$XDG_DATA_HOME/chicago-transit` or `~/.local/share/chicago-transit`
(`%LOCALAPPDATA%\chicago-transit` on Windows).

## Data sources

See [docs/DATA_SOURCES.md](docs/DATA_SOURCES.md) for every endpoint, its key, limits and quirks.
This project is not affiliated with the CTA, Metra, Divvy, Lyft or the City of Chicago. Use of CTA data
is subject to the [CTA developer terms](https://www.transitchicago.com/developers/terms/); Metra
realtime data to the license you accept when requesting a key at https://metra.com/developers.

## Development

```bash
uv sync
uv run pytest
```

Tests run offline against recorded-format fixtures. MIT licensed.
