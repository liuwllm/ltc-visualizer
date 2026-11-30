# ltc-visualizer

Collects London Transit Commission GTFS-realtime data into MongoDB for a
dashboard (speed, schedule deviation, active vehicles, bunching,
on-time/early/late %).

## Run

```bash
docker compose up -d            # MongoDB on 127.0.0.1:27017 (no auth, localhost only) + poller
                                # + backend (Express) on 127.0.0.1:3000; GET /health pings Mongo
                                # + Polaris dashboard (Next.js) on http://localhost:3001
docker compose up -d --build    # rebuild after code changes
docker compose logs -f poller   # follow poller logs
docker compose down             # stop (Mongo data is kept in the volume)
```

## Fake data for local testing

`collector/seed_fake_data.py` fills a separate database (`ltc_dev` by
default) with a simulated day of LTC-like data, ending now. Routes follow the
real shapes of LTC's 12 busiest routes (main variant in each direction, from
LTC's static GTFS zip, downloaded like the poller does; `--gtfs-zip PATH` uses
a saved copy), so they run along London's actual streets. Stops, schedules
and buses are fake: ~145 buses at peak, with realistic delays (on average ~5
min late, ~35% over 5 min late, a few % early), bunching, buses waiting at
terminals, and the quirks of LTC's feeds (missing delays, sparse
`direction_id`, whole-mph speeds, stop sequences that run ahead). It publishes
fake GTFS-realtime feeds and stores them through the poller's own code, plus a
matching fake static GTFS, so the documents match what the poller writes.

```bash
docker compose build poller                                       # picks up the script
docker compose run --rm poller python seed_fake_data.py --reset   # ~2 min, ~250 MB per day
MONGO_DB=ltc_dev docker compose up -d backend                     # point the backend at it
```

Options: `--days` (default 1), `--routes`, `--gtfs-zip`, `--seed` (default 42, same data
each time for the same GTFS zip), `--db`, `--reset` (start over), and
`--trip-updates-interval` / `--vehicle-positions-interval`. It refuses a
database that has realtime data it didn't create, so it won't write into the
real `ltc` database. Don't run the poller against the seeded database: it
would mix real LTC data in.

## What gets stored

Each realtime feed has its own collection, with **one document per vehicle
per feed version**. Fields used for queries are plain BSON with descriptive
names, and each document also keeps that vehicle's **untrimmed protobuf
message** in case a field that isn't broken out yet is needed later.
`collector/db.py` documents the full schema.

| collection | one document per | key fields | raw protobuf |
|------------|------------------|------------|--------------|
| `ltc.trip_updates` | bus, for the trip it's on | `feedTimestamp`, `vehicleId`, `tripId`, `routeNumber`, `startDate`, `directionId`, `shapeId`, `nextStop`, `delaySeconds`, `stopTimeUpdates` (every stop LTC listed) | `rawTripUpdate` (`TripUpdate`) |
| `ltc.vehicle_observations` | vehicle with a position | `feedTimestamp`, `positionTimestamp`, `vehicleId`, `tripId`, `routeNumber`, `location` (GeoJSON point), `bearing`, `speedMetersPerSecond`, `currentStopSequence`/`currentStopId`/`currentStatus`, occupancy | `rawVehiclePosition` (`VehiclePosition`) |

Documents are kept indefinitely: there is no TTL index (the poller and the
migration drop the one earlier versions created). Both collections have an
index on `feedTimestamp`, a unique index on
`{vehicleId, feedTimestamp}` (a feed version is never stored twice), and
indexes on `{routeNumber, feedTimestamp}` and `{startDate, tripId,
feedTimestamp}`. Unknown values are `null`, never 0.

Notes for building metrics:

- **Delays.** `delaySeconds` is LTC's `delay`, or `time - scheduledTime` when
  LTC omits it (~12% of stops; the two always agree when both are present).
  The top-level `delaySeconds` is the next stop's **departure** delay, else
  arrival: at timing points a bus can arrive late but leave on schedule.
- **`stopTimeUpdates` lists the stops still ahead, not the trip so far.** LTC
  usually drops stops once they're passed, and stops are ~50 s apart, so a bus
  often passes several between polls. Work out when buses reached each stop
  across polls (e.g. positions projected onto the shape), not from one
  document.
- **Only each bus's current trip is kept.** A bus usually also has its next
  trip in the feed; that trip hasn't started and only holds predictions.
