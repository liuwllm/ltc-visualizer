"""Convert data stored by the old poller into the per-vehicle collections.

The old poller stored one document per feed version, with trimmed protobufs:

    "snapshots"          {ts, n, tu, vp}  (vp only before the feeds were split)
    "vehicle_positions"  {ts, n, vp}      (after the split)

This writes the same data to the trip updates / vehicle positions collections
in the current format (see db.py), with `migratedFrom` set to the old
collection's name. Opening the new collections drops their TTL index (see
db.ensure_collection), so converted documents are kept indefinitely, however
old they are. Any TTL index on the static GTFS collections is dropped too, so
the static data those documents refer to is kept. The old collections are
left alone and expire through their own TTL index.

What old data can't provide:

* Only each bus's next stop was kept, and only its arrival, so
  stopTimeUpdates holds just that stop. There is no scheduledTime, headsign,
  vehicle label, or (until a static GTFS version matches) shapeId.
* Missing delays were stored as 0. In a recent sample LTC never sent an exact
  0, but 17% of old delays are 0, so a 0 becomes null (unknown).
  rawTripUpdate keeps the original value.
* VehiclePositions has no start date, stop id or occupancy. startDate is
  copied from the same snapshot's trip update for that vehicle and trip when
  there is one (~92% of positions).
* Snapshots from before the next-stop fix can point at a stop ahead of the
  bus (see the README).

Safe to rerun or interrupt: documents already stored are skipped.

Run (the poller image has the dependencies):

    docker compose run --rm poller python migrate_snapshots.py [--dry-run]
"""

from __future__ import annotations

import argparse
import calendar
import collections
import logging

from google.transit import gtfs_realtime_pb2 as gtfs
from pymongo.collection import Collection
from pymongo.database import Database

import db
import feeds
import static_gtfs

LEGACY_COLLECTIONS = ("snapshots", "vehicle_positions")
SNAPSHOTS_PER_BATCH = 100

log = logging.getLogger("migrate-snapshots")


def _parse(snapshot: dict, field: str) -> gtfs.FeedMessage:
    feed = feeds.parse_feed(snapshot[field])
    if not feed.header.timestamp:  # the stored ts is the feed timestamp
        feed.header.timestamp = calendar.timegm(snapshot["ts"].utctimetuple())
    return feed


def _forget_zero_delays(document: dict) -> bool:
    """Turn the old trimmer's 0 placeholder delays into null.

    Returns whether the next stop had one (stopTimeUpdates holds the same stop).
    """
    for stop in (document["nextStop"], *document["stopTimeUpdates"]):
        for event in (stop["arrival"], stop["departure"]):
            if event is not None and event["delaySeconds"] == 0:
                event["delaySeconds"] = None
    had_zero = document["delaySeconds"] == 0
    document["delaySeconds"] = feeds.stop_delay(document["nextStop"])
    return had_zero


def convert(snapshot: dict, source: str, counts: collections.Counter) -> tuple[list, list]:
    """(trip update documents, vehicle position documents) for one old snapshot."""
    trip_update_docs = []
    if snapshot.get("tu") is not None:
        feed = _parse(snapshot, "tu")
        received = feeds.feed_time(feed)
        for entity in feed.entity:
            trip_update = entity.trip_update
            if (
                not entity.HasField("trip_update")
                or not trip_update.vehicle.id
                or not trip_update.stop_time_update
            ):
                continue
            document = feeds.trip_update_document(
                received, trip_update.vehicle.id, trip_update, trip_update.stop_time_update[0]
            )
            counts["zero delays nulled"] += _forget_zero_delays(document)
            document["migratedFrom"] = source
            trip_update_docs.append(document)

    vehicle_position_docs = []
    if snapshot.get("vp") is not None:
        start_dates = {
            (document["vehicleId"], document["tripId"]): document["startDate"]
            for document in trip_update_docs
        }
        for document in feeds.vehicle_position_documents(_parse(snapshot, "vp")):
            if document["startDate"] is None:
                document["startDate"] = start_dates.get(
                    (document["vehicleId"], document["tripId"])
                )
            document["migratedFrom"] = source
            vehicle_position_docs.append(document)
    return trip_update_docs, vehicle_position_docs


def migrate(
    database: Database,
    source: str,
    targets: tuple[Collection, Collection] | None,
) -> collections.Counter:
    """Convert one old collection; with targets=None (dry run), only count."""
    legacy = database[source]
    counts: collections.Counter = collections.Counter()
    total = legacy.count_documents({})
    if not total:
        log.info("%s: nothing to convert", source)
        return counts
    log.info("%s: converting %d snapshots", source, total)

    batch: list[dict] = []

    def flush() -> None:
        trip_update_docs, vehicle_position_docs = [], []
        for snapshot in batch:
            trip_updates, vehicle_positions = convert(snapshot, source, counts)
            trip_update_docs += trip_updates
            vehicle_position_docs += vehicle_positions
        counts["snapshots"] += len(batch)
        counts["trip updates"] += len(trip_update_docs)
        counts["vehicle positions"] += len(vehicle_position_docs)
        if targets is not None:
            static_gtfs.add_static_trip_info(
                database, trip_update_docs + vehicle_position_docs
            )
            counts["trip updates new"] += db.insert_documents(targets[0], trip_update_docs)
            counts["vehicle positions new"] += db.insert_documents(
                targets[1], vehicle_position_docs
            )
        log.info("%s: %d/%d snapshots", source, counts["snapshots"], total)
        batch.clear()

    for snapshot in legacy.find().sort("ts", 1).batch_size(SNAPSHOTS_PER_BATCH):
        batch.append(snapshot)
        if len(batch) >= SNAPSHOTS_PER_BATCH:
            flush()
    if batch:
        flush()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="convert and count, but write nothing"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    client = db.connect()
    try:
        database = client[db.MONGO_DB]
        targets = None if args.dry_run else db.open_collections(client)
        if not args.dry_run:
            for name in static_gtfs.collection_names():
                db.drop_ttl_indexes(database[name])
        for source in LEGACY_COLLECTIONS:
            if source in (db.TRIP_UPDATES_COLLECTION, db.VEHICLE_POSITIONS_COLLECTION):
                raise SystemExit(f"{source} is configured as a new collection; not converting it")
            counts = migrate(database, source, targets)
            if counts:
                log.info("%s done%s: %s", source, " (dry run)" if args.dry_run else "", dict(counts))
    finally:
        client.close()


if __name__ == "__main__":
    main()
