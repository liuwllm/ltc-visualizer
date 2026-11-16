"use client";

import { useState } from "react";
import { MdClose, MdSearch } from "react-icons/md";
import { delayColour, delayDomain, formatDelay } from "./colours";
import RouteMap from "./RouteMap";

// Route list beside the map: click routes to highlight them on the map.
// children: overlays for the map (the legend).
export default function MapExplorer({ routes, children }) {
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
      <aside className="route-list" aria-label="Routes">
        <div className="route-list-head">
          <h2>Routes</h2>
          {selected.length > 0 && (
            <button type="button" className="route-clear" onClick={() => setSelected([])}>
              <MdClose />
              Clear {selected.length}
            </button>
          )}
        </div>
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
      </aside>
      <div className="map-wrap">
        <RouteMap routes={routes} selected={selected} hovered={hovered} onHover={setHovered} />
        {children}
      </div>
    </div>
  );
}
