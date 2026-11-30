"use client";

import { useEffect, useRef } from "react";
import "maplibre-gl/dist/maplibre-gl.css";
import { NO_DATA_COLOUR, colourStops, delayDomain, formatDelay } from "./colours";

// Light basemap so the blue route lines stand out.
const STYLE_URL = "https://tiles.openfreemap.org/styles/positron";
const LONDON = [-81.2453, 42.9849];
// Served by app/maplibre-gl-worker.mjs/route.js.
const WORKER_URL = "/maplibre-gl-worker.mjs";
const FADED_OPACITY = 0.15; // unselected routes while some are selected

const hasDelay = ["!=", ["get", "avgDelaySec"], null];
const isRoute = (route) => ["==", ["get", "route"], route ?? ""];
const inRoutes = (routes) => ["in", ["get", "route"], ["literal", routes]];
// Least delayed route on the map lightest, most delayed darkest.
const lineColour = (routes) => {
  const domain = delayDomain(routes.features);
  return domain
    ? ["interpolate", ["linear"], ["get", "avgDelaySec"], ...colourStops(domain)]
    : NO_DATA_COLOUR;
};
const COLOURED_LAYERS = {
  "routes-line": "line-color",
  "routes-selected": "line-color",
  "routes-hover": "line-color",
  "routes-label": "text-color",
};
const lineWidth = (low, high) => ["interpolate", ["linear"], ["zoom"], 10, low, 15, high];

// Every route in one colour when delays aren't shown (the real-time view).
const PLAIN_COLOUR = "#6fa3d6";
const NEVER = ["==", 1, 0];

function popupContent({ route, name, avgDelaySec, samples, buses }, showDelays) {
  // Built with textContent: names come from the database.
  const root = document.createElement("div");
  root.className = "route-popup";
  const title = document.createElement("strong");
  title.textContent = `Route ${route}`;
  root.append(title);
  for (const text of [
    name,
    showDelays ? `Average delay: ${formatDelay(avgDelaySec)}` : null,
    showDelays && samples ? `${buses} buses · ${samples} samples` : null,
  ]) {
    if (!text) continue;
    const line = document.createElement("div");
    line.textContent = text;
    root.append(line);
  }
  return root;
}

// Colour routes by average delay (dashed grey without data), or all plainly.
function setColours(map, routes, showDelays) {
  if (!showDelays) {
    for (const [layer, property] of Object.entries(COLOURED_LAYERS)) map.setPaintProperty(layer, property, PLAIN_COLOUR);
    map.setFilter("routes-line", null);
    map.setFilter("routes-no-data", NEVER);
    return;
  }
  const colour = lineColour(routes);
  for (const [layer, property] of Object.entries(COLOURED_LAYERS)) {
    map.setPaintProperty(layer, property, layer === "routes-line" ? colour : ["case", hasDelay, colour, NO_DATA_COLOUR]);
  }
  map.setFilter("routes-line", hasDelay);
  map.setFilter("routes-no-data", ["!", hasDelay]);
}

// Selected routes drawn thick and labelled on top; the rest faded.
function setSelection(map, selected) {
  const any = selected.length > 0;
  const opacity = any ? ["case", inRoutes(selected), 1, FADED_OPACITY] : 1;
  map.setPaintProperty("routes-casing", "line-opacity", opacity);
  map.setPaintProperty("routes-line", "line-opacity", opacity);
  map.setPaintProperty("routes-no-data", "line-opacity", opacity);
  map.setFilter("routes-selected", any ? inRoutes(selected) : isRoute(null));
  map.setFilter("routes-selected-casing", any ? inRoutes(selected) : isRoute(null));
  map.setFilter("routes-label", any ? inRoutes(selected) : null);
}

// Zoom to fit the given routes.
function fitRoutes(map, routes, selected) {
  let [west, south, east, north] = [Infinity, Infinity, -Infinity, -Infinity];
  for (const feature of routes.features) {
    if (!selected.includes(feature.properties.route)) continue;
    for (const line of feature.geometry.coordinates) {
      for (const [lon, lat] of line) {
        west = Math.min(west, lon);
        east = Math.max(east, lon);
        south = Math.min(south, lat);
        north = Math.max(north, lat);
      }
    }
  }
  if (west === Infinity) return;
  map.fitBounds([[west, south], [east, north]], { padding: 60, maxZoom: 15, duration: 600 });
}

const EMPTY = { type: "FeatureCollection", features: [] };
const STOP_ZOOM = 15;

