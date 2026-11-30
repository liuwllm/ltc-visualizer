"use client";

import { useEffect, useState } from "react";
import { MdArrowBack, MdSearch } from "react-icons/md";
import { formatDelay } from "./colours";

// The backend re-reads LTC's feed every 30 s; asking it more often is cheap
// (in memory) and picks up a new feed version sooner.
const REFRESH_MS = 10_000;
const STALE_MS = 2 * 60_000; // warn when the feed we have is older than this
const NEXT_PER_ROUTE = 3;
const TIME_ZONE = "America/Toronto";

const STATUS_LABELS = {
  early: "Over 1 min early",
  "on-time": "Within 1 min",
  late: "Over 1 min late",
  "very-late": "Over 5 min late",
  unknown: "No estimate",
};

// How early or late a bus is, for colours and counts: on time = within 1 min
// either way; past 1 min late is late (orange), past 5 min very late (red).
const deviationLevel = (delaySeconds) => {
  if (delaySeconds == null) return "unknown";
  if (delaySeconds < -60) return "early";
  if (delaySeconds > 300) return "very-late";
  if (delaySeconds > 60) return "late";
  return "on-time";
};
const arrivalTime = (a) => new Date(a.predictedTime ?? a.scheduledTime);

// Each route's next incoming bus: the first one not yet past the stop that
// isn't cancelled or skipping it, or null.
const nextBus = (route, now) => route.arrivals.find((a) => !a.cancelled && !a.skipped && arrivalTime(a) >= now) ?? null;

// Deviation of the next bus on each of routes: average delay and how many are
// early / on time / late. Buses without an estimate are left out.
function summarize(routes, now) {
  const delays = routes.map((r) => nextBus(r, now)?.delaySeconds).filter((d) => d != null);
  const counts = { early: 0, "on-time": 0, late: 0 };
  for (const d of delays) {
    const level = deviationLevel(d);
    counts[level === "very-late" ? "late" : level] += 1;
  }
  return {
    routes: routes.length,
    estimated: delays.length,
    avgDelaySec: delays.length ? Math.round(delays.reduce((a, b) => a + b, 0) / delays.length) : null,
    counts,
  };
}

// action: a control beside the title. children: shown under the title.
function StopMetric({ title, summary, empty, action, children }) {
  const status = deviationLevel(summary.avgDelaySec);
  return (
    <section className="stop-metric">
      <div className="stop-metric-head">
        <h4>{title}</h4>
        {action}
      </div>
      {children}
      {summary.avgDelaySec == null ? (
        <p className="muted stop-metric-empty">{empty}</p>
      ) : (
        <>
          <div className={`stop-metric-value status-${status}`}>
            {summary.avgDelaySec === 0 ? "On time" : formatDelay(summary.avgDelaySec)}
            <span className="stop-metric-unit"> on average</span>
          </div>
          <div className="stop-metric-counts">
            <span className="deviation deviation-early">{summary.counts.early} early</span>
            <span className="deviation deviation-on-time">{summary.counts["on-time"]} on time</span>
            <span className="deviation deviation-late">{summary.counts.late} late</span>
          </div>
          <p className="muted stop-metric-note">
            Next bus on {summary.estimated} of {summary.routes} route{summary.routes === 1 ? "" : "s"}
          </p>
        </>
      )}
    </section>
  );
}

function clockTime(iso) {
  return new Date(iso).toLocaleTimeString("en-CA", { hour: "numeric", minute: "2-digit", timeZone: TIME_ZONE });
}

function dueIn(iso, now) {
  const minutes = Math.round((new Date(iso) - now) / 60_000);
  if (minutes < 0) return "Just left";
  if (minutes === 0) return "Due";
  return `${minutes} min`;
}

function ago(iso, now) {
  const seconds = Math.max(0, Math.round((now - new Date(iso)) / 1000));
  return seconds < 90 ? `${seconds} s ago` : `${Math.round(seconds / 60)} min ago`;
}

function useNow(intervalMs = 1000) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(id);
  }, [intervalMs]);
  return now;
}

