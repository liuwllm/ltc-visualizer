import express from "express";
import { MongoClient } from "mongodb";
import { LiveFeed } from "./live.js";
import { routeMap } from "./map.js";
import { METRICS } from "./metrics.js";
import { FEEDS, listDays, listFiles, readFeed } from "./raw.js";

const MONGO_URI = process.env.MONGO_URI ?? "mongodb://localhost:27017";
const MONGO_DB = process.env.MONGO_DB ?? "ltc";
const PORT = Number(process.env.PORT ?? 3000);

// The driver reconnects on its own once connected; if Mongo is unreachable at
// startup, connect() throws and the container restarts.
const client = new MongoClient(MONGO_URI, { serverSelectionTimeoutMS: 10_000 });
await client.connect();
const db = client.db(MONGO_DB);

const live = new LiveFeed(db).start();

const app = express();

app.get("/health", async (req, res) => {
  await db.command({ ping: 1 });
  res.json({ ok: true });
});

// {from, to} from ?from=&to= (each optional), or null after sending a
// 404 (unknown metric) or 400 (bad date).
function parseQuery(req, res) {
  if (!Object.hasOwn(METRICS, req.params.metric)) {
    res.status(404).json({ error: `unknown metric ${req.params.metric}` });
    return null;
  }
  const [from, to] = [req.query.from, req.query.to].map((d) => (d ? new Date(d) : undefined));
  if ([from, to].some((d) => d && isNaN(d))) {
    res.status(400).json({ error: "invalid from/to date" });
    return null;
  }
  return { from, to };
}

// GET /metrics/<metric>/routes[?from=ISO&to=ISO]: the metric for every route.
app.get("/metrics/:metric/routes", async (req, res) => {
  const range = parseQuery(req, res);
  if (!range) return;
  const { metric } = req.params;
  res.json({ metric, ...(await METRICS[metric](db, { ...range, byRoute: true })) });
});

// GET /metrics/<metric>[/<routeId>][?from=ISO&to=ISO]; latest poll without a range.
app.get("/metrics/:metric{/:routeId}", async (req, res) => {
  const range = parseQuery(req, res);
  if (!range) return;
  const { metric, routeId } = req.params;
  res.json({ metric, route: routeId ?? null, ...(await METRICS[metric](db, { ...range, route: routeId })) });
});

// GET /map/routes[?from=ISO&to=ISO]: GeoJSON route lines with each route's
// average delay over the range (default: the last hour).
app.get("/map/routes", async (req, res) => {
  const [from, to] = [req.query.from, req.query.to].map((d) => (d ? new Date(d) : undefined));
  if ([from, to].some((d) => d && isNaN(d))) {
    res.status(400).json({ error: "invalid from/to date" });
    return;
  }
  res.json(await routeMap(db, from, to));
});

// GET /stops?q=<text>: stops whose name, code or id matches, best first.
app.get("/stops", async (req, res) => {
  res.json({ stops: await live.search(String(req.query.q ?? "")) });
});

// GET /live/stops: every stop as GeoJSON with its live deviation (average
// delay of the next bus on each route), for the real-time map.
app.get("/live/stops", async (req, res) => {
  res.json(await live.stopsOverview());
});

// GET /stops/<stopId>: the stop, the routes serving it, and live arrivals
// (predicted vs scheduled) from LTC's TripUpdates feed, refreshed every 30 s.
app.get("/stops/:stopId", async (req, res) => {
  const detail = await live.stopDetail(req.params.stopId);
  if (!detail) {
    res.status(404).json({ error: `unknown stop ${req.params.stopId}` });
    return;
  }
  res.json(detail);
});

// GET /raw/days: UTC days with raw or reconstructed feed files, newest first.
app.get("/raw/days", async (req, res) => {
  res.json({ days: await listDays() });
});

// GET /raw/files?date=YYYY-MM-DD[&feed=trip_updates|vehicle_positions]: the
// raw and reconstructed files of that UTC day, oldest first.
app.get("/raw/files", async (req, res) => {
  const feed = req.query.feed || undefined;
  if (feed && !FEEDS.includes(feed)) {
    res.status(400).json({ error: `unknown feed ${feed}` });
    return;
  }
  const files = await listFiles(String(req.query.date ?? ""), feed);
  if (!files) {
    res.status(400).json({ error: "date must be YYYY-MM-DD" });
    return;
  }
  res.json({ files });
});

// GET /raw/files/<raw|reconstructed>/<name>: one file, decoded to JSON.
app.get("/raw/files/:source/:name", async (req, res) => {
  const { source, name } = req.params;
  try {
    const file = await readFeed(source, name);
    if (!file) {
      res.status(404).json({ error: `no ${source} file ${name}` });
      return;
    }
    res.json(file);
  } catch (err) {
    if (!(err instanceof SyntaxError)) throw err;
    res.status(422).json({ error: err.message });
  }
});

const server = app.listen(PORT, () => console.log(`Listening on port ${PORT}`));

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => {
    live.stop();
    server.close(() => client.close());
  });
}
