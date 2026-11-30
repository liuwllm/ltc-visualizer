"use client";

import { useState } from "react";
import { MdClose, MdSearch } from "react-icons/md";
import { delayColour, delayDomain, formatDelay } from "./colours";
import RouteMap from "./RouteMap";
import StopFinder from "./StopFinder";

const NONE = [];

// Sidebar beside the map. mode "historical": click routes to highlight them
// on the map, coloured by average delay. mode "live": find a stop to see its
// live arrivals (the stop and its routes are highlighted). children: overlays
// for the map (the legend).
export default function MapExplorer({ mode, routes, children }) {
  const live = mode === "live";
  const [stop, setStop] = useState(null);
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
        />
        {children}
      </div>
    </div>
  );
}
