// Shared by the map (client) and its legend (server).

// Light to dark blue around LTC blue (#005daa): the least delayed route on
// the map gets the first colour, the most delayed the last.
export const DELAY_COLOURS = ["#bcd6ee", "#6fa3d6", "#005daa", "#00284c"];
export const NO_DATA_COLOUR = "#aab4be";
// Narrower ranges are widened to this, so near-identical delays don't look
// wildly different.
const MIN_SPAN_S = 60;

// [low, high] average delay (s) the colour scale spans, or null without data.
export function delayDomain(features) {
  const delays = features.map((f) => f.properties.avgDelaySec).filter((d) => d != null);
  if (!delays.length) return null;
  let low = Math.min(...delays);
  let high = Math.max(...delays);
  if (high - low < MIN_SPAN_S) {
    const mid = (low + high) / 2;
    [low, high] = [mid - MIN_SPAN_S / 2, mid + MIN_SPAN_S / 2];
  }
  return [Math.round(low), Math.round(high)];
}

// [delay, colour, ...] stops spread evenly over the domain.
export const colourStops = ([low, high]) =>
  DELAY_COLOURS.flatMap((colour, i) => [low + ((high - low) * i) / (DELAY_COLOURS.length - 1), colour]);

export function formatDelay(seconds) {
  if (seconds == null) return "no data";
  const direction = seconds < 0 ? "early" : "late";
  const abs = Math.abs(seconds);
  return abs < 60 ? `${abs} s ${direction}` : `${(abs / 60).toFixed(1)} min ${direction}`;
}

// The line colour for one delay, matching the map's linear interpolation.
export function delayColour(seconds, domain) {
  if (seconds == null || !domain) return NO_DATA_COLOUR;
  const stops = colourStops(domain);
  for (let i = 0; i < stops.length - 2; i += 2) {
    const [low, lowColour, high, highColour] = stops.slice(i, i + 4);
    if (seconds <= high || i === stops.length - 4) {
      const f = Math.min(Math.max((seconds - low) / (high - low || 1), 0), 1);
      const channel = (hex, k) => parseInt(hex.slice(1 + 2 * k, 3 + 2 * k), 16);
      return `#${[0, 1, 2]
        .map((k) => Math.round(channel(lowColour, k) + f * (channel(highColour, k) - channel(lowColour, k))))
        .map((v) => v.toString(16).padStart(2, "0"))
        .join("")}`;
    }
  }
  return stops[1];
}

// Live deviation levels (backend live.js / StopFinder thresholds): early = over
// 1 min early, on time = within 1 min, late = over 1 min, very late = over 5 min.
export const LEVELS = [
  { key: "early", label: "Early (> 1 min)", colour: "#e5a800" },
  { key: "on-time", label: "On time (± 1 min)", colour: "#4c9a2a" },
  { key: "late", label: "Late (> 1 min)", colour: "#f07c1b" },
  { key: "very-late", label: "Very late (> 5 min)", colour: "#d92d20" },
];
