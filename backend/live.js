// Live arrivals at each stop, straight from LTC's GTFS-realtime TripUpdates
// feed (not Mongo: the poller only stores each bus's current trip, while the
// feed also predicts the trips buses run next).
//
// The feed is fetched every LIVE_FEED_POLL_INTERVAL_S (LTC publishes every
// 30 s) with If-None-Match, so an unchanged feed is a tiny 304. Each new
// version is decoded once into stop_id -> upcoming visits, shared by every
// request. Stop names, locations and the routes serving each stop come from the
// static GTFS version in effect today.

import GtfsRealtimeBindings from "gtfs-realtime-bindings";
import { currentVersion } from "./map.js";

const { FeedMessage, TripDescriptor, TripUpdate } = GtfsRealtimeBindings.transit_realtime;
const TRIP_CANCELED = TripDescriptor.ScheduleRelationship.CANCELED;
const STOP_SKIPPED = TripUpdate.StopTimeUpdate.ScheduleRelationship.SKIPPED;

const FEED_URL = process.env.TRIP_UPDATES_URL ?? "http://gtfs.ltconline.ca/TripUpdate/TripUpdates.pb";
const POLL_INTERVAL_MS = Number(process.env.LIVE_FEED_POLL_INTERVAL_S ?? 30) * 1000;
const FETCH_TIMEOUT_MS = 20_000;
// Visits shown for a stop: from just passed to this far ahead.
const PAST_MS = 60_000;
const HORIZON_MS = 90 * 60_000;
// On time = within 1 min either way; late past 1 min, very late past 5 min.
const EARLY_S = -60;
const LATE_S = 60;
const VERY_LATE_S = 300;
const SEARCH_LIMIT = 20;

const normRoute = (id) => String(id ?? "").replace(/^0+(?=.)/, "");
const byRoute = (a, b) => a.localeCompare(b, undefined, { numeric: true });
// protobufjs puts defaults (0) on the prototype, so only own fields were sent.
const field = (message, name) => {
  if (!message || !Object.hasOwn(message, name) || message[name] == null) return null;
  const value = message[name];
  return typeof value === "number" ? value : Number(value.toString()); // int64 as Long
};
const iso = (seconds) => (seconds == null ? null : new Date(seconds * 1000).toISOString());

export function punctuality(delaySeconds) {
  if (delaySeconds == null) return "unknown";
  if (delaySeconds < EARLY_S) return "early";
  if (delaySeconds > VERY_LATE_S) return "very-late";
  if (delaySeconds > LATE_S) return "late";
  return "on-time";
}

// {time, scheduledTime, delaySeconds} in epoch seconds, or null. LTC omits
// delay for ~12% of stops; time - scheduledTime always matches it otherwise.
function event(message) {
  if (!message) return null;
  const time = field(message, "time");
  let scheduledTime = field(message, "scheduledTime");
  let delaySeconds = field(message, "delay");
  if (delaySeconds == null && time != null && scheduledTime != null) delaySeconds = time - scheduledTime;
  if (scheduledTime == null && time != null && delaySeconds != null) scheduledTime = time - delaySeconds;
  if (time == null && scheduledTime == null) return null;
  return { time, scheduledTime, delaySeconds };
}

// stop_id -> visits, each {tripId, routeId, vehicleId, ..., arrival, departure}.
function indexFeed(feed) {
  const byStop = new Map();
  const tripIds = new Set();
  for (const entity of feed.entity) {
    const update = entity.tripUpdate;
    if (!update?.trip) continue;
    const trip = update.trip;
    tripIds.add(trip.tripId);
    for (const stop of update.stopTimeUpdate) {
      if (!stop.stopId) continue;
      const visit = {
        tripId: trip.tripId || null,
        routeId: trip.routeId || null,
        vehicleId: update.vehicle?.id || null,
        stopSequence: field(stop, "stopSequence"),
        cancelled: field(trip, "scheduleRelationship") === TRIP_CANCELED,
        skipped: field(stop, "scheduleRelationship") === STOP_SKIPPED,
        arrival: event(stop.arrival),
        departure: event(stop.departure),
      };
      if (!byStop.has(stop.stopId)) byStop.set(stop.stopId, []);
      byStop.get(stop.stopId).push(visit);
    }
  }
  return { byStop, tripIds };
}

