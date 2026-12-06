"""Store LTC's realtime feeds in MongoDB, one document per vehicle, reading
the raw .pb files the fetcher saves (fetcher.py). The poller itself never
downloads the realtime feeds.

Each job runs in its own thread:

* VehiclePositions  files under RAW_DIR -> vehicle positions collection
* TripUpdates       files under RAW_DIR -> trip updates collection
* static GTFS       downloaded daily (static_gtfs.py)
* storage stats     hourly log

Raw files are read-only here (the poller mounts RAW_DIR read-only); *.tmp
files are ignored.

Watermark: the newest stored feedTimestamp of each collection. On startup a
feed resumes with files whose poll time is after (watermark -
WATERMARK_MARGIN_S); after that, the last handled file is tracked in memory.
Feed versions already stored are skipped, and the unique {vehicleId,
feedTimestamp} index drops duplicates. Files of a feed are handled strictly
oldest first: if MongoDB fails, the same file is retried and nothing later is
stored before it. The laptop's pull relies on this when it deletes files on
the VM (only those polled at or before the watermark minus the margin).

Pairing: a TripUpdates file uses the vehicle trip assignments from the newest
VehiclePositions file polled at or before it and at most
VEHICLE_TRIPS_MAX_AGE_S older, else picks trips from its own data. A
TripUpdates file waits until VehiclePositions processing has passed its poll
time, or until VEHICLE_TRIPS_MAX_AGE_S after its poll time, so catching up
after downtime gives the same result as live processing.

A file that can't be parsed is logged, appended to FAILED_LOG, and skipped;
the raw file stays on disk.

Building documents lives in feeds.py and storage (with the schema) in db.py.
Set STORE_VEHICLE_POSITIONS=0 to skip storing VehiclePositions (TripUpdates
then doesn't wait for it, but still pairs with its files).

Run:  python collector/poller.py
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2 as gtfs
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import PyMongoError

import db
import feeds
import rawfiles
import static_gtfs
from shutdown import Shutdown

STORE_VEHICLE_POSITIONS = os.getenv("STORE_VEHICLE_POSITIONS", "1") == "1"

# The fetcher's VehiclePositions interval; only used for the pairing window.
VEHICLE_POSITIONS_POLL_INTERVAL_S = int(
    os.getenv("VEHICLE_POSITIONS_POLL_INTERVAL_S", "30")
)
# TripUpdates ignores VehiclePositions trip assignments older than this and
# picks trips from its own data.
VEHICLE_TRIPS_MAX_AGE_S = max(120, 2 * VEHICLE_POSITIONS_POLL_INTERVAL_S)

# How often each feed looks for new files.
SCAN_INTERVAL_S = float(os.getenv("SCAN_INTERVAL_S", "5"))
# On startup, files polled up to this long before the newest stored
# feedTimestamp are looked at again (LTC's clock vs the VM's).
WATERMARK_MARGIN_S = int(os.getenv("WATERMARK_MARGIN_S", "120"))
STATE_DIR = Path(os.getenv("STATE_DIR", "/data/state"))
FAILED_LOG = Path(os.getenv("FAILED_LOG", str(STATE_DIR / "failed.log")))

MAX_MONGO_BACKOFF_S = 60
STATS_INTERVAL_S = 3600
STATIC_GTFS_CHECK_INTERVAL_S = 86400
STATIC_GTFS_RETRY_S = 3600  # after a failed check

log = logging.getLogger("ltc-poller")


# --------------------------------------------------------------------------- #
# Realtime files
# --------------------------------------------------------------------------- #

def record_failure(raw: rawfiles.RawFile, error: Exception) -> None:
    log.error("could not parse %s: %s; skipping it (the file stays on disk)",
              raw.path, error)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(FAILED_LOG, "a") as failed:
            failed.write(
                f"{datetime.now(timezone.utc).isoformat()}\t{raw.path}\t{error!r}\n"
            )
    except OSError:
        log.exception("could not append to %s", FAILED_LOG)


class FileProcessor:
    """Stores each new feed version found in one feed's raw files, in order."""

    name: str
    feed: str

    def __init__(self, collection: Collection, shutdown: Shutdown):
        self.collection = collection
        self.shutdown = shutdown
        self.last_stored_time: datetime | None = db.latest_feed_time(collection)
        # Poll time of the last file handled; files up to it are done.
        self.last_handled: datetime | None = (
            self.last_stored_time - timedelta(seconds=WATERMARK_MARGIN_S)
            if self.last_stored_time is not None else None
        )

    def _ready(self, raw: rawfiles.RawFile) -> bool:
        return True

    def _documents(self, raw: rawfiles.RawFile, feed: gtfs.FeedMessage) -> list[dict]:
        """One document per vehicle (see feeds.py)."""
        raise NotImplementedError

    def _parsed(self, raw: rawfiles.RawFile, feed: gtfs.FeedMessage) -> None:
        """Called for every parsed file, stored or not."""

    def _is_stored(self, feed_time: datetime) -> bool:
        return self.last_stored_time is not None and feed_time <= self.last_stored_time

    def run_once(self) -> None:
        """Handle every pending file, oldest first."""
        for raw in rawfiles.list_files(rawfiles.RAW_DIR, self.feed, after=self.last_handled):
            if self.shutdown.stopping or not self._ready(raw):
                return
            self._handle(raw)  # a MongoDB error propagates: retried, not skipped
            self.last_handled = raw.time

    def _handle(self, raw: rawfiles.RawFile) -> None:
        try:
            data = raw.path.read_bytes()
        except FileNotFoundError:
            log.warning("%s disappeared before it was read; skipping", raw.path)
            return
        try:
            feed = feeds.parse_feed(data)
        except DecodeError as error:
            record_failure(raw, error)
            return
        self._parsed(raw, feed)
        feed_time = feeds.feed_time(feed)
        if self._is_stored(feed_time):
            log.info("%s: feed timestamp %s already stored; skipping",
                     raw.path.name, feed_time.isoformat())
            return
        documents = self._documents(raw, feed)
        static_gtfs.add_static_trip_info(self.collection.database, documents)
        inserted = db.insert_documents(self.collection, documents)
        self.last_stored_time = feed_time
        log.info(
            "stored %s %s from %s: %d vehicles%s (raw feed %d B)",
            self.name, feed_time.isoformat(), raw.path.name, len(documents),
            "" if inserted == len(documents) else f", {inserted} new",
            len(data),
        )