- **Direction and shape come from the static GTFS** (`gtfsVersion` says which
  version matched): LTC's realtime feed only has `direction_id` for about a
  third of trips. Until a static version covering the trip's `startDate` is
  imported, the realtime values are kept and `gtfsVersion` is `null`.
- **`trip_updates` includes buses waiting to start a trip** (e.g. at a
  terminal), not just buses mid-route. Exclude them for bunching with
  `static_gtfs.is_before_first_stop(trip, nextStop.stopSequence)`.
- **`speedMetersPerSecond` is coarse**: LTC sends whole mph, for about half
  the vehicles. Speeds from consecutive positions are more accurate.
- **The next stop comes from TripUpdates' own predictions**, not
  VehiclePositions' `currentStopSequence`, which LTC often reports several
  stops ahead of the bus when it doesn't also send `currentStatus`.

**Storage:** a midday sample gives ~8 KB of BSON per `trip_updates` document
(mostly `stopTimeUpdates`) and ~0.5 KB per `vehicle_observations` document,
before Mongo's zstd compression (~5x). Projected over 35 days with midday
numbers of buses all day, that's roughly **11 GB for `trip_updates` and
1.4 GB for `vehicle_observations`**, plus indexes; fewer buses run at night,
so expect less. Nothing expires, so storage keeps growing: the poller logs the
measured growth rate, and how long until `STORAGE_BUDGET_GB` is used up,
every hour.

**Older data:** the earlier format (one document per feed version, trimmed
protobuf in `tu` / `vp`, in `ltc.snapshots` and `ltc.vehicle_positions`) is
no longer written. Those collections expire through their own TTL index;
decode them with `db.decode_snapshot(snapshot)`. To convert them into the new
collections (safe to rerun; `--dry-run` only counts):

```bash
docker compose run --rm poller python migrate_snapshots.py
```

Converted documents have `migratedFrom: "snapshots"` and less detail: only the
next stop's arrival, no `scheduledTime`, and old placeholder `0` delays become
`null`. `collector/migrate_snapshots.py` lists every difference.

## Backend metrics

`GET /metrics/<metric>` covers all routes; `GET /metrics/<metric>/<route>`
covers one route (`2` and `02` both match); `GET /metrics/<metric>/routes`
returns every route. By default the metrics come from the latest poll. Add
`?from=<ISO date>&to=<ISO date>` to pool every poll in that range.

`backend/metrics.js` reads `trip_updates` (delays) and `vehicle_observations`
(speed, positions). Speed, deviation and on-time are Mongo aggregations;
bunching compares positions, so it runs in the backend. Older data shows up
once converted with `migrate_snapshots.py`. Its missing delays were stored as
0 and are now treated as unknown, so the same period reads later than it did
before (e.g. 303 s instead of 261 s average delay, 34% instead of 29% late).

| metric | returns |
|--------|---------|
| `speed` | `avgSpeedKmh` over buses on a trip that report a speed (~half of them) |
| `deviation` | `avgDelaySec` (+ = late) and `avgAbsDelaySec`; departure delay, falling back to arrival; unknown delays skipped |
| `punctuality` | `earlyPct` / `onTimePct` / `latePct`; on time = 1 min early to 5 min late |
| `vehicles` | `active` and `bunched`, averaged per TripUpdates poll (polls without a route's buses count as 0). Bunched = within 250 m (straight line) of another bus on the same route and direction, both past their first stop; positions come from the nearest VehiclePositions poll within 2 min |

### Live stop arrivals

`GET /stops?q=<text>` searches stops by name, stop code or id (best matches
first, up to 20). `GET /stops/<stopId>` returns the stop, every route serving
it, and the buses due there in the next 90 minutes, soonest first: predicted
and scheduled time, `delaySeconds` (+ = late) and `status`
(`early` = over 1 min early, `on-time` = within 1 min, `late` = over 1 min
late, `very-late` = over 5 min late, or `unknown`; stricter than the
`punctuality` metric's 1 min early to 5 min late).

These come straight from LTC's live TripUpdates feed, not Mongo: the poller
only stores each bus's current trip, while the feed also predicts the trips
buses run next. `backend/live.js` fetches the feed every
`LIVE_FEED_POLL_INTERVAL_S` (default 30, LTC publishes every 30 s) with
`If-None-Match`, decodes each new version once into stop id -> visits, and
answers requests from memory. Delays at stops a bus hasn't reached are LTC's
predictions, not observed arrivals. Responses include `feedTimestamp` and the
last `error`, so a stale feed is visible. The map page's **Real-time** view (`/map`, the default, or `/map?view=live`;
`/map?view=historical` is the route delay map) uses
these through the frontend's `/api/stops` route handlers (the browser can't
reach the backend) and refreshes every 10 s. Above the arrivals, the panel shows the stop's
deviation: the average delay of the next incoming bus on each route (and how
many are early / on time / late), for all routes and for the routes ticked in
the list. These are live predictions, not a track record.

