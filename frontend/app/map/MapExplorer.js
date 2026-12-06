"use client";

import { useEffect, useState } from "react";
import { MdClose, MdSearch } from "react-icons/md";
import { LEVELS, delayColour, delayDomain, formatDelay } from "./colours";
import RouteMap from "./RouteMap";
import StopFinder from "./StopFinder";

const NONE = [];
// LTC publishes every 30 s and the backend re-reads it on that schedule.
const LIVE_STOPS_REFRESH_MS = 30_000;

// Every stop with its live deviation (GeoJSON), refreshed; null until loaded
// or when not enabled.
function useLiveStops(enabled) {
  const [stops, setStops] = useState(null);
  useEffect(() => {
    if (!enabled) return;
    let controller;
    const load = async () => {
      controller?.abort();
      controller = new AbortController();
      try {
        const res = await fetch("/api/live/stops", { signal: controller.signal });
        if (res.ok) setStops(await res.json());
      } catch {
        // Keep the last stops; the next refresh tries again.
      }
    };
    load();
    const id = setInterval(load, LIVE_STOPS_REFRESH_MS);
    return () => {
      clearInterval(id);
      controller?.abort();
    };
  }, [enabled]);
  return enabled ? stops : null;
}

// Real-time map overlay: the delay circles toggle and their legend.
function LiveLegend({ showCircles, onToggle }) {
  return (
    <div className="legend">
      <button type="button" className="legend-toggle" aria-pressed={showCircles} onClick={onToggle}>
        Delay circles {showCircles ? "on" : "off"}
      </button>
      {showCircles && (
        <>
          <ul className="legend-levels">
            {LEVELS.map((l) => (
              <li key={l.key}>
                <span style={{ background: l.colour }} />
                {l.label}
              </li>
            ))}
          </ul>
          <p className="legend-note">Circle size: average delay of the next bus on each route at the stop.</p>
        </>
      )}
      {!showCircles && <p className="legend-note">Click a stop for live arrivals.</p>}
    </div>
  );
}

function coordinates(stops, stopId) {
  const feature = stops?.features.find((f) => f.properties.stopId === stopId);
  const [lon, lat] = feature?.geometry.coordinates ?? [null, null];
  return { lat, lon };
}

// Sidebar beside the map. mode "historical": click routes to highlight them
// on the map, coloured by average delay. mode "live": find a stop to see its
// live arrivals (the stop and its routes are highlighted). children: overlays
// for the map (the legend).
export default function MapExplorer({ mode, routes, children }) {
  const live = mode === "live";
  const [stop, setStop] = useState(null);
  const [showCircles, setShowCircles] = useState(false);
  const liveStops = useLiveStops(live);
  // A stop clicked on the map: its feature properties (routes comma-separated).
  const selectStop = (p) =>
    setStop({
      stopId: p.stopId,
      code: p.code === "null" ? null : (p.code ?? null),
      name: p.name === "null" ? null : (p.name ?? null),
      routes: p.routes ? String(p.routes).split(",") : [],
      ...coordinates(liveStops, p.stopId),
    });
  const [selected, setSelected] = useState([]);
  const [hovered, setHovered] = useState(null);
  const [filter, setFilter] = useState("");

  const domain = delayDomain(routes.features);
  const query = filter.trim().toLowerCase();
  const shown = routes.features.filter(
    ({ properties: p }) =>
      !query || p.route.toLowerCase().includes(query) || p.name?.toLowerCase().includes(query),
  );
  const toggle = (route) =>
    setSelected((current) => (current.includes(route) ? current.filter((r) => r !== route) : [...current, route]));

  return (
    <div className="map-layout">
      <aside className="route-list" aria-label={live ? "Stops" : "Routes"}>
        <div className="route-list-head">
          <h2>{live ? "Stops" : "Routes"}</h2>
          {!live && selected.length > 0 && (
            <button type="button" className="route-clear" onClick={() => setSelected([])}>
              <MdClose />
              Clear {selected.length}
            </button>
          )}
        </div>
        {live ? (
          <StopFinder stop={stop} onSelect={setStop} />
        ) : (
          <>
            <label className="route-search">
              <MdSearch aria-hidden />
              <input
                type="search"
                placeholder="Filter routes"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
              />
            </label>
            <ul>
              {shown.map(({ properties: p }) => (
                <li key={p.route}>
                  <button
                    type="button"
                    aria-pressed={selected.includes(p.route)}
                    className={`route-item${hovered === p.route ? " hovered" : ""}`}
                    onClick={() => toggle(p.route)}
                    onMouseEnter={() => setHovered(p.route)}
                    onMouseLeave={() => setHovered(null)}
                  >
                    <span className="route-swatch" style={{ background: delayColour(p.avgDelaySec, domain) }} />
                    <span className="route-number">{p.route}</span>
                    <span className="route-meta">
                      {p.name && p.name !== `Route ${p.route}` && <span className="route-name">{p.name}</span>}
                      <span className="route-delay">{formatDelay(p.avgDelaySec)}</span>
                    </span>
                  </button>
                </li>
              ))}
              {!shown.length && <li className="muted route-empty">No matching routes.</li>}
            </ul>
          </>
        )}
      </aside>
      <div className="map-wrap">
        <RouteMap
          routes={routes}
          selected={live ? (stop?.routes ?? NONE) : selected}
          stop={live ? stop : null}
          showDelays={!live}
          hovered={hovered}
          onHover={setHovered}
          stops={liveStops}
          showCircles={showCircles}
          onStopClick={selectStop}
        />
        {live && <LiveLegend showCircles={showCircles} onToggle={() => setShowCircles((on) => !on)} />}
        {children}
      </div>
    </div>
  );
}