// Stop search results for q, or null while there's nothing to show.
function useStopSearch(q) {
  const [results, setResults] = useState(null);
  useEffect(() => {
    const query = q.trim();
    if (!query) return;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const res = await fetch(`/api/stops?${new URLSearchParams({ q: query })}`, { signal: controller.signal });
        setResults(res.ok ? (await res.json()).stops : { error: true });
      } catch (error) {
        if (error.name !== "AbortError") setResults({ error: true });
      }
    }, 200);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [q]);
  return q.trim() ? results : null;
}

// Live detail for one stop, refreshed every REFRESH_MS.
function useStopDetail(stopId) {
  const [state, setState] = useState({ stopId: null, detail: null, error: null });
  useEffect(() => {
    let controller;
    const load = async () => {
      controller?.abort();
      controller = new AbortController();
      try {
        const res = await fetch(`/api/stops/${encodeURIComponent(stopId)}`, { signal: controller.signal });
        const body = await res.json();
        setState(res.ok ? { stopId, detail: body, error: null } : (s) => ({ ...s, stopId, error: body.error }));
      } catch (error) {
        if (error.name !== "AbortError") setState((s) => ({ ...s, stopId, error: "Couldn't reach the server." }));
      }
    };
    load();
    const id = setInterval(load, REFRESH_MS);
    return () => {
      clearInterval(id);
      controller?.abort();
    };
  }, [stopId]);
  return state.stopId === stopId ? state : { detail: null, error: null };
}

function RouteList({ routes }) {
  return <span className="stop-routes">{routes.length ? `Routes ${routes.join(", ")}` : "No routes"}</span>;
}

function Arrival({ arrival, now }) {
  const { predictedTime, scheduledTime, delaySeconds, skipped, cancelled } = arrival;
  const status = deviationLevel(delaySeconds);
  const time = predictedTime ?? scheduledTime;
  const note = cancelled ? "Cancelled" : skipped ? "Skips this stop" : null;
  return (
    <li className={`arrival${note ? " arrival-off" : ""}`}>
      <span className="arrival-due">{dueIn(time, now)}</span>
      <span className="arrival-times">{clockTime(time)}</span>
      <span className="arrival-headsign">
        {[
          scheduledTime && predictedTime && clockTime(scheduledTime) !== clockTime(predictedTime)
            ? `sched. ${clockTime(scheduledTime)}`
            : null,
          arrival.headsign,
        ]
          .filter(Boolean)
          .join(" · ")}
      </span>
      {note ? (
        <span className="deviation deviation-unknown">{note}</span>
      ) : (
        <span className={`deviation deviation-${status}`} title={STATUS_LABELS[status]}>
          {status === "unknown" ? STATUS_LABELS.unknown : delaySeconds === 0 ? "On time" : formatDelay(delaySeconds)}
        </span>
      )}
    </li>
  );
}