class VehiclePositionsProcessor(FileProcessor):
    name = "VehiclePositions"
    feed = rawfiles.VEHICLE_POSITIONS

    def __init__(self, collection: Collection, shutdown: Shutdown):
        super().__init__(collection, shutdown)
        self._lock = threading.Lock()
        # (poll time, vehicle trips) of recently handled files, oldest first.
        self._history: list[tuple[datetime, feeds.VehicleTrips]] = []

    def _documents(self, raw: rawfiles.RawFile, feed: gtfs.FeedMessage) -> list[dict]:
        return feeds.vehicle_position_documents(feed)

    def _parsed(self, raw: rawfiles.RawFile, feed: gtfs.FeedMessage) -> None:
        cutoff = raw.time - timedelta(minutes=30)
        with self._lock:
            self._history.append((raw.time, feeds.vehicle_trips(feed)))
            self._history = [entry for entry in self._history if entry[0] >= cutoff]

    def vehicle_trips_at(self, time: datetime) -> feeds.VehicleTrips | None:
        """From the newest handled file polled at or before `time`, if it's
        within VEHICLE_TRIPS_MAX_AGE_S."""
        oldest = time - timedelta(seconds=VEHICLE_TRIPS_MAX_AGE_S)
        with self._lock:
            for poll_time, trips in reversed(self._history):
                if poll_time <= time:
                    return trips if poll_time >= oldest else None
        return None