Stop names and the routes serving each stop come from the static GTFS
(`gtfs_stops.route_ids`, built from `stop_times.txt`). Versions imported
before that field existed are filled in by the poller's next static GTFS
check.

Bunching uses `directionId` (from the static GTFS, else realtime) and each
trip's first stop from the static GTFS version it matched (`gtfsVersion`).

## Polling and retries

- **Each feed is polled independently**: TripUpdates, VehiclePositions and
  the static GTFS each run in their own thread with their own schedule, HTTP
  session, de-duplication and backoff. A slow or failing feed doesn't delay or
  stop the others.
- TripUpdates uses the latest VehiclePositions trip assignments to pick each
  bus's current trip, if they're under `max(120 s, 2 × the VehiclePositions
  interval)` old; otherwise it picks from its own data. It never waits for
  VehiclePositions.
- Each request sends `If-None-Match`, so an unchanged feed (`304`) is
  skipped, and a version whose feed timestamp is already stored is skipped
  too. One request per feed at a time; no catch-up bursts after a delay.
- LTC currently publishes both realtime feeds every 30 s, so polling faster
  than that only produces `304`s.
- **LTC request failures** (rate limiting, 5xx, timeouts, network) back off
  exponentially per feed: that feed's interval, then doubling up to 10
  minutes. A `Retry-After` header is honoured (up to 1 hour). The normal
  interval resumes after the next successful poll.
- **MongoDB** is retried with backoff (1 s up to 60 s) at startup; after that,
  a failed insert is retried on the next poll.

## Static GTFS

The poller also checks LTC's static GTFS zip once a day (an hour after a
failed check), with `If-None-Match` / `If-Modified-Since` so an unchanged file
isn't downloaded. It's stored in the same database (`collector/static_gtfs.py`
documents the collections):

- **Versions are identified by their contents**: a hash of every file in the
  zip, not `feed_version` or the ETag. Any changed file is a new version; a
  re-uploaded identical zip isn't.
- **Each version is kept** (its original zip, plus trips, shapes, stops with
  the routes serving them, and routes for lookups) indefinitely, like the realtime data, so every stored
  document can still be matched to the static data in effect at the time.
- **Pick the version by the trip's service date**, not "latest": LTC
  publishes versions a few days before they take effect.

Lookups (each takes the Mongo `Database`):

| function | returns |
|----------|---------|
| `resolve_trips(database, service_date, trip_ids)` | static info for realtime trips (direction, shape, block, first/last stop sequence, `version`), using the version in effect on `service_date` (the TripUpdates `start_date`) |
| `is_before_first_stop(trip, stop_sequence)` | whether a bus hasn't started its trip yet |
| `version_for_date` / `versions_for_date` / `latest_version` | version ids / records |
| `get_trips` / `get_shapes` / `get_stops` / `get_routes(database, version, ids=None)` | id -> record for one version; shapes include cumulative `dist_m` along the route |
| `read_table(database, version, "stop_times.txt")` | rows of any file in that version's zip |

## Configuration (env vars)

| var | default |
|-----|---------|
| `MONGO_URI` | `mongodb://mongo:27017` (set in `docker-compose.yml`) |
| `MONGO_DB` | `ltc` (also passed to the poller and backend by `docker-compose.yml`; `ltc_dev` for seeded fake data) |
| `TRIP_UPDATES_COLLECTION` | `trip_updates` |
| `VEHICLE_POSITIONS_COLLECTION` | `vehicle_observations` |
| `TRIP_UPDATES_POLL_INTERVAL_S` | `POLL_INTERVAL_S`, which defaults to `60` |
| `VEHICLE_POSITIONS_POLL_INTERVAL_S` | `30` (LTC publishes every 30 s; denser tracks for stop arrival times) |
| `STORAGE_BUDGET_GB` | `12`, used only for the hourly storage log (days until the budget is used up) |
| `STORE_VEHICLE_POSITIONS` | `1` |
| `LIVE_FEED_POLL_INTERVAL_S` | `30` (backend: how often the live stop arrivals re-fetch TripUpdates) |
| `STATIC_GTFS_URL` | `https://www.londontransit.ca/gtfsfeed/google_transit.zip` |
