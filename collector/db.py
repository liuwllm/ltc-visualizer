"""MongoDB storage for realtime feed observations.

Storage model: one document per vehicle per feed version, one collection per
feed, since each feed is polled on its own. Queryable fields are plain BSON;
each document also keeps that vehicle's untrimmed protobuf message as bytes.
Documents are built in feeds.py; static_gtfs.add_static_trip_info fills in
directionId, shapeId and gtfsVersion from the static GTFS. Unknown values are
null, never a placeholder like 0.

    trip updates collection ("trip_updates"), the bus's current trip:
    {
      feedTimestamp:   Date     # feed header timestamp (TTL)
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
      feedTimestamp:      Date  # feed header timestamp (TTL)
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
insert that had actually succeeded), plus a TTL index on feedTimestamp.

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

# TODO: Tune once real usage is known. The poller logs measured storage and a
# projection for this retention every hour; raise this if the projection is
# comfortably under the 10-15 GB budget. Changing it and restarting the poller
# updates the existing TTL index in place (collMod).
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "35"))
STORAGE_BUDGET_GB = float(os.getenv("STORAGE_BUDGET_GB", "12"))

TIME_FIELD = "feedTimestamp"
TTL_INDEX_NAME = "feedTimestamp_ttl"
INDEX_CONFLICT_CODES = (85, 86)  # IndexOptionsConflict / IndexKeySpecsConflict
DUPLICATE_KEY_CODE = 11000

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Connection / setup
# --------------------------------------------------------------------------- #

def connect(uri: str = MONGO_URI) -> MongoClient:
    return MongoClient(uri, serverSelectionTimeoutMS=10_000)


def _ensure_ttl_index(database: Database, collection: Collection) -> None:
    """Create the TTL index, or update its expiry in place if it changed."""
    ttl_s = RETENTION_DAYS * 86400
    try:
        collection.create_index(
            [(TIME_FIELD, ASCENDING)], expireAfterSeconds=ttl_s, name=TTL_INDEX_NAME
        )
    except OperationFailure as error:
        if error.code not in INDEX_CONFLICT_CODES:
            raise
        database.command(
            "collMod",
            collection.name,
            index={"name": TTL_INDEX_NAME, "expireAfterSeconds": ttl_s},
        )
        log.info("Updated %s TTL index to %d days", collection.name, RETENTION_DAYS)


def ensure_collection(database: Database, name: str) -> Collection:
    """Return an observations collection, creating its indexes."""
    collection = database[name]
    _ensure_ttl_index(database, collection)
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
    """Log storage per collection and the combined projection for retention.

    The daily rate is bytes on disk / days of data stored, so it averages over
    day and night service. It reads low if the poller was down for a while,
    and it is noisy (and dominated by fixed overhead) in the first hours.
    """
    bytes_per_day = 0.0
    for collection in collections:
        doc_count, bytes_on_disk = storage_stats(collection)
        days = _stored_days(collection)
        if not doc_count or days < 1 / 24:
            log.info(
                "storage %s: %d docs, %.1f MB on disk (under an hour of data; "
                "no projection yet)",
                collection.name, doc_count, bytes_on_disk / 1e6,
            )
            continue
        collection_bytes_per_day = bytes_on_disk / days
        bytes_per_day += collection_bytes_per_day
        log.info(
            "storage %s: %d docs over %.1f days, %.1f MB on disk (%.2f KB/doc) "
            "-> ~%.2f GB for %d-day retention",
            collection.name, doc_count, days, bytes_on_disk / 1e6,
            bytes_on_disk / doc_count / 1e3,
            collection_bytes_per_day * RETENTION_DAYS / 1e9, RETENTION_DAYS,
        )
    if not bytes_per_day:
        return
    log.info(
        "storage total: %d-day retention -> ~%.2f GB; %.0f GB budget fits ~%.0f days",
        RETENTION_DAYS, bytes_per_day * RETENTION_DAYS / 1e9,
        STORAGE_BUDGET_GB, STORAGE_BUDGET_GB * 1e9 / bytes_per_day,
    )
