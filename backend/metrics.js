// Dashboard metrics from the per-vehicle collections (see collector/db.py):
// trip_updates (delays, next stop) and vehicle_observations (positions,
// speed). Delay and speed metrics are Mongo aggregations; bunching compares
// positions, so it runs here. See the README's "Backend metrics" section for
// definitions.
//
// Every metric takes a window: {from, to} pools every poll in that range;
// without either it uses the latest poll. `route` limits it to one route,
// `byRoute` returns it for every route.

const EARLY_S = -60; // more than 1 min early
const LATE_S = 300; // more than 5 min late
const BUNCH_DISTANCE_M = 250;
const MAX_VP_GAP_MS = 120_000; // positions further from a trip update poll than this aren't used

export const normRoute = (id) => String(id ?? "").replace(/^0+(?=.)/, "");
const avg = (xs) => (xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null);
const round = (x, digits = 1) => (x == null ? null : Number(x.toFixed(digits)));
const byRouteNumber = (a, b) => a.route.localeCompare(b.route, undefined, { numeric: true });

// {feedTimestamp: ...} for the window: the range, or the collection's latest poll.
async function timeMatch(db, collection, from, to) {
  if (from || to) {
    const range = {};
    if (from) range.$gte = from;
    if (to) range.$lte = to;
    return { feedTimestamp: range };
  }
  const latest = await db
    .collection(collection)
    .findOne({}, { sort: { feedTimestamp: -1 }, projection: { feedTimestamp: 1 } });
  return { feedTimestamp: latest?.feedTimestamp ?? null };
}

// {from, to, snapshots}: the first and last poll in the window, and how many.
async function pollStats(db, collection, match) {
  const [stats] = await db
    .collection(collection)
    .aggregate([
      { $match: match },
      { $group: { _id: "$feedTimestamp" } },
      { $group: { _id: null, from: { $min: "$_id" }, to: { $max: "$_id" }, snapshots: { $sum: 1 } } },
    ])
    .toArray();
  return { from: stats?.from ?? null, to: stats?.to ?? null, snapshots: stats?.snapshots ?? 0 };
}

// Route numbers with a bus on a trip in the window, in numeric order.
async function routesIn(db, match) {
  const routes = await db.collection("trip_updates").distinct("routeNumber", match);
  return routes.filter(Boolean).sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
}

// A metric computed by one $group per route (or overall): `group` holds the
// accumulators and `values(row)` turns a group (or null) into the result.
function aggregateMetric(collection, filter, group, values) {
  return async (db, { from, to, route, byRoute }) => {
    const match = await timeMatch(db, collection, from, to);
    const scoped = { ...match, ...filter, ...(route != null && { routeNumber: normRoute(route) }) };
    const [stats, rows, routes] = await Promise.all([
      pollStats(db, collection, match),
      db
        .collection(collection)
        .aggregate([{ $match: scoped }, { $group: { _id: byRoute ? "$routeNumber" : null, ...group } }])
        .toArray(),
      byRoute ? routesIn(db, await timeMatch(db, "trip_updates", from, to)) : null,
    ]);
    if (!byRoute) return { ...stats, ...values(rows[0] ?? null) };
    const found = new Map(rows.map((row) => [row._id, row]));
    const all = new Set([...routes, ...found.keys()].filter(Boolean));
    return {
      ...stats,
      routes: [...all].map((r) => ({ route: r, ...values(found.get(r) ?? null) })).sort(byRouteNumber),
    };
  };
}

const delays = { delaySeconds: { $ne: null } };

// --------------------------------------------------------------------------- //
// Bunching
// --------------------------------------------------------------------------- //

function haversineM(lat1, lon1, lat2, lon2) {
  const rad = Math.PI / 180;
  const a =
    Math.sin(((lat2 - lat1) * rad) / 2) ** 2 +
    Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(((lon2 - lon1) * rad) / 2) ** 2;
  return 2 * 6_371_000 * Math.asin(Math.sqrt(a));
}

