import { Suspense } from "react";
import Link from "next/link";
import { connection } from "next/server";
import { getMetrics } from "../metrics/cards";
import { RANGES, pickRange, rangeQuery } from "../ranges";
import OnTimeChart from "./OnTimeChart";

async function Chart({ searchParams }) {
  await connection(); // always render with the latest data
  const range = pickRange((await searchParams).range);
  const query = rangeQuery(range);
  const [overall, byRoute] = await Promise.all([
    getMetrics(`punctuality?${query}`),
    getMetrics(`punctuality/routes?${query}`),
  ]);
  const routes = (byRoute?.routes ?? []).filter((r) => r.samples > 0);
  const missing = (byRoute?.routes.length ?? 0) - routes.length;

  return (
    <>
      <div className="toolbar map-toolbar">
        <p className="muted">
          {byRoute == null
            ? "Couldn't load on-time data."
            : `On time = 1 min early to 5 min late${missing ? ` · ${missing} routes without delay data` : ""}`}
        </p>
        {RANGES.map((r) => (
          <Link key={r.key} href={{ query: { range: r.key } }} className={`pill${r === range ? " active" : ""}`}>
            {r.label}
          </Link>
        ))}
      </div>
      {routes.length ? (
        <OnTimeChart routes={routes} overall={overall?.onTimePct ?? null} />
      ) : (
        byRoute != null && <p className="muted">No buses reported delays in this range.</p>
      )}
    </>
  );
}

export default function OnTimePage({ searchParams }) {
  return (
    <>
      <h1 className="page-title">On-time by route</h1>
      <Suspense fallback={<div className="muted">Loading…</div>}>
        <Chart searchParams={searchParams} />
      </Suspense>
    </>
  );
}
