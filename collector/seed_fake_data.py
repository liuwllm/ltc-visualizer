"""Seed a local MongoDB with fake, LTC-like data for testing.

Takes the busiest routes from LTC's static GTFS and follows their real
shapes (the main variant in each direction), so routes on a map run along
London's actual streets. Stops, schedules and buses are fake: stops are placed
every ~350 m along each shape, and buses run blocks of trips with realistic
delays. It publishes GTFS-realtime
TripUpdates and VehiclePositions feeds for every 30 s of simulated time, ending
now. The feeds go through the poller's own code (feeds.py, static_gtfs.py,
db.py), so the documents are exactly what the poller would store. A matching
fake static GTFS version is imported too, so directionId / shapeId /
gtfsVersion get filled in.

The feeds copy what LTC's real feeds look like (measured on live samples):

* TripUpdates lists the stops still ahead of each bus; a few trips keep their
  passed stops (with frozen times) or start with SKIPPED stops. Each bus also
  has its next trip listed, which only holds predictions.
* ~12% of stops have no `delay` but always have `scheduled_time`.
* `direction_id` is only set on about a third of trips.
* About half the buses report speed, in whole mph; ~40% report
  current_status, and those that don't report a current_stop_sequence a few
  stops ahead.
* Buses run from ~05:30 to ~00:30 with more service at peak, run later as the
  day goes on, hold at timing points, and occasionally hit an incident that
  makes them bunch with the bus behind.

Writes to its own database (default "ltc_dev") and refuses one that looks
like it holds real data. Point the backend or poller at it with
MONGO_DB=ltc_dev.

Run (the poller image has the dependencies):

    docker compose run --rm poller python seed_fake_data.py --reset
    # or from the host:  MONGO_URI=mongodb://localhost:27017 python collector/seed_fake_data.py

The shapes come from LTC's static GTFS zip, downloaded from the same URL the
poller uses; pass --gtfs-zip PATH to use a saved copy (offline, or to keep
the routes fixed when LTC publishes a new version).

Options: --days (simulated days, default 1), --routes, --seed, --db, --reset,
--trip-updates-interval / --vehicle-positions-interval (seconds, multiples of
30; defaults match the poller).
"""

from __future__ import annotations

import argparse
import bisect
import collections
import csv
import io
import logging
import math
import random
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from google.transit import gtfs_realtime_pb2 as gtfs
import requests
from pymongo.database import Database

import db
import feeds
import static_gtfs

LOCAL_TZ = ZoneInfo("America/Toronto")
M_PER_DEG_LAT = 111_320
MPH = 0.44704  # m/s

STREETS = ["Maple", "Oak", "Cedar", "Elm", "Pine", "Birch", "Willow", "Ash",
           "Spruce", "Hickory", "Chestnut", "Poplar", "Walnut", "Alder",
           "Laurel", "Juniper", "Hawthorn", "Linden", "Sycamore", "Magnolia",
           "Cypress", "Hemlock", "Larch", "Beech", "Rowan", "Aspen",
           "Tamarack", "Dogwood", "Redbud", "Sumac"]
SERVICE_START_S = 5 * 3600 + 30 * 60  # first trips, seconds after local midnight
SERVICE_END_S = 23 * 3600 + 30 * 60  # last trip starts before this
CRUISE_MPS = 8.5  # scheduled running speed between stops (~30 km/h)
DWELL_S = 20
STOP_SPACING_M = 350  # ~50 s apart, as on LTC
TIMING_POINT_EVERY = 8  # every Nth stop: buses wait there rather than leave early
TIMING_HOLD_S = 30
SCHEDULED_LAYOVER_S = 300
MIN_LAYOVER_S = 120
PULL_OUT_S = 600  # a bus appears this long before its first trip
PULL_IN_GAP_S = 1200  # a bus with a longer gap between trips leaves service

FEED_PERIOD_S = 30  # LTC publishes both feeds every 30 s, at :18 and :48
FEED_PHASE_S = 18

DELAY_MISSING = 0.12
REALTIME_DIRECTION = 0.33
REPORTS_SPEED = 0.53
REPORTS_STATUS = 0.4
KEEPS_PASSED_STOPS = 0.2
SKIPS_FIRST_STOPS = 0.05
INCIDENT = 0.02
RUNS_HOT = 0.08  # trips whose driver runs early and skips timing-point holds
NEXT_TRIP_LISTED_S = 3600  # a bus's next trip is listed if it starts within this

