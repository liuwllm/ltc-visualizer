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
