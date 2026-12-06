"""Move documents that still carry raw protobufs out of the live collections.

Before the fetcher saved raw .pb files, each document kept its vehicle's
protobuf message as bytes (`rawTripUpdate` / `rawVehiclePosition`). This
script, in two steps:

1. `rename`: renames `trip_updates` -> `trip_updates_legacy` and
   `vehicle_observations` -> `vehicle_observations_legacy`, and recreates the
   live collections empty with the same indexes (no TTL), so the backend needs
   no changes. Run it with the poller stopped (archive/vm/convert-legacy.sh
   does). Skipped for a collection whose `_legacy` copy already exists.

2. `convert`: for each feed timestamp in the legacy collections,
   * wraps that version's raw messages in a FeedMessage
     (header.timestamp = feedTimestamp, gtfs_realtime_version "2.0") and
     writes it, atomically, to
     RECONSTRUCTED_DIR/YYYY/MM/DD/YYYYMMDDTHHMMSSZ_<feed>.pb, timestamped by
     the feed timestamp (the poll time was never stored). Existing files are
     left alone.
   * inserts every other field into the live collection (same _id), skipping
     documents already there.

Reconstructed files are partial rebuilds, not LTC's bytes: only each bus's
current trip was kept, and documents converted from the old "snapshots"
collection (`migratedFrom`) hold the old trimmed messages. They never go in
data/raw, so the poller never reads them.

The legacy collections are left in place; drop them yourself once satisfied.
Safe to rerun or interrupt. --dry-run only counts.

Run (via the compose "convert" service, which mounts data/reconstructed):

    docker compose run --rm convert rename [--dry-run]
    docker compose run --rm convert convert [--dry-run]
"""

from __future__ import annotations

import argparse
import calendar
import logging
from datetime import datetime, timezone

from google.transit import gtfs_realtime_pb2 as gtfs
from pymongo import ASCENDING
from pymongo.database import Database

import db
import rawfiles

LEGACY_SUFFIX = "_legacy"
PAGE_SIZE = 20_000

# (feed, live collection, raw field, FeedEntity field)
SOURCES = (
    (rawfiles.TRIP_UPDATES, db.TRIP_UPDATES_COLLECTION, "rawTripUpdate", "trip_update"),
    (rawfiles.VEHICLE_POSITIONS, db.VEHICLE_POSITIONS_COLLECTION,
     "rawVehiclePosition", "vehicle"),
)

log = logging.getLogger("convert-legacy")


def rename(database: Database, dry_run: bool) -> None:
    existing = set(database.list_collection_names())
    for _, name, _, _ in SOURCES:
        legacy = name + LEGACY_SUFFIX
        if legacy in existing:
            log.info("%s already exists; not renaming %s", legacy, name)
        elif name in existing:
            log.info("%s %s -> %s", "would rename" if dry_run else "renaming", name, legacy)
            if not dry_run:
                database[name].rename(legacy)
        else:
            log.info("%s doesn't exist; nothing to rename", name)
        if not dry_run:
            db.ensure_collection(database, name)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _feed_message(feed_time: datetime, entity_field: str, documents: list[dict],
                  raw_field: str) -> gtfs.FeedMessage | None:
    message = gtfs.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    message.header.incrementality = gtfs.FeedHeader.FULL_DATASET
    message.header.timestamp = calendar.timegm(feed_time.utctimetuple())
    for document in documents:
        raw = document.get(raw_field)
        if raw is None:
            continue
        entity = message.entity.add()
        entity.id = str(document.get("vehicleId") or len(message.entity))
        getattr(entity, entity_field).ParseFromString(bytes(raw))
    return message if message.entity else None


def _groups(legacy, time_field: str):
    """Yield (feedTimestamp, documents), oldest first, a page at a time."""
    last = None
    while True:
        query = {time_field: {"$gt": last}} if last is not None else {}
        page = list(legacy.find(query).sort(time_field, ASCENDING).limit(PAGE_SIZE))
        if not page:
            return
        complete = len(page) < PAGE_SIZE
        groups: list[tuple[datetime, list[dict]]] = []
        for document in page:
            if groups and groups[-1][0] == document[time_field]:
                groups[-1][1].append(document)
            else:
                groups.append((document[time_field], [document]))
        if not complete and len(groups) > 1:
            groups.pop()  # may continue on the next page
        elif not complete:  # one version filled the page: read all of it
            groups = [(groups[0][0], list(legacy.find({time_field: groups[0][0]})))]
        yield from groups
        last = groups[-1][0]
        if complete:
            return


def convert(database: Database, dry_run: bool) -> None:
    existing = set(database.list_collection_names())
    for feed, name, raw_field, entity_field in SOURCES:
        legacy_name = name + LEGACY_SUFFIX
        if legacy_name not in existing:
            if not (dry_run and name in existing):
                log.info("%s doesn't exist; run `rename` first", legacy_name)
                continue
            log.info("%s doesn't exist yet; counting what %s holds now", legacy_name, name)
            legacy_name = name  # dry run before the rename
        legacy = database[legacy_name]
        target = database[name] if dry_run else db.ensure_collection(database, name)
        versions = documents = inserted = files_written = files_existing = 0
        for feed_time, group in _groups(legacy, db.TIME_FIELD):
            feed_time = _utc(feed_time)
            versions += 1
            documents += len(group)
            path = rawfiles.file_path(rawfiles.RECONSTRUCTED_DIR, feed_time, feed)
            message = _feed_message(feed_time, entity_field, group, raw_field)
            if message is not None:
                if path.exists():
                    files_existing += 1
                elif dry_run:
                    files_written += 1
                elif rawfiles.write_atomic(path, message.SerializeToString(deterministic=True)):
                    files_written += 1
                else:
                    files_existing += 1
            if not dry_run:
                inserted += db.insert_documents(
                    target,
                    [{k: v for k, v in doc.items() if k != raw_field} for doc in group],
                )
            if versions % 1000 == 0:
                log.info("%s: %d feed versions so far (up to %s)",
                         legacy_name, versions, feed_time.isoformat())
        log.info(
            "%s -> %s%s: %d feed versions, %d documents (%s), %d .pb files %s, "
            "%d already there",
            legacy_name, name, " (dry run)" if dry_run else "", versions, documents,
            "not inserted" if dry_run else f"{inserted} new",
            files_written, "to write" if dry_run else "written", files_existing,
        )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("step", choices=("rename", "convert"))
    parser.add_argument("--dry-run", action="store_true", help="only count; change nothing")
    args = parser.parse_args()
    client = db.connect()
    try:
        database = client[db.MONGO_DB]
        if args.step == "rename":
            rename(database, args.dry_run)
        else:
            convert(database, args.dry_run)
    finally:
        client.close()


if __name__ == "__main__":
    main()