def vehicle_trips_from_disk(time: datetime) -> feeds.VehicleTrips | None:
    """Like VehiclePositionsProcessor.vehicle_trips_at, read from the files."""
    oldest = time - timedelta(seconds=VEHICLE_TRIPS_MAX_AGE_S)
    candidates = [
        raw for raw in rawfiles.list_files(
            rawfiles.RAW_DIR, rawfiles.VEHICLE_POSITIONS, after=oldest - timedelta(seconds=1)
        )
        if raw.time <= time
    ]
    for raw in reversed(candidates):
        try:
            return feeds.vehicle_trips(feeds.parse_feed(raw.path.read_bytes()))
        except (OSError, DecodeError):
            continue
    return None


class TripUpdatesProcessor(FileProcessor):
    name = "TripUpdates"
    feed = rawfiles.TRIP_UPDATES

    def __init__(
        self,
        collection: Collection,
        shutdown: Shutdown,
        vehicle_positions: VehiclePositionsProcessor | None,
    ):
        super().__init__(collection, shutdown)
        self.vehicle_positions = vehicle_positions

    def _ready(self, raw: rawfiles.RawFile) -> bool:
        """Whether VehiclePositions processing has caught up with this file."""
        if self.vehicle_positions is None:
            return True
        handled = self.vehicle_positions.last_handled
        if handled is not None and handled >= raw.time:
            return True
        waited_s = (datetime.now(timezone.utc) - raw.time).total_seconds()
        return waited_s >= VEHICLE_TRIPS_MAX_AGE_S

    def _documents(self, raw: rawfiles.RawFile, feed: gtfs.FeedMessage) -> list[dict]:
        vehicle_trips = None
        if self.vehicle_positions is not None:
            vehicle_trips = self.vehicle_positions.vehicle_trips_at(raw.time)
        if vehicle_trips is None:  # e.g. catching up from before this run
            vehicle_trips = vehicle_trips_from_disk(raw.time)
        return feeds.trip_update_documents(feed, vehicle_trips)


def update_static_gtfs(database: Database, session: requests.Session) -> None:
    """Import a new static GTFS version if there is one (old ones are kept)."""
    static_gtfs.check_for_update(database, session)


def mongo_retry_delay(consecutive_failures: int, error: Exception) -> float | None:
    """Retry the same file with backoff: SCAN_INTERVAL_S doubling to 60 s."""
    return min(SCAN_INTERVAL_S * 2 ** (consecutive_failures - 1), MAX_MONGO_BACKOFF_S)


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #

class Job(threading.Thread):
    """Runs `run_once` every `interval_s` in its own thread until shutdown.

    After a failure, `retry_delay_s(consecutive_failures, error)` returns how
    long to wait before trying again, or None to keep the normal schedule.
    """

    def __init__(
        self,
        name: str,
        interval_s: float,
        run_once: Callable[[], None],
        retry_delay_s: Callable[[int, Exception], float | None],
        shutdown: Shutdown,
    ):
        super().__init__(name=name)
        self.interval_s = interval_s
        self.run_once = run_once
        self.retry_delay_s = retry_delay_s
        self.shutdown = shutdown

    def _log_failure(
        self, error: Exception, consecutive_failures: int, delay_s: float | None
    ) -> None:
        retry = f"retrying in {delay_s:.0f}s" if delay_s is not None else "retrying on schedule"
        if isinstance(error, requests.RequestException):
            log.warning(
                "%s request failed (%d in a row): %s; %s",
                self.name, consecutive_failures, error, retry,
            )
        elif isinstance(error, PyMongoError):
            log.warning("%s failed, MongoDB unavailable: %s; %s", self.name, error, retry)
        else:
            log.exception("%s failed; %s", self.name, retry)

    def run(self) -> None:
        next_run_at = time.monotonic()
        consecutive_failures = 0
        while not self.shutdown.stopping:
            try:
                self.run_once()
            except Exception as error:
                consecutive_failures += 1
                delay_s = self.retry_delay_s(consecutive_failures, error)
                self._log_failure(error, consecutive_failures, delay_s)
                if delay_s is not None:
                    self.shutdown.sleep(delay_s)
                    next_run_at = time.monotonic()  # resume the normal schedule from here
                    continue
            else:
                if consecutive_failures:
                    log.info(
                        "%s recovered after %d failed attempts", self.name, consecutive_failures
                    )
                    consecutive_failures = 0

            next_run_at += self.interval_s
            self.shutdown.sleep(next_run_at - time.monotonic())
            if time.monotonic() - next_run_at > self.interval_s:
                next_run_at = time.monotonic()  # fell far behind; don't burst-run


