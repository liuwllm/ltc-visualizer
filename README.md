# ltc-visualizer

Collects London Transit Commission GTFS-realtime data into MongoDB for a
dashboard (speed, schedule deviation, active vehicles, bunching,
on-time/early/late %), and archives every raw feed version byte for byte
(VM -> laptop -> external drive; see [Raw archive](#raw-archive)).

## Run

```bash
docker compose up -d            # MongoDB on 127.0.0.1:27017 (no auth, localhost only)
                                # + fetcher (saves raw feeds to ./data/raw) + poller (stores them in Mongo)
                                # + backend (Express) on 127.0.0.1:3000; GET /health pings Mongo
                                # + Polaris dashboard (Next.js) on http://localhost:3001
docker compose up -d --build    # rebuild after code changes
docker compose logs -f poller   # follow poller logs (fetcher: docker compose logs -f fetcher)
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
names. The untrimmed feeds aren't in Mongo: every version is kept as a raw
`.pb` file instead (see [Raw archive](#raw-archive)). `collector/db.py`
documents the full schema.

| collection | one document per | key fields |
|------------|------------------|------------|
| `ltc.trip_updates` | bus, for the trip it's on | `feedTimestamp`, `vehicleId`, `tripId`, `routeNumber`, `startDate`, `directionId`, `shapeId`, `nextStop`, `delaySeconds`, `stopTimeUpdates` (every stop LTC listed) |
| `ltc.vehicle_observations` | vehicle with a position | `feedTimestamp`, `positionTimestamp`, `vehicleId`, `tripId`, `routeNumber`, `location` (GeoJSON point), `bearing`, `speedMetersPerSecond`, `currentStopSequence`/`currentStopId`/`currentStatus`, occupancy |

Documents written before the raw archive (with `rawTripUpdate` /
`rawVehiclePosition` bytes) are in `trip_updates_legacy` /
`vehicle_observations_legacy` once `archive/vm/convert-legacy.sh` has run.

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

**Storage:** a midday sample gave ~8 KB of BSON per `trip_updates` document
(mostly `stopTimeUpdates`) and ~0.5 KB per `vehicle_observations` document,
before Mongo's zstd compression (~5x). That was measured while documents
still held the raw protobuf, so documents are smaller now. Projected over 35 days with midday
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

`GET /live/stops` returns every stop as GeoJSON with that same all-routes
deviation (`avgDelaySec`, `absDelaySec`, `level`, `buses`; null without a bus
due). The real-time map draws each stop as a clickable dot (click opens the
stop panel) and, with **Delay circles** on, a circle per stop whose area is
proportional to the size of its average delay, coloured by level: amber early,
green on time, orange late, red very late. It refreshes every 30 s.

Stop names and the routes serving each stop come from the static GTFS
(`gtfs_stops.route_ids`, built from `stop_times.txt`). Versions imported
before that field existed are filled in by the poller's next static GTFS
check.

Bunching uses `directionId` (from the static GTFS, else realtime) and each
trip's first stop from the static GTFS version it matched (`gtfsVersion`).

## Polling and retries

The **fetcher** (`collector/fetcher.py`) is the only thing that downloads the
realtime feeds for storage (the backend's live stop arrivals fetch
TripUpdates separately). The **poller** (`collector/poller.py`) reads the
fetcher's files and never requests the feeds.

- **Each feed is fetched independently**, in its own thread: TripUpdates every
  60 s and VehiclePositions every 30 s, **aligned to the clock** (the next
  multiple of the interval in UTC, so both feeds share timestamps at
  :00). The HTTP timeout is 20 s, so fetches of a feed never overlap. LTC
  serves the feeds over http only (https connections fail).
- Each request sends `If-None-Match`: an unchanged feed (`304`) writes no
  file. A `200` with a non-empty body is saved exactly as received; anything
  else is logged and writes no file.
- **LTC request failures** (rate limiting, 5xx, timeouts, network) back off
  exponentially per feed: that feed's interval, then doubling up to 10
  minutes. A `Retry-After` header is honoured (up to 1 hour). Fetching then
  resumes on the next aligned mark.
- **The poller** looks for new files every 5 s and handles each feed's files
  strictly oldest first. Its watermark is the newest stored `feedTimestamp`:
  on startup it resumes with files polled after that minus
  `WATERMARK_MARGIN_S` (120 s). Versions already stored are skipped.
- **Pairing:** a TripUpdates file uses the trip assignments from the newest
  VehiclePositions file polled at or before it and at most `max(120 s, 2 ×
  the VehiclePositions interval)` older; otherwise it picks trips from its own
  data. A TripUpdates file waits until VehiclePositions processing has
  passed its poll time (or 120 s after it), so catching up after downtime
  gives the same result as live processing.
- A file that can't be parsed is logged, added to `data/state/failed.log`,
  and skipped; the raw file is kept.
- **MongoDB** is retried with backoff (1 s up to 60 s) at startup; after that,
  a failed insert retries the same file (5 s doubling to 60 s), and nothing
  later is stored first.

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
| `TRIP_UPDATES_POLL_INTERVAL_S` | `POLL_INTERVAL_S`, which defaults to `60` (fetcher) |
| `VEHICLE_POSITIONS_POLL_INTERVAL_S` | `30` (fetcher; LTC publishes every 30 s; denser tracks for stop arrival times) |
| `TRIP_UPDATES_URL` / `VEHICLE_POSITIONS_URL` | LTC's `http://gtfs.ltconline.ca/...` `.pb` feeds (fetcher; the backend uses `TRIP_UPDATES_URL` too) |
| `HTTP_TIMEOUT_S` | `20` (fetcher) |
| `DISK_WARN_FREE_GB` | `5` (fetcher: loud warning when less is free under `data/raw`) |
| `RAW_DIR` / `RECONSTRUCTED_DIR` | `/data/raw` / `/data/reconstructed` (inside the containers; `./data/...` on the host) |
| `RAW_DIR` (backend) | `/data/local` (this repo's `./data`): `:`-separated folders holding `raw/` and `reconstructed/`, read by the raw data viewer (`/raw`); paths under `/mnt` are the host's |
| `SCAN_INTERVAL_S` | `5` (poller: how often it looks for new files) |
| `WATERMARK_MARGIN_S` | `120` (poller, and the laptop's `pull.sh`) |
| `STORAGE_BUDGET_GB` | `12`, used only for the hourly storage log (days until the budget is used up) |
| `STORE_VEHICLE_POSITIONS` | `1` |
| `LIVE_FEED_POLL_INTERVAL_S` | `30` (backend: how often the live stop arrivals re-fetch TripUpdates) |
| `STATIC_GTFS_URL` | `https://www.londontransit.ca/gtfsfeed/google_transit.zip` |

## Raw archive

Every feed version is kept as LTC sent it, byte for byte (never trimmed,
re-encoded or compressed), on its way from the VM to the laptop to an
external drive:

```
VM (Docker)                       laptop (WSL, Task Scheduler)        external drive
fetcher -> data/raw/*.pb  ──pull.sh 15:00──>  LOCAL_ROOT/store  ──move.sh 20:00──>  E:\ltc-archive
              └─ poller -> MongoDB (watermark decides what pull.sh may delete on the VM)
```

### Files

`data/raw/YYYY/MM/DD/YYYYMMDDTHHMMSSZ_<feed>.pb`, `<feed>` = `trip_updates`
or `vehicle_positions`, timestamped with the UTC poll time (names sort
chronologically and are valid on NTFS/exFAT). Each file is written as
`<name>.tmp` in the same folder, fsynced, then renamed, so a file only
appears under its final name once it's complete; everything reading these
folders ignores `*.tmp`. The poller mounts `data/raw` read-only. `data/` is
excluded from git and from Docker build contexts.

`data/reconstructed/` (same layout, timestamped by feed timestamp) holds
files rebuilt from the bytes older documents kept in Mongo. They're partial:
only each bus's current trip was kept, and documents converted from the old
`snapshots` collection hold trimmed messages. They're never in `data/raw`, so
the poller never reads them.

### Switching an existing install over (one-off, on the VM)

```bash
docker compose exec mongo mongodump --archive=/data/db/backup.archive   # back up first
archive/vm/convert-legacy.sh --dry-run   # only counts
archive/vm/convert-legacy.sh
```

It starts the fetcher, stops the poller, renames `trip_updates` /
`vehicle_observations` to `*_legacy` and recreates them empty (so the backend
needs no changes), starts everything, then rebuilds `.pb` files from the
legacy documents into `data/reconstructed` and copies their other fields into
the live collections (`collector/convert_legacy.py`). Historical pages show
partial history until it finishes. Safe to rerun. Drop the `_legacy`
collections yourself once satisfied.

### Laptop scripts (`archive/laptop/`)

Bash scripts in WSL, started by Windows Task Scheduler (WSL doesn't need to
be open). Settings live in `config.local.sh` (copy
`config.local.sh.example`; see `config.sh` for all of them). Logs:
`~/.local/state/ltc-archive/logs/` (per-file details of each pull in
`logs/runs/`).

- **`pull.sh`** (daily 15:00): lists every completed `.pb` file on the VM's
  `data/raw` and `data/reconstructed`, checks there's room for it plus
  `PULL_MARGIN_BYTES` (1 GB) locally, downloads to `LOCAL_ROOT/staging`,
  verifies each file by sha256 against the VM's copy and moves it into
  `LOCAL_ROOT/store`. It then deletes on the VM, by exact name, only files
  that are verified and, for `data/raw`, polled at or before the newest
  stored `feedTimestamp` of that feed minus `WATERMARK_MARGIN_S`. If Mongo
  can't be read, no raw files are deleted. Files left behind are checked
  again next run. Low on space: nothing is copied, a Windows message box says
  how much is needed and free, and `logs/alerts/low-storage.txt` is written.
- **`move.sh`** (daily 20:00): copies every file in `LOCAL_ROOT/store` to
  `EXTERNAL_DRIVE_LETTER:\EXTERNAL_DEST_DIR` (keeping date folders), verifies
  each copy by sha256, then deletes the local original. A file that fails
  verification is kept. If the drive isn't plugged in, it logs that and exits
  0; one plugged in after WSL started is mounted with `sudo -n mount -t
  drvfs` (allowed by `setup-sudoers.sh`).
- Both share one `flock` lock: a pull exits if the lock is held; a move waits
  up to `MOVE_LOCK_WAIT` (1 h) for a running pull.
- Exit status: `0` done or nothing to do, `1` error, `3` skipped for lack of
  space. It shows as the task's "Last Run Result".
- Keep `LOCAL_ROOT` on a Windows drive (`/mnt/<x>/...`) if you can: files
  deleted inside the WSL filesystem don't give space back to Windows unless
  the WSL disk is in sparse mode (`wsl --manage Ubuntu --set-sparse true`).

**Task Scheduler settings** (`register-tasks.ps1`): tasks `\LTC archive\LTC
pull` and `LTC move`, run only while you're logged on, run as soon as
possible after a missed start, allowed on battery (not stopped when switching
to battery), no second instance, time limits 4 h 30 min (pull, so it ends
before the move) and 6 h (move), wake-to-run off unless `-WakeToRun`. They
run `conhost.exe --headless wsl.exe -d Ubuntu -u liuwllm --exec bash
<script>`, so no window opens.

**SSH:** the scripts use a dedicated key without a passphrase
(`~/.ssh/ltc_archive`, created by `setup-ssh.sh`). On the VM it's restricted
by `restrict,command="/usr/local/bin/ltc-archive-gate"` in root's
`authorized_keys`: `archive/vm/ltc-archive-gate` only lists, checksums, sends
(as a tar stream) and deletes `.pb` files under `data/raw` and
`data/reconstructed` whose paths match the naming exactly, and reads the
Mongo watermark. Anything else is refused and logged to
`/var/log/ltc-archive-gate.log`. Its settings (`DATA_DIR`, Mongo container
and database) can be overridden in `/etc/ltc-archive-gate.conf`.

### One-time laptop setup

```bash
cp archive/laptop/config.local.sh.example archive/laptop/config.local.sh   # then edit it
archive/laptop/setup-ssh.sh --install   # key + gate on the VM; asks for your ~/.ssh/vps passphrase
archive/laptop/setup-sudoers.sh         # asks for your sudo password once
```

Then, in PowerShell (as yourself, not as administrator):

```powershell
powershell.exe -ExecutionPolicy Bypass -File \\wsl.localhost\Ubuntu\home\liuwllm\ltc-visualizer\archive\laptop\register-tasks.ps1
```
