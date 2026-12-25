# Data sources

Every source chicago-transit uses, what it needs and what to watch for. All checked 2026-11-30 against
the live endpoint unless marked otherwise.

| Source | Endpoint | Key | Cache in chicago-transit |
|---|---|---|---|
| CTA Train Tracker | `https://lapi.transitchicago.com/api/1.0/{ttarrivals,ttpositions,ttfollow}.aspx` | `CTA_TRAIN_API_KEY` | 15 s |
| CTA Bus Tracker v3 | `https://www.ctabustracker.com/bustime/api/v3/{getpredictions,getvehicles,getroutes,getdirections,getstops}` | `CTA_BUS_API_KEY` | 15 s live, 6 h static |
| CTA Customer Alerts | `https://www.transitchicago.com/api/1.0/{alerts,routes}.aspx` | none | 60 s |
| CTA static GTFS | `https://www.transitchicago.com/downloads/sch_data/google_transit.zip` (~51 MB) | none | on `sync --gtfs` (`stops.txt` + derived `rail_times.json` and `rail_timetable.sqlite`) |
| 'L' stop list | Data Portal `8pix-ypme` | none | bundled snapshot; `sync` refreshes |
| 'L' daily entries | Data Portal `5neh-572f` | none | 1 h |
| 'L' monthly averages | Data Portal `t2rn-p8d7` | none | 1 h |
| Bus daily boardings | Data Portal `jyb9-n7fm` | none | 1 h |
| Divvy GBFS 2.3 | `https://gbfs.lyft.com/gbfs/2.3/chi/en/{station_information,station_status}.json` | none | 1 h info, 30 s status |
| OpenStreetMap Nominatim | `https://nominatim.openstreetmap.org/search` | none | 30 d disk cache (`geocode_cache.json`) |
| Metra static GTFS | `https://schedules.metrarail.com/gtfs/schedule.zip` (~400 KB) | none | on first use, refreshed daily |
| Metra GTFS-Realtime | `https://gtfspublic.metrarr.com/gtfs/public/{tripupdates,positions,alerts}` | `METRA_API_KEY` (bearer; browser User-Agent required) | 30 s |

No endpoint above redirects (checked 2026-11-30, keyed endpoints without a key). chicago-transit refuses
redirects on requests that carry a key, since the key would travel with them, and stops reading at
32 MB per JSON response, 256 MB for the GTFS zip and 64 MB for its `stops.txt`.

## CTA static GTFS

Synced and queried live 2026-12-16 (feed dated 2026-11-10).

- 9,894 'L' trips and 269,354 'L' stop times out of a 195 MB `stop_times.txt`; chicago-transit streams
  the file and keeps only those, about 17 MB of SQLite. On 2026-12-25 the zip was 100 MB and
  `stop_times.txt` 368 MB (5.9 million rows).
- Its calendar ran 2026-10-29 to 2026-12-31, with holidays in `calendar_dates.txt` (no weekday service on
  12-25). Past the last date chicago-transit goes back to estimates and asks for a new sync.
- Times run past 24:00 for trips after midnight. Rail stop ids (3xxxx) match Train Tracker's.
- Brown, Orange, Pink and Purple Express trains are one trip out and back through the Loop, so a station
  can appear twice in a trip, and a train can reach a station the long way round.
- `stop_headsign` gives the destination shown on the train at each stop and switches from "Loop" to
  the terminal partway round. Trips skip State/Lake while it is closed.

## CTA Train Tracker

Docs: <https://www.transitchicago.com/developers/ttdocs/>. Exercised live 2026-11-30 at 02:47
Chicago time (arrivals, positions, follow, a 3-poll recording, MCP over stdio): raw responses
matched the documented shape and the test fixtures.

- 100,000 requests per key per day; DoS protection may time out a single IP that floods it.
- JSON values are all strings. Timestamps are Chicago local time without an offset
  (`2015-04-30T20:23:53` in JSON, `20150430 20:23:53` in XML).
- XML-to-JSON quirk: a list with one item comes back as an object (`eta`, `route`, `train`).
- `ttarrivals`: `mapid` (4xxxx parent station) or `stpid` (3xxxx platform), optional `rt`, `max`.
  At most 4 mapids/stpids/rts per call.