def connect_with_retry(
    client, shutdown: Shutdown
) -> tuple[TripUpdatesProcessor, VehiclePositionsProcessor | None] | None:
    """Set up the collections and processors, retrying with backoff.

    Returns None if shut down before MongoDB became reachable.

    pymongo reconnects on its own once connected; this only covers startup,
    e.g. Mongo still coming up or temporarily down.
    """
    retry_delay_s = 1
    while True:
        try:
            trip_updates_collection, vehicle_positions_collection = db.open_collections(client)
            vehicle_positions = (
                VehiclePositionsProcessor(vehicle_positions_collection, shutdown)
                if STORE_VEHICLE_POSITIONS else None
            )
            return (
                TripUpdatesProcessor(trip_updates_collection, shutdown, vehicle_positions),
                vehicle_positions,
            )
        except PyMongoError as error:
            log.warning("MongoDB unavailable (%s); retrying in %ds", error, retry_delay_s)
            shutdown.sleep(retry_delay_s)
            if shutdown.stopping:
                return None
            retry_delay_s = min(retry_delay_s * 2, 60)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(threadName)s] %(message)s",
    )
    shutdown = Shutdown()
    client = db.connect()
    try:
        processors = connect_with_retry(client, shutdown)
        if processors is None:
            return
        trip_updates, vehicle_positions = processors
        database = trip_updates.collection.database
        log.info("Connected to MongoDB")

        jobs = []
        storage = []
        for processor in (vehicle_positions, trip_updates):
            if processor is None:
                continue
            log.info(
                "%s resumes after files polled at %s (stored up to %s)",
                processor.name,
                processor.last_handled.isoformat() if processor.last_handled else "the start",
                processor.last_stored_time.isoformat() if processor.last_stored_time else "nothing",
            )
            # VehiclePositions first, so TripUpdates usually has trips to use.
            jobs.append(Job(processor.feed, SCAN_INTERVAL_S, processor.run_once,
                            mongo_retry_delay, shutdown))
            storage.append(processor.collection)
        static_gtfs_session = requests.Session()
        jobs.append(Job(
            "static-gtfs",
            STATIC_GTFS_CHECK_INTERVAL_S,
            lambda: update_static_gtfs(database, static_gtfs_session),
            lambda *_: STATIC_GTFS_RETRY_S,
            shutdown,
        ))
        jobs.append(Job(
            "storage-stats",
            STATS_INTERVAL_S,
            lambda: db.log_storage(storage),
            lambda *_: None,
            shutdown,
        ))

        log.info(
            "Reading TripUpdates%s files from %s every %.0fs, static GTFS daily, "
            "into %s (kept indefinitely)",
            " and VehiclePositions" if STORE_VEHICLE_POSITIONS else "",
            rawfiles.RAW_DIR, SCAN_INTERVAL_S, db.MONGO_DB,
        )
        for job in jobs:
            job.start()
        # Join with a timeout so the main thread keeps handling signals.
        while any(job.is_alive() for job in jobs):
            for job in jobs:
                job.join(timeout=1)
    finally:
        client.close()


if __name__ == "__main__":
    main()