function StopDetail({ stopId, now }) {
  const { detail, error } = useStopDetail(stopId);
  const [picked, setPicked] = useState([]);
  if (!detail) return <p className="muted stop-message">{error ?? "Loading live arrivals…"}</p>;

  const byRoute = new Map(detail.routes.map((r) => [r.route, { ...r, arrivals: [] }]));
  for (const arrival of detail.arrivals) byRoute.get(arrival.route)?.arrivals.push(arrival);
  // Routes with a bus coming first, soonest first; then the rest by number.
  const routes = [...byRoute.values()].sort(
    (a, b) =>
      (b.arrivals.length > 0) - (a.arrivals.length > 0) ||
      (a.arrivals[0] && b.arrivals[0]
        ? new Date(a.arrivals[0].predictedTime ?? a.arrivals[0].scheduledTime) -
          new Date(b.arrivals[0].predictedTime ?? b.arrivals[0].scheduledTime)
        : 0),
  );
  const stale = detail.feedTimestamp && now - new Date(detail.feedTimestamp) > STALE_MS;
  const togglePick = (route) =>
    setPicked((current) => (current.includes(route) ? current.filter((r) => r !== route) : [...current, route]));
  const pickedRoutes = routes.filter((r) => picked.includes(r.route));

  return (
    <>
      <p className={`live-status${stale || detail.error || error ? " live-warning" : ""}`}>
        <span className="live-dot" aria-hidden />
        {detail.feedTimestamp ? `LTC data from ${ago(detail.feedTimestamp, now)}` : "Waiting for LTC's live feed…"}
        {(stale || detail.error || error) && " · live updates are failing, times may be out of date"}
      </p>
      <StopMetric title="All routes" summary={summarize(routes, now)} empty="No buses due with an estimate." />
      <StopMetric
        title="Selected routes"
        summary={summarize(pickedRoutes, now)}
        empty={picked.length ? "No buses due on these routes." : "Pick routes to compare them."}
        action={
          picked.length > 0 && (
            <button type="button" className="stop-metric-clear" onClick={() => setPicked([])}>
              Clear
            </button>
          )
        }
      >
        <div className="route-pills" role="group" aria-label="Routes in this metric">
          {detail.routes.map(({ route }) => (
            <button
              key={route}
              type="button"
              className="route-pill"
              aria-pressed={picked.includes(route)}
              onClick={() => togglePick(route)}
            >
              {route}
            </button>
          ))}
        </div>
      </StopMetric>
      <ul className="stop-route-list">
        {routes.map((r) => (
          <li key={r.route} className="stop-route">
            <div className="stop-route-head">
              <span className="route-number">{r.route}</span>
              {r.name && r.name !== `Route ${r.route}` && <span className="route-name">{r.name}</span>}
            </div>
            {r.arrivals.length ? (
              <ul className="arrivals">
                {r.arrivals.slice(0, NEXT_PER_ROUTE).map((a) => (
                  <Arrival key={`${a.tripId}-${a.predictedTime}`} arrival={a} now={now} />
                ))}
              </ul>
            ) : (
              <p className="muted arrivals-none">No buses in the next {detail.horizonMinutes} min</p>
            )}
          </li>
        ))}
      </ul>
    </>
  );
}

// Stop search, and live arrivals at the chosen stop. stop: the chosen stop
// ({stopId, name, code, lat, lon, routes}) or null; onSelect(stop | null).
export default function StopFinder({ stop, onSelect }) {
  const [query, setQuery] = useState("");
  const results = useStopSearch(query);
  const now = useNow();

  if (stop) {
    return (
      <div className="stop-panel">
        <div className="stop-head">
          <button type="button" className="route-clear" onClick={() => onSelect(null)}>
            <MdArrowBack />
            Stops
          </button>
        </div>
        <h3 className="stop-title">{stop.name ?? stop.stopId}</h3>
        <p className="muted stop-sub">
          {stop.code ? `Stop #${stop.code} · ` : ""}
          <RouteList routes={stop.routes} />
        </p>
        <StopDetail key={stop.stopId} stopId={stop.stopId} now={now} />
      </div>
    );
  }

  return (
    <>
      <label className="route-search">
        <MdSearch aria-hidden />
        <input
          type="search"
          placeholder="Search stops by name or number"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
      </label>
      <ul>
        {results == null ? (
          <li className="muted route-empty">Find a stop to see live arrivals and how early or late each bus is.</li>
        ) : results.error ? (
          <li className="muted route-empty">Couldn&apos;t search stops.</li>
        ) : results.length ? (
          results.map((s) => (
            <li key={s.stopId}>
              <button type="button" className="route-item stop-item" onClick={() => onSelect(s)}>
                <span className="route-meta">
                  <span className="route-name">{s.name ?? s.stopId}</span>
                  <span className="route-delay">
                    {s.code ? `#${s.code} · ` : ""}
                    <RouteList routes={s.routes} />
                  </span>
                </span>
              </button>
            </li>
          ))
        ) : (
          <li className="muted route-empty">No matching stops.</li>
        )}
      </ul>
    </>
  );
}