// Buses within BUNCH_DISTANCE_M of another on the same route and direction.
function bunchedIn(buses) {
  const groups = new Map();
  for (const bus of buses) {
    const key = `${bus.route}|${bus.directionId}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(bus);
  }
  const bunched = [];
  for (const group of groups.values()) {
    for (const bus of group) {
      if (group.some((o) => o !== bus && haversineM(bus.lat, bus.lon, o.lat, o.lon) <= BUNCH_DISTANCE_M)) {
        bunched.push(bus);
      }
    }
  }
  return bunched;
}

// "version|trip id" -> first stop sequence, from each trip's static GTFS version.
async function firstStops(db, docs) {
  const tripsByVersion = new Map();
  for (const { gtfsVersion, tripId } of docs) {
    if (!gtfsVersion || !tripId) continue;
    if (!tripsByVersion.has(gtfsVersion)) tripsByVersion.set(gtfsVersion, new Set());
    tripsByVersion.get(gtfsVersion).add(tripId);
  }
  const first = new Map();
  for (const [version, tripIds] of tripsByVersion) {
    const trips = await db
      .collection("gtfs_trips")
      .find({ version, trip_id: { $in: [...tripIds] } }, { projection: { trip_id: 1, first_stop_sequence: 1 } })
      .toArray();
    for (const trip of trips) first.set(`${version}|${trip.trip_id}`, trip.first_stop_sequence);
  }
  return first;
}

// Positions by poll: [[time ms, Map(vehicle id -> [lon, lat])]], sorted.
async function positionsAround(db, fromMs, toMs, route) {
  const docs = await db
    .collection("vehicle_observations")
    .find(
      {
        feedTimestamp: { $gte: new Date(fromMs - MAX_VP_GAP_MS), $lte: new Date(toMs + MAX_VP_GAP_MS) },
        ...(route != null && { routeNumber: normRoute(route) }),
      },
      { projection: { _id: 0, feedTimestamp: 1, vehicleId: 1, "location.coordinates": 1 } },
    )
    .toArray();
  const polls = new Map();
  for (const doc of docs) {
    const t = doc.feedTimestamp.getTime();
    if (!polls.has(t)) polls.set(t, new Map());
    polls.get(t).set(doc.vehicleId, doc.location.coordinates);
  }
  return [...polls].sort((a, b) => a[0] - b[0]);
}

// The positions poll nearest `t`, if within MAX_VP_GAP_MS.
function nearestPositions(positions, t) {
  let low = 0;
  let high = positions.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (positions[mid][0] < t) low = mid + 1;
    else high = mid;
  }
  let best = null;
  for (const i of [low - 1, low]) {
    const poll = positions[i];
    if (poll && Math.abs(poll[0] - t) <= MAX_VP_GAP_MS && (!best || Math.abs(poll[0] - t) < Math.abs(best[0] - t))) {
      best = poll;
    }
  }
  return best?.[1] ?? new Map();
}

// active / bunched buses, averaged over the trip update polls in the window
// (polls without the route's buses count as 0).
async function vehicles(db, { from, to, route, byRoute }) {
  const match = await timeMatch(db, "trip_updates", from, to);
  const stats = await pollStats(db, "trip_updates", match);
  const docs = await db
    .collection("trip_updates")
    .find(
      { ...match, ...(route != null && { routeNumber: normRoute(route) }) },
      {
        projection: {
          _id: 0,
          feedTimestamp: 1,
          vehicleId: 1,
          routeNumber: 1,
          directionId: 1,
          tripId: 1,
          gtfsVersion: 1,
          "nextStop.stopSequence": 1,
        },
      },
    )
    .toArray();
  if (!docs.length || !stats.snapshots) {
    const empty = { active: stats.snapshots ? 0 : null, bunched: stats.snapshots ? 0 : null };
    return byRoute ? { ...stats, routes: [] } : { ...stats, ...empty };
  }

  const [first, positions] = await Promise.all([
    firstStops(db, docs),
    positionsAround(db, stats.from.getTime(), stats.to.getTime(), byRoute ? null : route),
  ]);
  const polls = new Map();
  for (const doc of docs) {
    const t = doc.feedTimestamp.getTime();
    if (!polls.has(t)) polls.set(t, []);
    polls.get(t).push(doc);
  }

  // route -> {active, bunched} totals over all polls
  const totals = new Map();
  const add = (r, field, n) => {
    if (!totals.has(r)) totals.set(r, { active: 0, bunched: 0 });
    totals.get(r)[field] += n;
  };
  for (const [t, pollDocs] of polls) {
    const located = nearestPositions(positions, t);
    const buses = [];
    for (const doc of pollDocs) {
      add(doc.routeNumber, "active", 1);
      const coordinates = located.get(doc.vehicleId);
      const firstStop = first.get(`${doc.gtfsVersion}|${doc.tripId}`);
      const stopSequence = doc.nextStop?.stopSequence;
      if (!coordinates || doc.directionId == null) continue;
      if (firstStop != null && stopSequence != null && stopSequence <= firstStop) continue; // not started
      buses.push({ route: doc.routeNumber, directionId: doc.directionId, lon: coordinates[0], lat: coordinates[1] });
    }
    for (const bus of bunchedIn(buses)) add(bus.route, "bunched", 1);
  }

  const perPoll = ({ active, bunched }) => ({
    active: round(active / stats.snapshots),
    bunched: round(bunched / stats.snapshots),
  });
  if (byRoute) {
    return { ...stats, routes: [...totals].map(([r, t]) => ({ route: r, ...perPoll(t) })).sort(byRouteNumber) };
  }
  const sum = { active: 0, bunched: 0 };
  for (const t of totals.values()) {
    sum.active += t.active;
    sum.bunched += t.bunched;
  }
  return { ...stats, ...perPoll(sum) };
}

// --------------------------------------------------------------------------- //
// Metrics
// --------------------------------------------------------------------------- //

// metric -> async (db, {from, to, route, byRoute}) => {from, to, snapshots,
// ...values} or, with byRoute, {from, to, snapshots, routes: [{route, ...values}]}
export const METRICS = {
  // Buses on a trip that report a speed (~half of LTC's).
  speed: aggregateMetric(
    "vehicle_observations",
    { tripId: { $ne: null }, speedMetersPerSecond: { $ne: null } },
    { avgSpeed: { $avg: "$speedMetersPerSecond" }, samples: { $sum: 1 } },
    (row) => ({ avgSpeedKmh: round(row && row.avgSpeed * 3.6), samples: row?.samples ?? 0 }),
  ),

  deviation: aggregateMetric(
    "trip_updates",
    delays,
    {
      avgDelay: { $avg: "$delaySeconds" },
      avgAbsDelay: { $avg: { $abs: "$delaySeconds" } },
      samples: { $sum: 1 },
    },
    (row) => ({
      avgDelaySec: round(row?.avgDelay ?? null),
      avgAbsDelaySec: round(row?.avgAbsDelay ?? null),
      samples: row?.samples ?? 0,
    }),
  ),

  punctuality: aggregateMetric(
    "trip_updates",
    delays,
    {
      early: { $sum: { $cond: [{ $lt: ["$delaySeconds", EARLY_S] }, 1, 0] } },
      late: { $sum: { $cond: [{ $gt: ["$delaySeconds", LATE_S] }, 1, 0] } },
      samples: { $sum: 1 },
    },
    (row) => {
      const samples = row?.samples ?? 0;
      const pct = (n) => (samples ? round((100 * n) / samples) : null);
      return {
        earlyPct: pct(row?.early),
        onTimePct: pct(samples - (row?.early ?? 0) - (row?.late ?? 0)),
        latePct: pct(row?.late),
        samples,
      };
    },
  ),

  vehicles,
};