SEED_MARKER = "fake_seed"  # collection marking a database as seeded

log = logging.getLogger("seed-fake-data")


# --------------------------------------------------------------------------- #
# Network and schedule
# --------------------------------------------------------------------------- #

@dataclass
class Stop:
    stop_id: str
    code: str
    name: str
    lat: float
    lon: float


@dataclass
class Pattern:
    """One direction of a route."""
    shape_id: str
    headsign: str
    points: list[tuple[float, float]]  # (lat, lon)
    dist: list[float]  # cumulative metres along points
    stops: list[Stop]
    stop_dist: list[float]
    arrive: list[int]  # scheduled offsets from the trip's start
    depart: list[int]

    def is_timing_point(self, index: int) -> bool:
        return index % TIMING_POINT_EVERY == 0

    def point_at(self, distance: float) -> tuple[float, float, float]:
        """(lat, lon, bearing) at `distance` metres along the shape."""
        i = min(max(bisect.bisect_right(self.dist, distance) - 1, 0), len(self.dist) - 2)
        segment = self.dist[i + 1] - self.dist[i]
        f = 0.0 if segment == 0 else min(max((distance - self.dist[i]) / segment, 0.0), 1.0)
        (lat1, lon1), (lat2, lon2) = self.points[i], self.points[i + 1]
        return lat1 + (lat2 - lat1) * f, lon1 + (lon2 - lon1) * f, _bearing(lat1, lon1, lat2, lon2)


@dataclass
class Route:
    route_id: str
    long_name: str
    color: str
    patterns: list[Pattern]  # index = direction_id

    @property
    def short_name(self) -> str:
        return feeds.route_number(self.route_id)


