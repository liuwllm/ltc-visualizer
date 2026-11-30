// Route lines for the map, coloured by delay.
//
// Shapes come from the static GTFS; delays from the per-vehicle trip_updates
// collection, aggregated in Mongo (delaySeconds is plain BSON there).

const DEFAULT_WINDOW_MS = 60 * 60 * 1000; // last hour

const normRoute = (id) => String(id ?? "").replace(/^0+(?=.)/, "");
const today = () => new Date().toISOString().slice(0, 10).replaceAll("-", "");

// The static GTFS version in effect today, else the one seen most recently
// (LTC publishes versions before they take effect).
export async function currentVersion(db) {
  const versions = db.collection("gtfs_versions");
  const date = today();
  return (
    (await versions.findOne({ start_date: { $lte: date }, end_date: { $gte: date } }, { sort: { first_seen_at: -1 } })) ??
    (await versions.findOne({}, { sort: { last_seen_at: -1 } }))
  );
}

// routeNumber -> {avgDelaySec, samples, buses} over [from, to].
async function delaysByRoute(db, from, to) {
  const rows = await db
    .collection("trip_updates")
    .aggregate([
      { $match: { feedTimestamp: { $gte: from, $lte: to }, delaySeconds: { $ne: null } } },
      {
        $group: {
          _id: "$routeNumber",
          avgDelaySec: { $avg: "$delaySeconds" },
          samples: { $sum: 1 },
          buses: { $addToSet: "$vehicleId" },
        },
      },
    ])
    .toArray();
  return new Map(
    rows.map((r) => [r._id, { avgDelaySec: Math.round(r.avgDelaySec), samples: r.samples, buses: r.buses.length }]),
  );
}

// GeoJSON FeatureCollection: one MultiLineString per route (all its shapes),
// with properties {route, name, color, avgDelaySec, samples, buses}. Delay
// fields are null for routes with no data in the window.
export async function routeMap(db, from, to) {
  to ??= new Date();
  from ??= new Date(to - DEFAULT_WINDOW_MS);
  const version = await currentVersion(db);
  const window = { from, to, gtfsVersion: version?._id ?? null };
  if (!version) return { type: "FeatureCollection", features: [], ...window };

  const [routes, shapesByRoute, delays] = await Promise.all([
    db.collection("gtfs_routes").find({ version: version._id }).toArray(),
    db
      .collection("gtfs_trips")
      .aggregate([
        { $match: { version: version._id, shape_id: { $ne: null } } },
        { $group: { _id: "$route_id", shapeIds: { $addToSet: "$shape_id" } } },
      ])
      .toArray(),
    delaysByRoute(db, from, to),
  ]);
  const shapeIds = shapesByRoute.flatMap((r) => r.shapeIds);
  const shapes = new Map(
    (
      await db
        .collection("gtfs_shapes")
        .find({ version: version._id, shape_id: { $in: shapeIds } }, { projection: { shape_id: 1, points: 1 } })
        .toArray()
    ).map((s) => [s.shape_id, s.points]),
  );
  const routeInfo = new Map(routes.map((r) => [r.route_id, r]));

  const features = shapesByRoute
    .map(({ _id: routeId, shapeIds }) => {
      const route = normRoute(routeId);
      const info = routeInfo.get(routeId);
      const delay = delays.get(route);
      const lines = shapeIds.map((id) => shapes.get(id)).filter((points) => points?.length > 1);
      return {
        type: "Feature",
        geometry: { type: "MultiLineString", coordinates: lines },
        properties: {
          route,
          name: info?.long_name ?? null,
          avgDelaySec: delay?.avgDelaySec ?? null,
          samples: delay?.samples ?? 0,
          buses: delay?.buses ?? 0,
        },
      };
    })
    .filter((f) => f.geometry.coordinates.length)
    .sort((a, b) => a.properties.route.localeCompare(b.properties.route, undefined, { numeric: true }));
  return { type: "FeatureCollection", features, ...window };
}
