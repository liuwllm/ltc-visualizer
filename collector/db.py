"""MongoDB storage for realtime feed observations.

Storage model: one document per vehicle per feed version, one collection per
feed, since each feed is polled on its own. Queryable fields are plain BSON;
each document also keeps that vehicle's untrimmed protobuf message as bytes.
Documents are built in feeds.py; static_gtfs.add_static_trip_info fills in
directionId, shapeId and gtfsVersion from the static GTFS. Unknown values are
null, never a placeholder like 0.

    trip updates collection ("trip_updates"), the bus's current trip:
    {
      feedTimestamp:   Date     # feed header timestamp
      updateTimestamp: Date     # when LTC last updated this trip's predictions
      vehicleId, vehicleLabel: str
      tripId, routeId, startDate ("YYYYMMDD"), startTime ("HH:MM:SS"): str
      routeNumber:     str      # routeId without zero padding ("02" -> "2")
      directionId:     int      # static GTFS, else realtime (often missing)
      shapeId, headsign: str
      gtfsVersion:     str      # static GTFS version the trip was found in
      nextStop:        Stop     # the stop the bus is heading to
      delaySeconds:    int      # nextStop's departure delay, else arrival
      stopTimeUpdates: [Stop]   # every stop LTC listed (usually only those ahead)
      rawTripUpdate:   Binary   # gtfs_realtime_pb2.TripUpdate, untrimmed
    }
    Stop = {stopSequence, stopId, scheduleRelationship ("SCHEDULED"/"SKIPPED"/...),
            arrival: Event, departure: Event}
    Event = {time: Date, scheduledTime: Date, delaySeconds: int}

    vehicle positions collection ("vehicle_observations"):
    {
      feedTimestamp:      Date  # feed header timestamp
      positionTimestamp:  Date  # when the vehicle reported this position
      vehicleId, vehicleLabel, tripId, routeId, routeNumber, startDate: str
      directionId, shapeId, gtfsVersion  # as above
      location:           {type: "Point", coordinates: [lon, lat]}  # GeoJSON
      bearing:            float # degrees
      speedMetersPerSecond: float  # whole mph from LTC, ~half the vehicles
      currentStopSequence: int, currentStopId: str
      currentStatus:      str   # "STOPPED_AT" / "IN_TRANSIT_TO" / "INCOMING_AT"
      occupancyStatus: str, occupancyPercentage: int
      rawVehiclePosition: Binary  # gtfs_realtime_pb2.VehiclePosition, untrimmed
    }

Documents converted from the old collections by migrate_snapshots.py also
have `migratedFrom` (the old collection's name); they carry less detail (see
that script).

Each collection has a unique {vehicleId, feedTimestamp} index, so a feed
version is never stored twice for a vehicle (e.g. two pollers, or a retried
insert that had actually succeeded), plus a plain index on feedTimestamp.
There is no TTL index: documents are kept indefinitely (ensure_collection
drops the TTL index earlier versions created).

The older per-snapshot collections ("snapshots", "vehicle_positions") are no
longer written; they keep their own TTL index and expire on their own. Decode
their documents with `decode_snapshot()`.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from google.transit import gtfs_realtime_pb2 as gtfs
from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import BulkWriteError, OperationFailure

from feeds import parse_feed

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.getenv("MONGO_DB", "ltc")
TRIP_UPDATES_COLLECTION = os.getenv("TRIP_UPDATES_COLLECTION", "trip_updates")
VEHICLE_POSITIONS_COLLECTION = os.getenv(
    "VEHICLE_POSITIONS_COLLECTION", "vehicle_observations"
)

# Nothing in the database expires. Only used for the hourly storage log: how long until this budget is used up.
STORAGE_BUDGET_GB = float(os.getenv("STORAGE_BUDGET_GB", "12"))

TIME_FIELD = "feedTimestamp"
TIME_INDEX_NAME = "feedTimestamp"
INDEX_NOT_FOUND_CODE = 27
DUPLICATE_KEY_CODE = 11000

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Connection / setup
# --------------------------------------------------------------------------- #

def connect(uri: str = MONGO_URI) -> MongoClient:
    return MongoClient(uri, serverSelectionTimeoutMS=10_000)


def drop_ttl_indexes(collection: Collection) -> list[str]:
    """Drop every TTL index on a collection, so its documents never expire.

    Returns the names of the indexes dropped (earlier versions created
    "feedTimestamp_ttl" on the observation collections).
    """
    dropped = []
    for name, info in collection.index_information().items():
        if "expireAfterSeconds" not in info:
            continue
        try:
            collection.drop_index(name)
        except OperationFailure as error:
            if error.code != INDEX_NOT_FOUND_CODE:  # e.g. another process dropped it
                raise
            continue
        log.info("Dropped TTL index %s on %s; documents no longer expire", name, collection.name)
        dropped.append(name)
    return dropped


def ensure_collection(database: Database, name: str) -> Collection:
    """Return an observations collection, creating its indexes.

    Documents are kept indefinitely: there is no TTL index.
    """
    collection = database[name]
    # Must come first: the plain index below has the same key as the TTL one.
    drop_ttl_indexes(collection)
    collection.create_index([(TIME_FIELD, ASCENDING)], name=TIME_INDEX_NAME)
    collection.create_index(
        [("vehicleId", ASCENDING), (TIME_FIELD, ASCENDING)],
        unique=True,
        name="vehicleId_feedTimestamp_unique",
    )
    collection.create_index([("routeNumber", ASCENDING), (TIME_FIELD, ASCENDING)])
    collection.create_index(
        [("startDate", ASCENDING), ("tripId", ASCENDING), (TIME_FIELD, ASCENDING)]
    )
    return collection


def open_collections(client: MongoClient) -> tuple[Collection, Collection]:
    """Return the (trip updates, vehicle positions) collections."""
    database = client[MONGO_DB]
    return (
        ensure_collection(database, TRIP_UPDATES_COLLECTION),
        ensure_collection(database, VEHICLE_POSITIONS_COLLECTION),
    )


# --------------------------------------------------------------------------- #
# Documents
# --------------------------------------------------------------------------- #

def latest_feed_time(collection: Collection) -> datetime | None:
    """Newest stored feedTimestamp, as an aware UTC datetime."""
    newest = collection.find_one(
        sort=[(TIME_FIELD, DESCENDING)], projection={TIME_FIELD: 1}
    )
    if newest is None:
        return None
    # pymongo returns naive datetimes (in UTC) by default.
    return newest[TIME_FIELD].replace(tzinfo=timezone.utc)


def insert_documents(collection: Collection, documents: list[dict]) -> int:
    """Store one feed version's documents; returns how many were new.

    Documents already stored (same vehicle and feedTimestamp) are skipped;
    any other write error is raised.
    """
    if not documents:
        return 0
    try:
        return len(collection.insert_many(documents, ordered=False).inserted_ids)
    except BulkWriteError as error:
        details = error.details
        if details.get("writeConcernErrors") or any(
            write_error["code"] != DUPLICATE_KEY_CODE
            for write_error in details["writeErrors"]
        ):
            raise
        return details["nInserted"]


def decode_snapshot(
    snapshot: dict,
) -> tuple[gtfs.FeedMessage | None, gtfs.FeedMessage | None]:
    """Turn a document from the old "snapshots" / "vehicle_positions"
    collections back into (trip_updates, vehicle_positions).

    Each is None if the document doesn't hold that feed.
    """
    trip_updates = parse_feed(snapshot["tu"]) if snapshot.get("tu") is not None else None
    vehicle_positions = (
        parse_feed(snapshot["vp"]) if snapshot.get("vp") is not None else None
    )
    return trip_updates, vehicle_positions


# --------------------------------------------------------------------------- #
# Storage stats
# --------------------------------------------------------------------------- #

def storage_stats(collection: Collection) -> tuple[int, int]:
    """Return (document count, bytes on disk including indexes)."""
    stats = next(
        collection.aggregate([{"$collStats": {"storageStats": {}}}])
    )["storageStats"]
    doc_count = stats.get("count", 0)
    bytes_on_disk = stats.get("storageSize", 0) + stats.get("totalIndexSize", 0)
    return doc_count, bytes_on_disk


def _stored_days(collection: Collection) -> float:
    """Days between the oldest and newest stored feedTimestamp."""
    oldest = collection.find_one(sort=[(TIME_FIELD, ASCENDING)], projection={TIME_FIELD: 1})
    newest = latest_feed_time(collection)
    if oldest is None or newest is None:
        return 0.0
    oldest_time = oldest[TIME_FIELD].replace(tzinfo=timezone.utc)
    return (newest - oldest_time).total_seconds() / 86400


def log_storage(collections: list[Collection]) -> None:
    """Log storage per collection, its growth rate, and when the budget fills.

    Nothing expires, so storage only grows. The daily rate is bytes on disk /
    days of data stored, so it averages over day and night service. It reads
    low if the poller was down for a while, and it is noisy (and dominated by
    fixed overhead) in the first hours.
    """
    bytes_per_day = 0.0
    total_bytes = 0
    for collection in collections:
        doc_count, bytes_on_disk = storage_stats(collection)
        total_bytes += bytes_on_disk
        days = _stored_days(collection)
        if not doc_count or days < 1 / 24:
            log.info(
                "storage %s: %d docs, %.1f MB on disk (under an hour of data; "
                "no growth rate yet)",
                collection.name, doc_count, bytes_on_disk / 1e6,
            )
            continue
        collection_bytes_per_day = bytes_on_disk / days
        bytes_per_day += collection_bytes_per_day
        log.info(
            "storage %s: %d docs over %.1f days, %.1f MB on disk (%.2f KB/doc), "
            "growing ~%.1f MB/day",
            collection.name, doc_count, days, bytes_on_disk / 1e6,
            bytes_on_disk / doc_count / 1e3, collection_bytes_per_day / 1e6,
        )
    if not bytes_per_day:
        return
    budget_bytes = STORAGE_BUDGET_GB * 1e9
    log.info(
        "storage total: %.2f GB on disk, growing ~%.1f MB/day; %.0f GB budget "
        "%s",
        total_bytes / 1e9, bytes_per_day / 1e6, STORAGE_BUDGET_GB,
        f"fills in ~{(budget_bytes - total_bytes) / bytes_per_day:.0f} days"
        if total_bytes < budget_bytes else "is already exceeded",
    )
