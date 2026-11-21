import express from "express";
import { MongoClient } from "mongodb";
import { routeMap } from "./map.js";
import { METRICS } from "./metrics.js";

const MONGO_URI = process.env.MONGO_URI ?? "mongodb://localhost:27017";
const MONGO_DB = process.env.MONGO_DB ?? "ltc";
const PORT = Number(process.env.PORT ?? 3000);

// The driver reconnects on its own once connected; if Mongo is unreachable at
// startup, connect() throws and the container restarts.
const client = new MongoClient(MONGO_URI, { serverSelectionTimeoutMS: 10_000 });
await client.connect();
const db = client.db(MONGO_DB);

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

const server = app.listen(PORT, () => console.log(`Listening on port ${PORT}`));

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => server.close(() => client.close()));
}
