import { Suspense } from "react";
import Link from "next/link";
import { connection } from "next/server";
import { DELAY_COLOURS, NO_DATA_COLOUR, delayDomain, formatDelay } from "./colours";
import RouteMap from "./RouteMap";

const BACKEND_URL = process.env.BACKEND_URL ?? "http://localhost:3000";

const RANGES = [
  { key: "1h", label: "Last hour", ms: 3600_000 },
  { key: "3h", label: "3 hours", ms: 3 * 3600_000 },
  { key: "24h", label: "24 hours", ms: 24 * 3600_000 },
];

// GeoJSON route lines with average delays, or null if it couldn't be loaded.
async function getRoutes(from, to) {
  try {
    const query = new URLSearchParams({ from: from.toISOString(), to: to.toISOString() });
    const res = await fetch(`${BACKEND_URL}/map/routes?${query}`);
    return res.ok ? await res.json() : null;
  } catch {
    return null;
  }
}

function Legend({ domain }) {
  return (
    <div className="legend">
      <div className="legend-title">Average delay</div>
      {domain && (
        <>
          <div
            className="legend-bar"
            style={{ background: `linear-gradient(to right, ${DELAY_COLOURS.join(", ")})` }}
          />
          <div className="legend-scale">
            <span>{formatDelay(domain[0])}</span>
            <span>{formatDelay(domain[1])}</span>
          </div>
        </>
      )}
      <div className="legend-no-data">
        <span style={{ borderColor: NO_DATA_COLOUR }} />
        No data
      </div>
    </div>
  );
}

function summary(routes, range) {
  const withData = routes.features.filter((f) => f.properties.avgDelaySec != null);
  if (!withData.length) return `${routes.features.length} routes · no delay data for the ${range.label.toLowerCase()}`;
  const worst = withData.reduce((a, b) => (b.properties.avgDelaySec > a.properties.avgDelaySec ? b : a));
  return `${routes.features.length} routes · most delayed: route ${worst.properties.route} (${formatDelay(
    worst.properties.avgDelaySec,
  )})`;
}

async function MapView({ searchParams }) {
  await connection(); // always render with the latest data
  const query = await searchParams;
  const range = RANGES.find((r) => r.key === query.range) ?? RANGES[0];
  const to = new Date();
  const routes = await getRoutes(new Date(to - range.ms), to);

  return (
    <>
      <div className="toolbar map-toolbar">
        <p className="muted">
          {routes == null
            ? "Couldn't load route data."
            : routes.features.length
              ? summary(routes, range)
              : "No routes yet: the static GTFS hasn't been imported."}
        </p>
        {RANGES.map((r) => (
          <Link key={r.key} href={{ query: { range: r.key } }} className={`pill${r === range ? " active" : ""}`}>
            {r.label}
          </Link>
        ))}
      </div>
      <div className="map-wrap">
        <RouteMap routes={routes ?? { type: "FeatureCollection", features: [] }} />
        <Legend domain={routes && delayDomain(routes.features)} />
      </div>
    </>
  );
}

export default function MapPage({ searchParams }) {
  return (
    <>
      <h1 className="page-title">Route map</h1>
      <Suspense fallback={<div className="muted">Loading…</div>}>
        <MapView searchParams={searchParams} />
      </Suspense>
    </>
  );
}
