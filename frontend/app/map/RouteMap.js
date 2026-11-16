"use client";

import { useEffect, useRef } from "react";
import "maplibre-gl/dist/maplibre-gl.css";
import { NO_DATA_COLOUR, colourStops, delayDomain, formatDelay } from "./colours";

// Light basemap so the blue route lines stand out.
const STYLE_URL = "https://tiles.openfreemap.org/styles/positron";
const LONDON = [-81.2453, 42.9849];
// Served by app/maplibre-gl-worker.mjs/route.js.
const WORKER_URL = "/maplibre-gl-worker.mjs";

const hasDelay = ["!=", ["get", "avgDelaySec"], null];
// Least delayed route on the map lightest, most delayed darkest.
const lineColour = (routes) => {
  const domain = delayDomain(routes.features);
  return domain
    ? ["interpolate", ["linear"], ["get", "avgDelaySec"], ...colourStops(domain)]
    : NO_DATA_COLOUR;
};
const COLOURED_LAYERS = {
  "routes-line": "line-color",
  "routes-hover": "line-color",
  "routes-label": "text-color",
};
const lineWidth = (low, high) => ["interpolate", ["linear"], ["zoom"], 10, low, 15, high];

function popupContent({ route, name, avgDelaySec, samples, buses }) {
  // Built with textContent: names come from the database.
  const root = document.createElement("div");
  root.className = "route-popup";
  const title = document.createElement("strong");
  title.textContent = `Route ${route}`;
  root.append(title);
  for (const text of [
    name,
    `Average delay: ${formatDelay(avgDelaySec)}`,
    samples ? `${buses} buses · ${samples} samples` : null,
  ]) {
    if (!text) continue;
    const line = document.createElement("div");
    line.textContent = text;
    root.append(line);
  }
  return root;
}

function setColours(map, routes) {
  const colour = lineColour(routes);
  for (const [layer, property] of Object.entries(COLOURED_LAYERS)) {
    map.setPaintProperty(layer, property, layer === "routes-line" ? colour : ["case", hasDelay, colour, NO_DATA_COLOUR]);
  }
}

function addRouteLayers(map, routes) {
  map.addSource("routes", { type: "geojson", data: routes });
  const lineLayout = { "line-cap": "round", "line-join": "round" };
  // White casing so overlapping routes stay readable.
  map.addLayer({
    id: "routes-casing",
    type: "line",
    source: "routes",
    layout: lineLayout,
    paint: { "line-color": "#ffffff", "line-width": lineWidth(4.5, 10) },
  });
  map.addLayer({
    id: "routes-no-data",
    type: "line",
    source: "routes",
    filter: ["!", hasDelay],
    layout: lineLayout,
    paint: { "line-color": NO_DATA_COLOUR, "line-width": lineWidth(2, 4), "line-dasharray": [2, 2] },
  });
  map.addLayer({
    id: "routes-line",
    type: "line",
    source: "routes",
    filter: hasDelay,
    // More delayed routes draw on top.
    layout: { ...lineLayout, "line-sort-key": ["get", "avgDelaySec"] },
    paint: { "line-width": lineWidth(2.5, 6) },
  });
  map.addLayer({
    id: "routes-hover",
    type: "line",
    source: "routes",
    filter: ["==", ["get", "route"], ""],
    layout: lineLayout,
    paint: { "line-width": lineWidth(5, 11) },
  });
  map.addLayer({
    id: "routes-label",
    type: "symbol",
    source: "routes",
    layout: {
      "symbol-placement": "line",
      "symbol-spacing": 400,
      "text-field": ["get", "route"],
      "text-font": ["Noto Sans Bold"],
      "text-size": 12,
    },
    paint: {
      "text-halo-color": "#ffffff",
      "text-halo-width": 2,
    },
  });
  setColours(map, routes);
}

export default function RouteMap({ routes }) {
  const container = useRef(null);
  const mapRef = useRef(null);
  const routesRef = useRef(routes);

  // Create the map once; maplibre-gl needs the browser, so load it here.
  useEffect(() => {
    let cancelled = false;
    let map;
    import("maplibre-gl").then((maplibregl) => {
      if (cancelled) return;
      maplibregl.setWorkerUrl(WORKER_URL);
      map = new maplibregl.Map({
        container: container.current,
        style: STYLE_URL,
        center: LONDON,
        zoom: 11.5,
        attributionControl: { compact: true },
      });
      map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
      const popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 8 });

      map.on("load", () => {
        addRouteLayers(map, routesRef.current);
        mapRef.current = map;
        for (const layer of ["routes-line", "routes-no-data"]) {
          map.on("mousemove", layer, (e) => {
            const feature = e.features[0];
            map.getCanvas().style.cursor = "pointer";
            map.setFilter("routes-hover", ["==", ["get", "route"], feature.properties.route]);
            // Feature properties come back as strings or numbers; "null" for missing.
            const props = { ...feature.properties };
            props.avgDelaySec = props.avgDelaySec == null || props.avgDelaySec === "null" ? null : Number(props.avgDelaySec);
            popup.setLngLat(e.lngLat).setDOMContent(popupContent(props)).addTo(map);
          });
          map.on("mouseleave", layer, () => {
            map.getCanvas().style.cursor = "";
            map.setFilter("routes-hover", ["==", ["get", "route"], ""]);
            popup.remove();
          });
        }
      });
    });
    return () => {
      cancelled = true;
      mapRef.current = null;
      map?.remove();
    };
  }, []);

  // New data (e.g. another time range) without recreating the map.
  useEffect(() => {
    routesRef.current = routes;
    const map = mapRef.current;
    if (map?.getSource("routes")) {
      map.getSource("routes").setData(routes);
      setColours(map, routes);
    }
  }, [routes]);

  return <div ref={container} className="map" />;
}