- `ttpositions`: `rt` takes up to 8 lines, so one call covers the system. Route names are
  lowercase (`red, blue, brn, g, org, p, pink, y`). Lat/lon/heading are empty for trains that
  have not left their terminal. A line with no trains in service has no `train` key at all.
- `ttfollow`: `runnumber`; `rt` reads "Red Line" here, unlike the other calls.
- Flags: `isApp` approaching/due, `isSch` schedule-based (not tracked), `isFlt` schedule fault
  (the scheduled departure did not happen), `isDly` delayed (not moving between track circuits).
- `trDr` 1/5 meanings are per line (Appendix C); chicago-transit maps them to text like "Kimball-bound".
- Minutes: CTA recommends `arrT - prdt`, not `arrT - now`.
- Error codes: 101 invalid key, 102 daily limit, 501 unknown run (follow).
- `destNm` changes inside the Loop: an Orange train reads "Loop" until it enters the Loop,
  then "Midway".

## CTA Bus Tracker v3

Docs: v3.0 guide rev. 2025-04-21 linked from <https://www.transitchicago.com/developers/bustracker/>.
Exercised live 2026-11-30 at 03:48 Chicago time (routes, directions, stops, predictions, vehicles,
rejected key, MCP over stdio): the fields chicago-transit reads matched the fixtures built from the
guide's examples, except `spd` below. Tests still run on those fixtures.

- 100,000 requests per key per day by default.
- `format=json`, `tmres=s` for second resolution. Up to 10 stop ids, vehicle ids or routes per call.
- Errors arrive as `bustime-response.error[]` with `msg`. "No arrival times", "No service
  scheduled" and "No data found for parameter" mean "nothing to show", not failure.
- `getdirections` returns `[{id, name}]` in v3 (v2 returned `[{dir}]`); chicago-transit reads both.
- `psgld` (passenger load: FULL, HALF_EMPTY, EMPTY, N/A) is documented. In the live check it was
  `N/A` on all 8 vehicles and empty on the prediction; whether CTA fills it at other hours is
  unverified.
- Live `getvehicles` rows had no `spd`, so `speed_mph` was null.
- `getstops` answers an unknown route or direction with "No data found for parameter";
  chicago-transit returns an empty list without a note, and `getdirections` for an unknown route also
  comes back empty.
- `dyn` on predictions (guide p.47): 1 and 18 canceled, 4 drop-off only, 16 and 17 must not be
  shown. chicago-transit marks `canceled` / `drop_off_only` and drops 16/17.
- Some APIs echo request parameters in error text; chicago-transit replaces the key with `***` in any
  upstream message before returning it.

## CTA Customer Alerts

Docs: <https://www.transitchicago.com/developers/alerts/>. No key.

- `ImpactedService.Service` is an object or a list. `ServiceType` R = rail line, T = rail
  station (map id), B = bus route.
- Purple Line Express alerts use route id `Pexp`.
- Some station-specific alerts list only lines, not the station (the State/Lake closure from
  2026-01-05 lists five lines and no station). `loop_status` also matches station names in the
  headline, only for stations on a line the alert covers.
- Elevator outages are manual entries with Impact "Elevator Status"; no entry means "assumed working".
- `ttim=1` marks events that make Train Tracker less reliable.

## Data Portal (Socrata)

- 'L' stop list `8pix-ypme`: one row per platform; `map_id` is the parent station. Line columns
  are `red, blue, g, brn, p, y, pnk, o` (the `pexp` column is gone from the current version).
  Inner/Outer Loop platforms are named "(Inner Loop)" / "(Outer Loop)"; their `direction_id`
  shows the Inner Loop runs clockwise.
- Ridership lags about two months (latest day on 2026-11-30 was 2026-09-30). `daytype` W =
  weekday, A = Saturday, U = Sunday/holiday. The monthly dataset spells the name column `stationame`.
- State/Lake (40260) shows zero entries while it is closed.

## Divvy GBFS

