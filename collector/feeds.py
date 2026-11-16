"""Parse LTC's GTFS-realtime protobufs and turn them into MongoDB documents.

Each feed version becomes one document per vehicle. The fields we query are
plain BSON (see db.py for the schema), and the vehicle's untrimmed protobuf
message is kept alongside as bytes (`rawTripUpdate` / `rawVehiclePosition`)
in case a field we don't break out yet is needed later.

* TripUpdates -- the raw feed is ~3.8 MB/poll: ~1,500 trips, most with no bus
  assigned yet. A bus usually has two trips: the one it is on and its next
  one, which hasn't started and only holds predictions. We keep only the
  current trip per bus, but keep every one of its stop_time_updates: LTC lists
  the stops still ahead and usually drops passed ones, and stops are ~50 s
  apart, so a bus often passes several between polls. Stop-by-stop history
  has to be rebuilt across polls from these lists.
* VehiclePositions -- TripUpdates has no location or speed. Every vehicle with
  a valid position is kept.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from google.transit import gtfs_realtime_pb2 as gtfs

SKIPPED = gtfs.TripUpdate.StopTimeUpdate.SKIPPED
STALE_S = 120  # a prediction this far in the past means the stop was passed

# vehicle id -> (trip id, current stop sequence), from VehiclePositions
VehicleTrips = dict[str, tuple[str, int | None]]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def parse_feed(raw: bytes) -> gtfs.FeedMessage:
    feed = gtfs.FeedMessage()
    feed.ParseFromString(raw)
    return feed


def feed_time(feed: gtfs.FeedMessage) -> datetime:
    """The feed header timestamp as an aware UTC datetime."""
    return _utc(feed.header.timestamp)


def _utc(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def _optional(message, field: str):
    """The field's value, or None if it isn't set (instead of the proto default)."""
    return getattr(message, field) if message.HasField(field) else None


def _optional_time(message, field: str) -> datetime | None:
    return _utc(getattr(message, field)) if message.HasField(field) else None


def route_number(route_id: str) -> str:
    """Route id without zero padding: LTC sends "02", people say "2".

    Matches normRoute in backend/metrics.js.
    """
    return re.sub(r"^0+(?=.)", "", route_id)


def _stop_event(
    stop_update: gtfs.TripUpdate.StopTimeUpdate,
) -> gtfs.TripUpdate.StopTimeEvent:
    return stop_update.arrival if stop_update.HasField("arrival") else stop_update.departure


# --------------------------------------------------------------------------- #
# TripUpdates
# --------------------------------------------------------------------------- #

def _has_left(stop_update: gtfs.TripUpdate.StopTimeUpdate, now: int) -> bool:
    """True if the bus left this stop more than STALE_S ago.

    Uses the departure time, so a bus holding at a timing point (arrived long
    ago, leaving soon) is still at that stop.
    """
    leaves = stop_update.departure if stop_update.departure.time else _stop_event(stop_update)
    return leaves.time < now - STALE_S


def _next_stop(
    trip_update: gtfs.TripUpdate, now: int, current_stop_sequence: int | None
) -> gtfs.TripUpdate.StopTimeUpdate | None:
    """The stop the vehicle is heading to.

    LTC's feed can keep stops the bus already passed at the front of the list,
    and detoured stops come through as SKIPPED with no times. So: the first
    timed, non-skipped stop the bus hasn't left, and not before
    VehiclePositions' current_stop_sequence when we have a reliable one. The
    VehiclePositions fetch can be up to a poll older than this feed, so its
    sequence is only a lower bound.
    """
    for stop_update in trip_update.stop_time_update:
        if stop_update.schedule_relationship == SKIPPED or not _stop_event(stop_update).time:
            continue
        if current_stop_sequence is not None and stop_update.stop_sequence < current_stop_sequence:
            continue
        if _has_left(stop_update, now):
            continue
        return stop_update
    return None


def select_current_trips(
    feed: gtfs.FeedMessage, vehicle_trips: VehicleTrips | None = None
) -> dict[str, tuple[gtfs.TripUpdate, gtfs.TripUpdate.StopTimeUpdate]]:
    """Map vehicle id -> (current TripUpdate, its next stop).

    The feed often assigns a vehicle both its current trip and its next one
    (and sometimes a just-finished one), so the VehiclePositions trip wins;
    without it, the trip with the soonest upcoming stop does.
    """
    now = feed.header.timestamp
    vehicle_trips = vehicle_trips or {}

    # vehicle id -> (rank, TripUpdate, next stop); lowest rank wins
    best_by_vehicle: dict[
        str, tuple[tuple, gtfs.TripUpdate, gtfs.TripUpdate.StopTimeUpdate]
    ] = {}
    for entity in feed.entity:
        if not entity.HasField("trip_update"):
            continue
        trip_update = entity.trip_update
        vehicle_id = trip_update.vehicle.id
        if not vehicle_id:
            continue
        position_trip_id, position_stop_sequence = vehicle_trips.get(
            vehicle_id, (None, None)
        )
        is_position_trip = trip_update.trip.trip_id == position_trip_id
        next_stop = _next_stop(
            trip_update, now, position_stop_sequence if is_position_trip else None
        )
        if next_stop is None:
            continue
        rank = (not is_position_trip, _stop_event(next_stop).time)
        if vehicle_id not in best_by_vehicle or rank < best_by_vehicle[vehicle_id][0]:
            best_by_vehicle[vehicle_id] = (rank, trip_update, next_stop)
    return {
        vehicle_id: (trip_update, next_stop)
        for vehicle_id, (_, trip_update, next_stop) in best_by_vehicle.items()
    }


def _event_doc(event: gtfs.TripUpdate.StopTimeEvent) -> dict:
    """A stop's arrival or departure.

    LTC omits `delay` for ~12% of stops but sends `scheduled_time` for nearly
    all, and time - scheduled_time always equals delay when both are present,
    so delaySeconds falls back to that. None means unknown, never 0.
    """
    time = _optional(event, "time")
    scheduled_time = _optional(event, "scheduled_time")
    delay = _optional(event, "delay")
    if delay is None and time is not None and scheduled_time is not None:
        delay = time - scheduled_time
    return {
        "time": _utc(time) if time is not None else None,
        "scheduledTime": _utc(scheduled_time) if scheduled_time is not None else None,
        "delaySeconds": delay,
    }


def _stop_doc(stop_update: gtfs.TripUpdate.StopTimeUpdate) -> dict:
    return {
        "stopSequence": _optional(stop_update, "stop_sequence"),
        "stopId": stop_update.stop_id or None,
        "scheduleRelationship": gtfs.TripUpdate.StopTimeUpdate.ScheduleRelationship.Name(
            stop_update.schedule_relationship
        ),
        "arrival": _event_doc(stop_update.arrival) if stop_update.HasField("arrival") else None,
        "departure": (
            _event_doc(stop_update.departure) if stop_update.HasField("departure") else None
        ),
    }


def stop_delay(stop: dict) -> int | None:
    """Departure delay, else arrival delay: at timing points a bus can arrive
    late but leave on time, and on-time is measured on departure."""
    for event in (stop["departure"], stop["arrival"]):
        if event is not None and event["delaySeconds"] is not None:
            return event["delaySeconds"]
    return None


def trip_update_documents(
    feed: gtfs.FeedMessage, vehicle_trips: VehicleTrips | None = None
) -> list[dict]:
    """One document per bus: its current trip (see select_current_trips)."""
    received = feed_time(feed)
    return [
        trip_update_document(received, vehicle_id, trip_update, next_stop)
        for vehicle_id, (trip_update, next_stop) in select_current_trips(
            feed, vehicle_trips
        ).items()
    ]


def trip_update_document(
    received: datetime,
    vehicle_id: str,
    trip_update: gtfs.TripUpdate,
    next_stop: gtfs.TripUpdate.StopTimeUpdate,
) -> dict:
    trip = trip_update.trip
    next_stop_doc = _stop_doc(next_stop)
    return {
        "feedTimestamp": received,
        "updateTimestamp": _optional_time(trip_update, "timestamp"),
        "vehicleId": vehicle_id,
        "vehicleLabel": trip_update.vehicle.label or None,
        "tripId": trip.trip_id or None,
        "routeId": trip.route_id or None,
        "routeNumber": route_number(trip.route_id) if trip.route_id else None,
        "startDate": trip.start_date or None,
        "startTime": trip.start_time or None,
        "directionId": _optional(trip, "direction_id"),
        "shapeId": trip_update.trip_properties.shape_id or None,
        "headsign": trip_update.trip_properties.trip_headsign or None,
        "nextStop": next_stop_doc,
        "delaySeconds": stop_delay(next_stop_doc),
        "stopTimeUpdates": [_stop_doc(stop) for stop in trip_update.stop_time_update],
        "rawTripUpdate": trip_update.SerializeToString(),
    }


# --------------------------------------------------------------------------- #
# VehiclePositions
# --------------------------------------------------------------------------- #

def _has_valid_position(vehicle: gtfs.VehiclePosition) -> bool:
    if not vehicle.HasField("position"):
        return False
    position = vehicle.position
    return -90 <= position.latitude <= 90 and -180 <= position.longitude <= 180


def vehicle_position_documents(feed: gtfs.FeedMessage) -> list[dict]:
    """One document per vehicle with a valid position."""
    received = feed_time(feed)
    documents = []
    for entity in feed.entity:
        vehicle = entity.vehicle
        if (
            not entity.HasField("vehicle")
            or not vehicle.vehicle.id
            or not _has_valid_position(vehicle)
        ):
            continue
        trip = vehicle.trip
        position = vehicle.position
        documents.append({
            "feedTimestamp": received,
            "positionTimestamp": _optional_time(vehicle, "timestamp"),
            "vehicleId": vehicle.vehicle.id,
            "vehicleLabel": vehicle.vehicle.label or None,
            "tripId": trip.trip_id or None,
            "routeId": trip.route_id or None,
            "routeNumber": route_number(trip.route_id) if trip.route_id else None,
            "startDate": trip.start_date or None,
            "directionId": _optional(trip, "direction_id"),
            "location": {
                "type": "Point",
                "coordinates": [position.longitude, position.latitude],
            },
            "bearing": _optional(position, "bearing"),
            # LTC reports whole mph (steps of 0.447 m/s) for ~half the buses.
            "speedMetersPerSecond": _optional(position, "speed"),
            "currentStopSequence": _optional(vehicle, "current_stop_sequence"),
            "currentStopId": vehicle.stop_id or None,
            "currentStatus": (
                gtfs.VehiclePosition.VehicleStopStatus.Name(vehicle.current_status)
                if vehicle.HasField("current_status")
                else None
            ),
            "occupancyStatus": (
                gtfs.VehiclePosition.OccupancyStatus.Name(vehicle.occupancy_status)
                if vehicle.HasField("occupancy_status")
                else None
            ),
            "occupancyPercentage": _optional(vehicle, "occupancy_percentage"),
            "rawVehiclePosition": vehicle.SerializeToString(),
        })
    return documents


def vehicle_trips(feed: gtfs.FeedMessage) -> VehicleTrips:
    """Map vehicle id -> (trip id, current stop sequence) for select_current_trips.

    The stop sequence is only used when LTC also sends current_status: without
    it (most vehicles), current_stop_sequence is often several stops ahead of
    the bus, sometimes past the trip's last stop.
    """
    return {
        entity.vehicle.vehicle.id: (
            entity.vehicle.trip.trip_id,
            entity.vehicle.current_stop_sequence
            if entity.vehicle.HasField("current_stop_sequence")
            and entity.vehicle.HasField("current_status")
            else None,
        )
        for entity in feed.entity
        if entity.HasField("vehicle") and entity.vehicle.vehicle.id
    }