@dataclass
class Trip:
    trip_id: str
    route: Route
    direction: int
    start_s: int  # scheduled departure, seconds after local midnight
    block_id: str = ""
    realtime_direction: bool = False  # whether the realtime feeds carry direction_id
    skipped_stops: int = 0  # leading stops sent as SKIPPED (a detour)
    keeps_passed_stops: bool = False

    @property
    def pattern(self) -> Pattern:
        return self.route.patterns[self.direction]

    @property
    def start_time(self) -> str:
        return "%02d:%02d:%02d" % (self.start_s // 3600, self.start_s // 60 % 60, self.start_s % 60)


@dataclass
class Network:
    routes: list[Route]
    stops: list[Stop]
    trips: list[Trip]
    blocks: list[list[Trip]]
    fleet: list[str]
    reports_speed: dict[str, bool]
    reports_status: dict[str, bool]


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_lambda = math.radians(lon2 - lon1)
    y = math.sin(d_lambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lambda)
    return math.degrees(math.atan2(y, x)) % 360


def _cumulative(points: list[tuple[float, float]]) -> list[float]:
    dist = [0.0]
    for (lat1, lon1), (lat2, lon2) in zip(points, points[1:]):
        dist.append(dist[-1] + static_gtfs.haversine_m(lat1, lon1, lat2, lon2))
    return dist


@dataclass
class RealRoute:
    """A route from LTC's static GTFS: its main shape in each direction."""
    route_id: str
    long_name: str
    color: str
    shapes: list[tuple[str, str, list[tuple[float, float]]]]  # [(shape id, headsign, [(lat, lon)])]


def load_static_gtfs(source: str) -> dict[str, bytes]:
    """The files in a static GTFS zip, from a URL or a local path."""
    if source.startswith(("http://", "https://")):
        log.info("Downloading static GTFS from %s", source)
        response = requests.get(source, timeout=static_gtfs.HTTP_TIMEOUT_S)
        response.raise_for_status()
        content = response.content
    else:
        with open(source, "rb") as file:
            content = file.read()
    return static_gtfs._read_zip(content)


def real_routes(files: dict[str, bytes], count: int) -> list[RealRoute]:
    """The `count` busiest routes that run in both directions, each with the
    shape most of its trips use in each direction (short-turns and other
    variants are left out)."""
    trips_per_shape: collections.Counter = collections.Counter()
    headsigns: dict[str, str] = {}
    for row in static_gtfs._rows(files, "trips.txt"):
        if row.get("shape_id") and row.get("direction_id") in ("0", "1"):
            trips_per_shape[(row["route_id"], int(row["direction_id"]), row["shape_id"])] += 1
            headsigns.setdefault(row["shape_id"], row.get("trip_headsign") or "")
    main_shape: dict[tuple[str, int], tuple[int, str]] = {}
    trips_per_route: collections.Counter = collections.Counter()
    for (route_id, direction, shape_id), trips in trips_per_shape.items():
        trips_per_route[route_id] += trips
        if trips > main_shape.get((route_id, direction), (0, ""))[0]:
            main_shape[(route_id, direction)] = (trips, shape_id)
    candidates = sorted(
        (r for r in trips_per_route if (r, 0) in main_shape and (r, 1) in main_shape),
        key=lambda r: (-trips_per_route[r], r),
    )
    if count > len(candidates):
        log.warning("Only %d routes run in both directions; using all of them", len(candidates))
    chosen = candidates[:count]

    needed = {main_shape[(r, d)][1] for r in chosen for d in (0, 1)}
    shapes = {
        doc["shape_id"]: [(lat, lon) for lon, lat in doc["points"]]
        for doc in static_gtfs._shape_docs(files, "")
        if doc["shape_id"] in needed
    }
    info = {row["route_id"]: row for row in static_gtfs._rows(files, "routes.txt")}
    routes = []
    for route_id in chosen:
        row = info.get(route_id, {})
        directions = [main_shape[(route_id, d)][1] for d in (0, 1)]
        routes.append(RealRoute(
            route_id,
            row.get("route_long_name") or "",
            row.get("route_color") or "005DAA",
            [(shape_id, headsigns[shape_id], shapes[shape_id]) for shape_id in directions],
        ))
    return sorted(routes, key=lambda r: (len(feeds.route_number(r.route_id)), feeds.route_number(r.route_id)))


def _schedule(pattern: Pattern) -> None:
    pattern.arrive, pattern.depart = [], []
    for i, distance in enumerate(pattern.stop_dist):
        if i == 0:
            arrive = 0
        else:
            run = (distance - pattern.stop_dist[i - 1]) / CRUISE_MPS + DWELL_S
            arrive = pattern.depart[-1] + round(run)
        last = i == len(pattern.stop_dist) - 1
        hold = TIMING_HOLD_S if pattern.is_timing_point(i) and 0 < i and not last else 0
        pattern.arrive.append(arrive)
        pattern.depart.append(arrive + hold)


def build_network(rng: random.Random, real: list[RealRoute]) -> Network:
    """Fake stops and schedules along real LTC route shapes."""
    stops: list[Stop] = []
    stop_ids: set[str] = set()

    def new_stop(lat: float, lon: float) -> Stop:
        a, b = rng.sample(STREETS, 2)
        stop_id = (a[:4] + b[:4]).upper()
        suffix = 1
        while stop_id in stop_ids:
            suffix += 1
            stop_id = (a[:4] + b[:4]).upper() + str(suffix)
        stop_ids.add(stop_id)
        stop = Stop(stop_id, str(1000 + len(stops)), f"{a} at {b}", round(lat, 6), round(lon, 6))
        stops.append(stop)
        return stop

    routes = []
    for real_route in real:
        patterns = []
        for shape_id, headsign, points in real_route.shapes:
            dist = _cumulative(points)
            stop_dist = [0.0]
            while (next_dist := stop_dist[-1] + rng.uniform(STOP_SPACING_M - 100, STOP_SPACING_M + 100)) < dist[-1] - 150:
                stop_dist.append(next_dist)
            stop_dist.append(dist[-1])
            pattern = Pattern(shape_id, headsign, points, dist, [], stop_dist, [], [])
            pattern.stops = [new_stop(*pattern.point_at(d)[:2]) for d in stop_dist]
            _schedule(pattern)
            patterns.append(pattern)
        routes.append(Route(real_route.route_id, real_route.long_name, real_route.color, patterns))

    trips = []
    for route in routes:
        for direction in (0, 1):
            start_s = SERVICE_START_S + rng.randrange(0, 900)
            while start_s < SERVICE_END_S:
                trips.append(Trip(
                    "", route, direction, start_s,
                    realtime_direction=rng.random() < REALTIME_DIRECTION,
                    skipped_stops=rng.randint(1, 3) if rng.random() < SKIPS_FIRST_STOPS else 0,
                    keeps_passed_stops=rng.random() < KEEPS_PASSED_STOPS,
                ))
                start_s += _headway_s(start_s)
    trips.sort(key=lambda trip: (trip.start_s, trip.route.route_id, trip.direction))
    first_id = rng.randrange(2_300_000, 2_400_000)
    for k, trip in enumerate(trips):
        trip.trip_id = str(first_id + k)

    blocks = _build_blocks(trips)
    fleet = [str(3001 + k) for k in range(len(blocks) + len(blocks) // 10 + 1)]
    return Network(
        routes, stops, trips, blocks, fleet,
        reports_speed={vehicle: rng.random() < REPORTS_SPEED for vehicle in fleet},
        reports_status={vehicle: rng.random() < REPORTS_STATUS for vehicle in fleet},
    )


def _headway_s(start_s: int) -> int:
    hour = start_s / 3600
    if 7 <= hour < 9 or 15 <= hour < 18:
        return 600
    return 900 if hour < 19 else 1800


def _is_peak(start_s: int) -> bool:
    hour = start_s / 3600
    return 7 <= hour < 9 or 15 <= hour < 18


def _build_blocks(trips: list[Trip]) -> list[list[Trip]]:
    """Chain each route's trips into vehicle blocks: a bus turns around at the
    end of a trip and takes the next trip back after a layover."""
    blocks: list[list[Trip]] = []
    open_blocks: dict[str, list[list[Trip]]] = {}
    for trip in trips:  # sorted by start
        best = None
        for block in open_blocks.setdefault(trip.route.route_id, []):
            last = block[-1]
            free_at = last.start_s + last.pattern.arrive[-1] + SCHEDULED_LAYOVER_S
            if last.direction != trip.direction and free_at <= trip.start_s:
                if best is None or free_at > best[0]:
                    best = (free_at, block)
        if best is None:
            block = []
            open_blocks[trip.route.route_id].append(block)
            blocks.append(block)
        else:
            block = best[1]
        block.append(trip)
    for k, block in enumerate(blocks):
        for trip in block:
            trip.block_id = str(k + 1)
    return blocks


# --------------------------------------------------------------------------- #
# Simulated service
# --------------------------------------------------------------------------- #

@dataclass
class Run:
    """One trip on one service day, with scheduled and actual times (epoch s)."""
    trip: Trip
    vehicle_id: str
    service_date: str
    sched_arrive: list[int]
    sched_depart: list[int]
    arrive: list[int] = field(default_factory=list)
    depart: list[int] = field(default_factory=list)


@dataclass
class Day:
    first: int  # epoch s of the first pull-out
    last: int  # epoch s of the last arrival
    timelines: dict[str, list[Run]]  # vehicle id -> runs in order


def simulate_day(network: Network, service_day: date, rng: random.Random) -> Day:
    midnight = int(datetime(service_day.year, service_day.month, service_day.day,
                            tzinfo=LOCAL_TZ).timestamp())
    service_date = service_day.strftime("%Y%m%d")
    vehicles = rng.sample(network.fleet, len(network.blocks))
    timelines = {}
    for block, vehicle_id in zip(network.blocks, vehicles):
        runs = []
        ready_at = None
        for trip in block:
            pattern = trip.pattern
            start = midnight + trip.start_s
            run = Run(trip, vehicle_id, service_date,
                      [start + offset for offset in pattern.arrive],
                      [start + offset for offset in pattern.depart])
            # Calibrated against LTC (Nov 2026): average delay a few minutes,
            # ~25% over 5 min late, a few % over 1 min early.
            peak = _is_peak(trip.start_s)
            base_drift = 6.0 if peak else (4.0 if trip.start_s < 19 * 3600 else 1.0)
            drift = rng.gauss(base_drift, 7.0)
            runs_hot = rng.random() < RUNS_HOT
            if runs_hot:
                drift = rng.gauss(-9.0, 3.0)
            delay = min(max(rng.gauss(120 if peak else 60, 120), -60), 900)
            if ready_at is not None:  # late from the previous trip
                delay = max(delay, ready_at - run.sched_depart[0])
            incident_at = (rng.randrange(1, len(pattern.stops))
                           if rng.random() < INCIDENT else None)
            for i in range(len(pattern.stops)):
                if i:
                    delay += rng.gauss(drift, 15)
                    if i == incident_at:
                        delay += rng.uniform(300, 720)
                    delay = max(delay, -150)
                arrive = run.sched_arrive[i] + round(delay)
                if i:
                    arrive = max(arrive, run.depart[-1] + 15)
                hold = pattern.is_timing_point(i) and (i == 0 or not runs_hot)  # don't leave early
                depart = run.sched_depart[i] + round(max(delay, 0) if hold else delay)
                depart = max(depart, arrive)
                if i == 0:
                    arrive = depart
                if i == len(pattern.stops) - 1:
                    depart = arrive
                run.arrive.append(arrive)
                run.depart.append(depart)
                delay = depart - run.sched_depart[i]
            ready_at = run.arrive[-1] + MIN_LAYOVER_S
            runs.append(run)
        timelines[vehicle_id] = runs
    return Day(
        first=min(runs[0].depart[0] for runs in timelines.values()) - PULL_OUT_S,
        last=max(runs[-1].arrive[-1] for runs in timelines.values()) + 60,
        timelines=timelines,
    )


@dataclass
class State:
    run: Run
    phase: str  # "layover" (before run starts), "dwell" (at stop index), "moving" (index -> index + 1)
    index: int
    fraction: float = 0.0
    following: Run | None = None  # the vehicle's next run


def vehicle_state(runs: list[Run], t: int) -> State | None:
    if t < runs[0].depart[0] - PULL_OUT_S or t > runs[-1].arrive[-1] + 60:
        return None
    for k, run in enumerate(runs):
        following = runs[k + 1] if k + 1 < len(runs) else None
        if t < run.depart[0]:
            if k and run.depart[0] - runs[k - 1].arrive[-1] > PULL_IN_GAP_S and (
                runs[k - 1].arrive[-1] + 60 < t < run.depart[0] - PULL_OUT_S
            ):
                return None  # pulled in between peaks
            return State(run, "layover", 0, following=following)
        if t <= run.arrive[-1]:
            i = bisect.bisect_right(run.depart, t) - 1
            if i == len(run.depart) - 1 or t >= run.arrive[i + 1]:
                return State(run, "dwell", min(i + 1, len(run.depart) - 1), following=following)
            span = run.arrive[i + 1] - run.depart[i]
            return State(run, "moving", i, (t - run.depart[i]) / span if span else 0.0, following)
    return State(runs[-1], "dwell", len(runs[-1].depart) - 1)


# --------------------------------------------------------------------------- #
# Realtime feeds
# --------------------------------------------------------------------------- #

def _new_feed(now: int) -> gtfs.FeedMessage:
    feed = gtfs.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.incrementality = gtfs.FeedHeader.FULL_DATASET
    feed.header.timestamp = now
    return feed


def _fill_trip(descriptor: gtfs.TripDescriptor, run: Run, with_start_time: bool) -> None:
    trip = run.trip
    descriptor.trip_id = trip.trip_id
    descriptor.route_id = trip.route.route_id
    descriptor.start_date = run.service_date
    if with_start_time:
        descriptor.start_time = trip.start_time
    if trip.realtime_direction:
        descriptor.direction_id = trip.direction


def _set_event(event: gtfs.TripUpdate.StopTimeEvent, when: int, scheduled: int, with_delay: bool) -> None:
    event.time = when
    event.scheduled_time = scheduled
    if with_delay:
        event.delay = when - scheduled


def _add_trip_update(
    feed: gtfs.FeedMessage, run: Run, now: int, next_index: int, predicted_delay: int,
    dwelling: bool, rng: random.Random,
) -> None:
    trip, pattern = run.trip, run.trip.pattern
    entity = feed.entity.add()
    entity.id = trip.trip_id
    trip_update = entity.trip_update
    _fill_trip(trip_update.trip, run, with_start_time=True)
    trip_update.vehicle.id = run.vehicle_id
    trip_update.vehicle.label = str(int(run.vehicle_id) - 3000)
    trip_update.timestamp = now - rng.randint(0, 20)
    properties = trip_update.trip_properties
    properties.trip_id = trip.trip_id
    properties.start_date = run.service_date
    properties.start_time = trip.start_time
    properties.shape_id = pattern.shape_id
    properties.trip_headsign = pattern.headsign
    next_index = max(next_index, trip.skipped_stops)
    for j, stop in enumerate(pattern.stops):
        skipped = j < trip.skipped_stops
        passed = j < next_index and not skipped
        if passed and not trip.keeps_passed_stops:
            continue
        update = trip_update.stop_time_update.add()
        update.stop_sequence = j + 1
        update.stop_id = stop.stop_id
        if skipped:
            update.schedule_relationship = gtfs.TripUpdate.StopTimeUpdate.SKIPPED
            continue
        if passed:
            arrive, depart = run.arrive[j], run.depart[j]
        else:
            arrive = run.sched_arrive[j] + predicted_delay
            if j == next_index and dwelling:
                arrive = run.arrive[j]
            elif j == next_index and arrive < now:
                arrive = now + rng.randint(10, 40)  # overdue: "any moment now"
            hold = pattern.is_timing_point(j)
            depart = run.sched_depart[j] + (max(predicted_delay, 0) if hold else predicted_delay)
            depart = max(depart, arrive)
            if j == next_index and dwelling:
                depart = max(depart, now + 5)
        with_delay = rng.random() >= DELAY_MISSING
        _set_event(update.arrival, arrive, run.sched_arrive[j], with_delay)
        _set_event(update.departure, depart, run.sched_depart[j], with_delay)


def trip_updates_feed(days: list[Day], now: int, rng: random.Random) -> gtfs.FeedMessage:
    feed = _new_feed(now)
    for day in days:
        if not day.first <= now <= day.last:
            continue
        for runs in day.timelines.values():
            state = vehicle_state(runs, now)
            if state is None:
                continue
            run = state.run
            if state.phase == "layover":
                predicted = max(0, run.depart[0] - run.sched_depart[0])
                _add_trip_update(feed, run, now, 0, predicted, False, rng)
                continue
            if state.phase == "dwell":
                next_index = state.index
                predicted = run.arrive[next_index] - run.sched_arrive[next_index]
            else:
                next_index = state.index + 1
                predicted = run.depart[state.index] - run.sched_depart[state.index]
            _add_trip_update(feed, run, now, next_index, predicted, state.phase == "dwell", rng)
            following = state.following
            if following is not None and following.sched_depart[0] - now < NEXT_TRIP_LISTED_S:
                carried = max(0, predicted - (following.sched_depart[0]
                                              - run.sched_arrive[-1] - MIN_LAYOVER_S))
                _add_trip_update(feed, following, now, 0, carried, False, rng)
    return feed


def _occupancy(rng: random.Random, start_s: int) -> tuple[int, int]:
    percentage = round(rng.uniform(25, 85) if _is_peak(start_s) else rng.uniform(0, 45))
    if rng.random() < 0.15:
        percentage = 0
    status = gtfs.VehiclePosition.OccupancyStatus
    if percentage == 0:
        return status.EMPTY, 0
    if percentage < 40:
        return status.MANY_SEATS_AVAILABLE, percentage
    if percentage < 70:
        return status.FEW_SEATS_AVAILABLE, percentage
    return status.STANDING_ROOM_ONLY, percentage


def vehicle_positions_feed(
    network: Network, days: list[Day], now: int, rng: random.Random
) -> gtfs.FeedMessage:
    feed = _new_feed(now)
    for day in days:
        if not day.first <= now <= day.last:
            continue
        for vehicle_id, runs in day.timelines.items():
            reported_at = now - rng.randint(2, 25)
            state = vehicle_state(runs, reported_at)
            if state is None:
                continue
            run, pattern = state.run, state.run.trip.pattern
            if state.phase == "moving":
                i = state.index
                distance = pattern.stop_dist[i] + state.fraction * (
                    pattern.stop_dist[i + 1] - pattern.stop_dist[i])
                lat, lon, bearing = pattern.point_at(distance)
                span = run.arrive[i + 1] - run.depart[i]
                speed = (pattern.stop_dist[i + 1] - pattern.stop_dist[i]) / span if span else 0.0
                speed *= rng.uniform(0.7, 1.25)
                next_index = i + 1
                incoming = pattern.stop_dist[i + 1] - distance < 100
            else:
                lat, lon, bearing = pattern.point_at(pattern.stop_dist[state.index])
                speed = 0.0
                next_index = state.index
                incoming = False

            entity = feed.entity.add()
            entity.id = vehicle_id
            vehicle = entity.vehicle
            _fill_trip(vehicle.trip, run, with_start_time=False)
            vehicle.vehicle.id = vehicle_id
            vehicle.vehicle.label = str(int(vehicle_id) - 3000)
            vehicle.timestamp = reported_at
            noise = M_PER_DEG_LAT
            vehicle.position.latitude = lat + rng.gauss(0, 4) / noise
            vehicle.position.longitude = lon + rng.gauss(0, 4) / (noise * math.cos(math.radians(lat)))
            if rng.random() > 0.02:
                vehicle.position.bearing = round(bearing)
            if network.reports_speed[vehicle_id]:
                vehicle.position.speed = round(speed / MPH) * MPH
            stop_index = next_index
            if network.reports_status[vehicle_id]:
                status = gtfs.VehiclePosition.VehicleStopStatus
                vehicle.current_status = (
                    status.STOPPED_AT if state.phase != "moving"
                    else status.INCOMING_AT if incoming else status.IN_TRANSIT_TO
                )
            else:  # LTC's sequence often runs ahead without a status
                stop_index = min(stop_index + rng.choice((0, 0, 1, 2, 3)), len(pattern.stops) - 1)
            vehicle.current_stop_sequence = stop_index + 1
            vehicle.stop_id = pattern.stops[stop_index].stop_id
            vehicle.occupancy_status, vehicle.occupancy_percentage = _occupancy(
                rng, run.trip.start_s)
    return feed


# --------------------------------------------------------------------------- #
# Static GTFS
# --------------------------------------------------------------------------- #

def static_gtfs_zip(network: Network, first_day: date, last_day: date, seed: int) -> bytes:
    files: dict[str, str] = {}

    def table(name: str, header: list[str], rows) -> None:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
        files[name] = buffer.getvalue()

    def gtfs_time(seconds: int) -> str:
        return "%02d:%02d:%02d" % (seconds // 3600, seconds // 60 % 60, seconds % 60)

    start, end = first_day.strftime("%Y%m%d"), last_day.strftime("%Y%m%d")
    table("agency.txt", ["agency_id", "agency_name", "agency_url", "agency_timezone"],
          [["FAKE", "Fake Transit (seed data)", "https://example.com", "America/Toronto"]])
    table("routes.txt", ["route_id", "agency_id", "route_short_name", "route_long_name",
                         "route_type", "route_color"],
          [[r.route_id, "FAKE", r.short_name, r.long_name, 3, r.color] for r in network.routes])
    table("stops.txt", ["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"],
          [[s.stop_id, s.code, s.name, s.lat, s.lon] for s in network.stops])
    table("trips.txt", ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id",
                        "block_id", "shape_id"],
          [[t.route.route_id, "ALL", t.trip_id, t.pattern.headsign, t.direction, t.block_id,
            t.pattern.shape_id] for t in network.trips])
    table("stop_times.txt", ["trip_id", "arrival_time", "departure_time", "stop_id",
                             "stop_sequence"],
          [[t.trip_id, gtfs_time(t.start_s + arrive), gtfs_time(t.start_s + depart),
            stop.stop_id, j + 1]
           for t in network.trips
           for j, (stop, arrive, depart) in enumerate(
               zip(t.pattern.stops, t.pattern.arrive, t.pattern.depart))])
    table("shapes.txt", ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
          [[p.shape_id, round(lat, 6), round(lon, 6), k + 1]
           for r in network.routes for p in r.patterns
           for k, (lat, lon) in enumerate(p.points)])
    table("calendar.txt", ["service_id", "monday", "tuesday", "wednesday", "thursday",
                           "friday", "saturday", "sunday", "start_date", "end_date"],
          [["ALL", 1, 1, 1, 1, 1, 1, 1, start, end]])
    table("feed_info.txt", ["feed_publisher_name", "feed_publisher_url", "feed_lang",
                            "feed_version", "feed_start_date", "feed_end_date"],
          [["Fake Transit (seed data)", "https://example.com", "en",
            f"fake-seed-{seed}_{start}", start, end]])

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def prepare_database(client, name: str, reset: bool) -> Database:
    """The target database, after refusing one that holds real data."""
    database = client[name]
    collections = set(database.list_collection_names())
    seeded = SEED_MARKER in collections
    realtime = collections & {db.TRIP_UPDATES_COLLECTION, db.VEHICLE_POSITIONS_COLLECTION,
                              "snapshots", "vehicle_positions"}
    if realtime and not seeded:
        raise SystemExit(
            f"Database {name!r} has realtime data that wasn't seeded "
            f"({', '.join(sorted(realtime))}); pick another --db."
        )
    if reset and collections:
        client.drop_database(name)
        log.info("Dropped database %s", name)
    elif seeded:
        log.info("Adding to existing seed data in %s (use --reset to start over)", name)
    return database


def feed_times(start: int, end: int, interval_s: int) -> set[int]:
    first = start - (start - FEED_PHASE_S) % FEED_PERIOD_S + FEED_PERIOD_S
    return set(range(first, end + 1, interval_s))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Seed MongoDB with fake LTC-like realtime and static GTFS data.")
    parser.add_argument("--db", default="ltc_dev", help="database to seed (default ltc_dev)")
    parser.add_argument("--days", type=float, default=1.0,
                        help="simulated days, ending now (default 1)")
    parser.add_argument("--routes", type=int, default=12,
                        help="number of routes, busiest first (default 12)")
    parser.add_argument("--gtfs-zip", default=static_gtfs.STATIC_GTFS_URL,
                        help="static GTFS zip (URL or path) whose route shapes to follow "
                             "(default: LTC's, as the poller downloads)")
    parser.add_argument("--seed", type=int, default=42, help="random seed (default 42)")
    parser.add_argument("--reset", action="store_true",
                        help="drop the seeded database first")
    parser.add_argument("--trip-updates-interval", type=int, default=60)
    parser.add_argument("--vehicle-positions-interval", type=int, default=30)
    args = parser.parse_args()
    for interval in (args.trip_updates_interval, args.vehicle_positions_interval):
        if interval <= 0 or interval % FEED_PERIOD_S:
            parser.error(f"intervals must be positive multiples of {FEED_PERIOD_S} s")
    if args.routes < 1:
        parser.error("--routes must be at least 1")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    rng = random.Random(args.seed)
    end = int(time.time())
    start = end - round(args.days * 86400)
    first_day = datetime.fromtimestamp(start, LOCAL_TZ).date() - timedelta(days=1)
    last_day = datetime.fromtimestamp(end, LOCAL_TZ).date()

    network = build_network(rng, real_routes(load_static_gtfs(args.gtfs_zip), args.routes))
    log.info("Fake network: %d routes, %d stops, %d trips/day, %d buses",
             len(network.routes), len(network.stops), len(network.trips), len(network.blocks))
    days = []
    service_day = first_day
    while service_day <= last_day:
        days.append(simulate_day(network, service_day, random.Random(f"{args.seed}-{service_day}")))
        service_day += timedelta(days=1)

    client = db.connect()
    try:
        database = prepare_database(client, args.db, args.reset)
        database[SEED_MARKER].replace_one(
            {"_id": "seed"},
            {"seededAt": datetime.now(timezone.utc), "options": vars(args)},
            upsert=True,
        )
        version = static_gtfs.import_zip(
            database, static_gtfs_zip(network, first_day, last_day + timedelta(days=60), args.seed))
        log.info("Static GTFS version %s", version[:12])
        trip_updates = db.ensure_collection(database, db.TRIP_UPDATES_COLLECTION)
        vehicle_positions = db.ensure_collection(database, db.VEHICLE_POSITIONS_COLLECTION)

        tu_times = feed_times(start, end, args.trip_updates_interval)
        vp_times = feed_times(start, end, args.vehicle_positions_interval)
        buffers: dict = {trip_updates.name: [], vehicle_positions.name: []}
        counts = {trip_updates.name: 0, vehicle_positions.name: 0}

        def flush(collection, force: bool = False) -> None:
            documents = buffers[collection.name]
            if documents and (force or len(documents) >= 5000):
                static_gtfs.add_static_trip_info(database, documents)
                counts[collection.name] += db.insert_documents(collection, documents)
                documents.clear()

        vehicle_trips = None
        next_log = start
        for now in sorted(tu_times | vp_times):
            if now in vp_times:  # first, as in the poller
                feed = vehicle_positions_feed(network, days, now, rng)
                vehicle_trips = feeds.vehicle_trips(feed)
                buffers[vehicle_positions.name] += feeds.vehicle_position_documents(feed)
                flush(vehicle_positions)
            if now in tu_times:
                feed = trip_updates_feed(days, now, rng)
                buffers[trip_updates.name] += feeds.trip_update_documents(feed, vehicle_trips)
                flush(trip_updates)
            if now >= next_log:
                log.info("Simulated up to %s: %s",
                         datetime.fromtimestamp(now, LOCAL_TZ).strftime("%Y-%m-%d %H:%M"), counts)
                next_log += 3 * 3600
        flush(trip_updates, force=True)
        flush(vehicle_positions, force=True)
        log.info("Done: %s in database %s", counts, args.db)
    finally:
        client.close()


if __name__ == "__main__":
    main()
