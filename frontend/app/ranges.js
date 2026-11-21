// Time ranges offered as pills on the map and chart pages (?range=<key>).
export const RANGES = [
  { key: "1h", label: "Last hour", ms: 3600_000 },
  { key: "3h", label: "3 hours", ms: 3 * 3600_000 },
  { key: "24h", label: "24 hours", ms: 24 * 3600_000 },
];

// The range for ?range=, defaulting to the first.
export const pickRange = (key) => RANGES.find((r) => r.key === key) ?? RANGES[0];

// ?from=&to= query string for the range ending now.
export function rangeQuery(range) {
  const to = new Date();
  return new URLSearchParams({ from: new Date(to - range.ms).toISOString(), to: to.toISOString() }).toString();
}