- Feed index: <https://gbfs.lyft.com/gbfs/2.3/chi/gbfs.json> (`gbfs.divvybikes.com` redirects to the
  1.1 feeds). `num_bikes_available` excludes scooters and includes e-bikes, so classic bikes =
  `num_bikes_available - num_ebikes_available`.

## OpenStreetMap Nominatim (address lookup)

Docs: <https://nominatim.org/release-docs/latest/api/Search/> and
<https://operations.osmfoundation.org/policies/nominatim/> (read from docs 2026-12-02; not exercised
live in automated tests).

- No API key. Requests carry a project `User-Agent` (`chicago-transit/<version> (+https://github.com/vayllon301/chicago-transit-cli)`).
- Bounded to Chicagoland + Will County (`viewbox=-88.6,42.5,-87.4,41.2`, `bounded=1`, `countrycodes=us`)
  so street addresses and suburban venues (e.g. Joliet / Will County) resolve without matching
  streets in other states.
- Live requests are rate-limited to at most 1 request per second and cached on disk in
  `data_dir()/geocode_cache.json` with a 30-day TTL.

## Metra

Checked 2026-12-04.

- Static GTFS: `schedules.metrarail.com/gtfs/schedule.zip` answers 200 without a key and does not
  redirect. `published.txt` beside it gives the publish time (2026-11-14 at the check). 11 routes
  (`BNSF`, `HC`, `MD-N`, `MD-W`, `ME`, `NCS`, `RI`, `SWS`, `UP-N`, `UP-NW`, `UP-W`), 241 stops,
  3,371 trips, about 63,000 stop times. chicago-transit keeps routes, stops, trips, stop_times,
  calendar and calendar_dates and drops the rest (shapes, fares).
- The CSV has a space after every comma (`BNSF, A1, BNSF_BN1200_V4_A`): read it with
  `skipinitialspace` and strip values.
- Stop ids are words (`CUS` Union Station, `OTC` Ogilvie, `LSS` LaSalle, `MILLENNIUM`,
  `BNWESTERN`, `WESTERNAVE`). Trip ids read `BNSF_BN1200_V4_A`; the digits are the public train
  number (1200). `direction_id` 1 is inbound to downtown on every trip ending at a downtown
  terminal. Times run past 24:00 for trains after midnight. `pickup_type`/`drop_off_type` 3 marks a
  flag stop.
- Several stations share a name across systems and lines: "Western" matches `BNWESTERN` (BNSF),
  `WESTERNAVE` (MD-N, MD-W, NCS) and Western Springs; the CTA also has 'L' stations called Western.
  Metra stations are matched separately from 'L' stations.
- Realtime: `gtfspublic.metrarr.com/gtfs/public/{tripupdates,positions,alerts}`. Exercised live
  2026-12-09 with a real key: protobuf GTFS-Realtime, and both `Authorization: Bearer <key>` and an
  `api_token` query parameter are accepted. chicago-transit sends the header so the key never sits
  in a URL. Live trip ids (`UP-W_UW28_V2_A`) match static `trips.txt`.
- The realtime host sits behind an Azure Application Gateway that filters on User-Agent
  (2026-12-09, with a valid key): curl's default, `python-httpx/0.28`, our project UA,
  `Mozilla/5.0`, `Mozilla/5.0 (X11; Linux x86_64)` and the same plus `AppleWebKit/537.36 (KHTML,
  like Gecko)` all got 403; the same ending in `Chrome/140.0 Safari/537.36` got 200, including with
  the project name inside the parentheses. A 403 therefore does not by itself mean the key is
  wrong. `metra.RT_USER_AGENT` is that Chrome-shaped string naming this project.
- Positions: the feed lists idle equipment too. On 2026-12-09, 51 of 198 vehicles had a trip
  (with `vehicle.label` = train number); the rest have only a vehicle id and a position.
  `metra.trains` skips vehicles without a trip.
- Metra: a trip that should be running but has no trip update is on schedule. Clients poll no more
  often than every 30 s.
- Key and license: request at https://metra.com/developers (metra.com pages return 403 to
  scripted clients; open them in a browser).

## Not available

- Train crowding, a trip planner, and any archive of past arrivals or positions (hence `record`).