export class LiveFeed {
  constructor(db) {
    this.db = db;
    this.etag = null;
    this.byStop = new Map();
    this.trips = new Map(); // trip_id -> {headsign, direction_id}
    this.feedTimestamp = null; // when LTC generated the feed we hold
    this.checkedAt = null; // last successful request (200 or 304)
    this.error = null; // last failure, cleared on success
    this.static = null; // {version, stops, stopsById, routeNames}
    this.timer = null;
  }

  start() {
    const tick = async () => {
      await this.poll();
      this.timer = setTimeout(tick, POLL_INTERVAL_MS);
    };
    tick();
    return this;
  }

  stop() {
    clearTimeout(this.timer);
  }

  async poll() {
    try {
      const headers = this.etag ? { "If-None-Match": this.etag } : {};
      const res = await fetch(FEED_URL, { headers, signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
      if (res.status !== 304) {
        if (!res.ok) throw new Error(`LTC responded ${res.status}`);
        const feed = FeedMessage.decode(new Uint8Array(await res.arrayBuffer()));
        const { byStop, tripIds } = indexFeed(feed);
        const staticData = await this.loadStatic();
        this.trips = await this.loadTrips(staticData.version, tripIds);
        this.byStop = byStop;
        this.feedTimestamp = field(feed.header, "timestamp");
        this.etag = res.headers.get("etag");
      }
      this.checkedAt = new Date();
      this.error = null;
    } catch (error) {
      this.error = error.message;
      console.error(`Live feed: ${error.message}`);
    }
  }

  // Stops and route names of today's static GTFS version, reloaded when it changes.
  async loadStatic() {
    const version = (await currentVersion(this.db))?._id ?? null;
    if (this.static?.version === version) return this.static;
    const [stops, routes] = version
      ? await Promise.all([
          this.db
            .collection("gtfs_stops")
            .find({ version }, { projection: { _id: 0, stop_id: 1, code: 1, name: 1, lat: 1, lon: 1, route_ids: 1 } })
            .toArray(),
          this.db.collection("gtfs_routes").find({ version }, { projection: { _id: 0, route_id: 1, long_name: 1 } }).toArray(),
        ])
      : [[], []];
    const toStop = (s) => ({
      stopId: s.stop_id,
      code: s.code ?? null,
      name: s.name ?? null,
      lat: s.lat,
      lon: s.lon,
      routes: [...new Set((s.route_ids ?? []).map(normRoute))].sort(byRoute),
    });
    const list = stops.map(toStop);
    this.static = {
      version,
      stops: list,
      stopsById: new Map(list.map((s) => [s.stopId, s])),
      routeNames: new Map(routes.map((r) => [normRoute(r.route_id), r.long_name ?? null])),
    };
    return this.static;
  }

  async loadTrips(version, tripIds) {
    if (!version || !tripIds.size) return new Map();
    const trips = await this.db
      .collection("gtfs_trips")
      .find({ version, trip_id: { $in: [...tripIds] } }, { projection: { _id: 0, trip_id: 1, headsign: 1 } })
      .toArray();
    return new Map(trips.map((t) => [t.trip_id, t]));
  }

  status() {
    return {
      feedTimestamp: iso(this.feedTimestamp),
      checkedAt: this.checkedAt?.toISOString() ?? null,
      error: this.error,
    };
  }

  // Stops whose name, code or id matches q, best matches first.
  async search(q) {
    const { stops } = await this.loadStatic();
    const query = q.trim().toLowerCase();
    if (!query) return [];
    const rank = (s) => {
      const name = s.name?.toLowerCase() ?? "";
      if (s.code?.toLowerCase() === query || s.stopId.toLowerCase() === query) return 0;
      if (name.startsWith(query)) return 1;
      if (name.split(/[^a-z0-9]+/).some((word) => word.startsWith(query))) return 2;
      if (name.includes(query) || s.code?.toLowerCase().startsWith(query)) return 3;
      return null;
    };
    return stops
      .map((s) => [rank(s), s])
      .filter(([r]) => r != null)
      .sort(([ra, a], [rb, b]) => ra - rb || (a.name ?? "").localeCompare(b.name ?? ""))
      .slice(0, SEARCH_LIMIT)
      .map(([, s]) => s);
  }

  // The stop, every route serving it, and buses due there (soonest first), or
  // null for an unknown stop.
  async stopDetail(stopId) {
    const { stopsById, routeNames } = await this.loadStatic();
    const stop = stopsById.get(stopId) ?? null;
    const visits = this.byStop.get(stopId) ?? [];
    if (!stop && !visits.length) return null;

    const now = Date.now();
    const arrivals = visits
      .map((v) => {
        const at = v.arrival ?? v.departure;
        const delaySeconds = v.arrival?.delaySeconds ?? v.departure?.delaySeconds ?? null;
        return {
          route: normRoute(v.routeId),
          headsign: this.trips.get(v.tripId)?.headsign ?? null,
          tripId: v.tripId,
          vehicleId: v.vehicleId,
          predictedTime: iso(at?.time),
          scheduledTime: iso(at?.scheduledTime),
          delaySeconds,
          status: punctuality(delaySeconds),
          skipped: v.skipped,
          cancelled: v.cancelled,
          sortTime: (at?.time ?? at?.scheduledTime ?? 0) * 1000,
        };
      })
      .filter((a) => a.sortTime >= now - PAST_MS && a.sortTime <= now + HORIZON_MS)
      .sort((a, b) => a.sortTime - b.sortTime)
      .map(({ sortTime, ...a }) => a);

    const routes = [...new Set([...(stop?.routes ?? []), ...arrivals.map((a) => a.route)])]
      .sort(byRoute)
      .map((route) => ({ route, name: routeNames.get(route) ?? null }));
    return {
      stop: stop ?? { stopId, code: null, name: null, lat: null, lon: null, routes: [] },
      routes,
      arrivals,
      horizonMinutes: HORIZON_MS / 60_000,
      ...this.status(),
    };
  }

  // Every stop as GeoJSON points for the map, with the stop's live deviation:
  // the average delay of the next incoming bus on each route due within the
  // horizon (as the stop panel's "All routes" metric), and its level. Stops
  // with no such bus have avgDelaySec null.
  async stopsOverview() {
    const { stops } = await this.loadStatic();
    const now = Date.now();
    const features = [];
    for (const stop of stops) {
      if (stop.lat == null || stop.lon == null) continue;
      const next = new Map(); // route -> {at, delaySeconds}
      for (const v of this.byStop.get(stop.stopId) ?? []) {
        if (v.cancelled || v.skipped) continue;
        const event = v.arrival ?? v.departure;
        const at = (event?.time ?? event?.scheduledTime ?? 0) * 1000;
        if (at < now || at > now + HORIZON_MS) continue;
        const route = normRoute(v.routeId);
        if (!next.has(route) || at < next.get(route).at) {
          next.set(route, { at, delaySeconds: v.arrival?.delaySeconds ?? v.departure?.delaySeconds ?? null });
        }
      }
      const delays = [...next.values()].map((n) => n.delaySeconds).filter((d) => d != null);
      const avgDelaySec = delays.length ? Math.round(delays.reduce((a, b) => a + b, 0) / delays.length) : null;
      features.push({
        type: "Feature",
        geometry: { type: "Point", coordinates: [stop.lon, stop.lat] },
        properties: {
          stopId: stop.stopId,
          code: stop.code,
          name: stop.name,
          // Comma-separated: map libraries return array properties as JSON strings.
          routes: stop.routes.join(","),
          avgDelaySec,
          absDelaySec: avgDelaySec == null ? null : Math.abs(avgDelaySec),
          level: punctuality(avgDelaySec),
          buses: delays.length,
        },
      });
    }
    return { type: "FeatureCollection", features, ...this.status() };
  }
}