const stopData = (stop) =>
  stop?.lat != null && stop?.lon != null
    ? { type: "Feature", geometry: { type: "Point", coordinates: [stop.lon, stop.lat] }, properties: {} }
    : EMPTY;

// The chosen stop: a large LTC-green dot over the routes.
function addStopLayers(map, stop) {
  map.addSource("stop", { type: "geojson", data: stopData(stop) });
  map.addLayer({
    id: "stop-halo",
    type: "circle",
    source: "stop",
    paint: { "circle-radius": 16, "circle-color": "#6cb33f", "circle-opacity": 0.25 },
  });
  map.addLayer({
    id: "stop-dot",
    type: "circle",
    source: "stop",
    paint: {
      "circle-radius": 7,
      "circle-color": "#6cb33f",
      "circle-stroke-color": "#ffffff",
      "circle-stroke-width": 3,
    },
  });
}

function focusStop(map, stop) {
  if (stop?.lat == null || stop?.lon == null) return;
  map.flyTo({ center: [stop.lon, stop.lat], zoom: Math.max(map.getZoom(), STOP_ZOOM), duration: 600 });
}

function addRouteLayers(map, routes, showDelays) {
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
    id: "routes-selected-casing",
    type: "line",
    source: "routes",
    filter: isRoute(null),
    layout: lineLayout,
    paint: { "line-color": "#ffffff", "line-width": lineWidth(7, 13) },
  });
  map.addLayer({
    id: "routes-selected",
    type: "line",
    source: "routes",
    filter: isRoute(null),
    layout: lineLayout,
    paint: { "line-width": lineWidth(4, 8) },
  });
  map.addLayer({
    id: "routes-hover",
    type: "line",
    source: "routes",
    filter: isRoute(null),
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
  setColours(map, routes, showDelays);
}

// routes: GeoJSON from /map/routes. selected: route numbers to highlight.
// stop: {lat, lon} of a stop to mark and zoom to (instead of fitting the
// selected routes), or null. hovered: route number to emphasise, or null.
// onHover(route | null) reports the route under the mouse. showDelays:
// colour routes by average delay, or draw them all in one colour.
export default function RouteMap({ routes, selected, stop = null, hovered, onHover, showDelays = true }) {
  const container = useRef(null);
  const mapRef = useRef(null);
  const latest = useRef({ routes, selected, stop, hovered, onHover, showDelays });

  useEffect(() => {
    latest.current = { routes, selected, stop, hovered, onHover, showDelays };
  });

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
        const { routes, selected, stop, hovered, showDelays } = latest.current;
        addRouteLayers(map, routes, showDelays);
        addStopLayers(map, stop);
        setSelection(map, selected);
        map.setFilter("routes-hover", isRoute(hovered));
        if (stop) focusStop(map, stop);
        else if (selected.length) fitRoutes(map, routes, selected);
        mapRef.current = map;
        for (const layer of ["routes-line", "routes-no-data", "routes-selected"]) {
          map.on("mousemove", layer, (e) => {
            const feature = e.features[0];
            map.getCanvas().style.cursor = "pointer";
            latest.current.onHover?.(feature.properties.route);
            // Feature properties come back as strings or numbers; "null" for missing.
            const props = { ...feature.properties };
            props.avgDelaySec = props.avgDelaySec == null || props.avgDelaySec === "null" ? null : Number(props.avgDelaySec);
            popup.setLngLat(e.lngLat).setDOMContent(popupContent(props, latest.current.showDelays)).addTo(map);
          });
          map.on("mouseleave", layer, () => {
            map.getCanvas().style.cursor = "";
            latest.current.onHover?.(null);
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

  // New data (e.g. another time range) or view without recreating the map.
  useEffect(() => {
    const map = mapRef.current;
    if (map?.getSource("routes")) {
      map.getSource("routes").setData(routes);
      setColours(map, routes, showDelays);
    }
  }, [routes, showDelays]);

  // Selection changes: highlight, and zoom to what's selected (unless a stop
  // is shown: the map stays on the stop).
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    setSelection(map, selected);
    if (selected.length && !latest.current.stop) fitRoutes(map, latest.current.routes, selected);
  }, [selected]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map?.getSource("stop")) return;
    map.getSource("stop").setData(stopData(stop));
    focusStop(map, stop);
  }, [stop]);

  useEffect(() => {
    mapRef.current?.setFilter("routes-hover", isRoute(hovered));
  }, [hovered]);

  return <div ref={container} className="map" />;
}
