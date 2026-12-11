"use client";

import { useEffect, useMemo, useState } from "react";
import { MdChevronLeft, MdChevronRight, MdSearch } from "react-icons/md";

const FEEDS = [
  { key: "trip_updates", label: "Trip updates" },
  { key: "vehicle_positions", label: "Vehicle positions" },
];

const TIME_ZONE = "America/Toronto";
const timeFormat = new Intl.DateTimeFormat("en-CA", {
  timeZone: TIME_ZONE,
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});
const dateTimeFormat = new Intl.DateTimeFormat("en-CA", {
  timeZone: TIME_ZONE,
  dateStyle: "medium",
  timeStyle: "medium",
  hourCycle: "h23",
});
const formatTime = (iso) => timeFormat.format(new Date(iso));
const formatEpoch = (s) => (s ? dateTimeFormat.format(new Date(s * 1000)) : "—");
const formatBytes = (n) => (n < 1024 ? `${n} B` : `${(n / 1024).toFixed(1)} KB`);
// A file's id across both sources ("raw/<name>" or "reconstructed/<name>").
const fileId = (f) => `${f.source}/${f.name}`;

// JSON from the API route, throwing its error message on failure.
async function getJson(url, signal) {
  const res = await fetch(url, { signal, cache: "no-store" });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error ?? `request failed (${res.status})`);
  return body;
}

// One line describing an entity, from whichever of its parts it has.
function describe(entity) {
  const parts = [];
  const tu = entity.tripUpdate;
  const vp = entity.vehicle;
  const trip = tu?.trip ?? vp?.trip;
  if (trip?.routeId) parts.push(`route ${trip.routeId}`);
  if (trip?.tripId) parts.push(`trip ${trip.tripId}`);
  const vehicle = tu?.vehicle ?? vp?.vehicle;
  if (vehicle?.label || vehicle?.id) parts.push(`vehicle ${vehicle.label || vehicle.id}`);
  if (trip?.scheduleRelationship && trip.scheduleRelationship !== "SCHEDULED") parts.push(trip.scheduleRelationship);
  if (tu) parts.push(`${tu.stopTimeUpdate?.length ?? 0} stop updates`);
  if (tu?.delay != null) parts.push(`delay ${tu.delay}s`);
  if (vp?.position) parts.push(`${vp.position.latitude.toFixed(5)}, ${vp.position.longitude.toFixed(5)}`);
  if (vp?.currentStatus) parts.push(`${vp.currentStatus}${vp.stopId ? ` ${vp.stopId}` : ""}`);
  if (entity.alert) parts.push("alert");
  if (entity.isDeleted) parts.push("deleted");
  return parts.join(" · ");
}

function Entity({ entity }) {
  const [open, setOpen] = useState(false);
  return (
    <li>
      <details className="raw-entity" onToggle={(e) => setOpen(e.currentTarget.open)}>
        <summary>
          <span className="raw-entity-id">{entity.id}</span>
          <span className="raw-entity-desc">{describe(entity)}</span>
        </summary>
        {/* Only rendered while open: a trip update can be hundreds of lines. */}
        {open && <pre className="raw-json">{JSON.stringify(entity, null, 2)}</pre>}
      </details>
    </li>
  );
}

function FeedView({ file, filter }) {
  const [showAll, setShowAll] = useState(false);
  const { header, entity = [] } = file.message;
  const searchable = useMemo(() => entity.map((e) => JSON.stringify(e).toLowerCase()), [entity]);
  const needle = filter.trim().toLowerCase();
  const shown = needle ? entity.filter((_, i) => searchable[i].includes(needle)) : entity;
  const feedTime = header?.timestamp;
  const lag = feedTime ? Math.round(new Date(file.time) / 1000 - feedTime) : null;

  return (
    <>
      <dl className="raw-header">
        <div>
          <dt>Feed timestamp</dt>
          <dd>{formatEpoch(feedTime)}</dd>
        </div>
        <div>
          <dt>Saved</dt>
          <dd>
            {dateTimeFormat.format(new Date(file.time))}
            {lag != null && <span className="muted"> ({lag}s after feed)</span>}
          </dd>
        </div>
        <div>
          <dt>Entities</dt>
          <dd>{entity.length}</dd>
        </div>
        <div>
          <dt>Size</dt>
          <dd>{formatBytes(file.bytes)}</dd>
        </div>
        <div>
          <dt>Version</dt>
          <dd>
            {header?.gtfsRealtimeVersion ?? "—"}
            {header?.incrementality && ` · ${header.incrementality}`}
          </dd>
        </div>
      </dl>
      <div className="raw-entities-head">
        <span className="muted">
          {needle ? `${shown.length} of ${entity.length} entities match` : `${entity.length} entities`}
          {file.source === "reconstructed" && " · reconstructed (partial: rebuilt from Mongo, not LTC's bytes)"}
        </span>
        <button type="button" className="route-clear" aria-pressed={showAll} onClick={() => setShowAll(!showAll)}>
          {showAll ? "Show entities" : "Show full JSON"}
        </button>
      </div>
      {showAll ? (
        <pre className="raw-json">{JSON.stringify(file.message, null, 2)}</pre>
      ) : (
        <ul className="raw-entities">
          {shown.map((e, i) => (
            <Entity key={`${fileId(file)}:${e.id}:${i}`} entity={e} />
          ))}
        </ul>
      )}
    </>
  );
}

export default function RawViewer() {
  const [feed, setFeed] = useState(FEEDS[0].key);
  const [days, setDays] = useState(null);
  const [date, setDate] = useState("");
  const [listing, setListing] = useState(null); // {key, files}
  const [selected, setSelected] = useState(null); // a fileId
  const [loaded, setLoaded] = useState(null); // the decoded file
  const [error, setError] = useState(null); // {key, message}
  const [filter, setFilter] = useState("");

  // Results are kept with what they were for, so a stale one is never shown.
  const listKey = date && `${date}|${feed}`;
  const files = listing?.key === listKey ? listing.files : null;
  const file = loaded && fileId(loaded) === selected ? loaded : null;
  const fail = (key) => (err) => err.name !== "AbortError" && setError({ key, message: err.message });
  const errorMessage = error && ["days", listKey, selected].includes(error.key) ? error.message : null;

  useEffect(() => {
    const ctrl = new AbortController();
    getJson("/api/raw/days", ctrl.signal)
      .then(({ days }) => {
        setDays(days);
        setDate(days[0] ?? "");
      })
      .catch(fail("days"));
    return () => ctrl.abort();
  }, []);

  // A new day or feed: list its files and open the latest.
  useEffect(() => {
    if (!listKey) return;
    const ctrl = new AbortController();
    getJson(`/api/raw/files?${new URLSearchParams({ date, feed })}`, ctrl.signal)
      .then(({ files }) => {
        setListing({ key: listKey, files });
        setError(null);
        setSelected(files.length ? fileId(files.at(-1)) : null);
      })
      .catch(fail(listKey));
    return () => ctrl.abort();
  }, [listKey, date, feed]);

  useEffect(() => {
    if (!selected) return;
    const ctrl = new AbortController();
    getJson(`/api/raw/files/${selected.split("/").map(encodeURIComponent).join("/")}`, ctrl.signal)
      .then((file) => {
        setLoaded(file);
        setError(null);
      })
      .catch(fail(selected));
    return () => ctrl.abort();
  }, [selected]);

  const index = files?.findIndex((f) => fileId(f) === selected) ?? -1;
  const step = (delta) => files?.[index + delta] && setSelected(fileId(files[index + delta]));

  return (
    <>
      <div className="toolbar map-toolbar">
        {FEEDS.map((f) => (
          <button
            key={f.key}
            type="button"
            className={`pill${f.key === feed ? " active" : ""}`}
            aria-pressed={f.key === feed}
            onClick={() => setFeed(f.key)}
          >
            {f.label}
          </button>
        ))}
        <label className="raw-date">
          <span className="muted">UTC day</span>
          <select value={date} onChange={(e) => setDate(e.target.value)} disabled={!days?.length}>
            {days?.map((d) => (
              <option key={d}>{d}</option>
            ))}
          </select>
        </label>
        <button type="button" className="route-clear" onClick={() => step(-1)} disabled={index <= 0}>
          <MdChevronLeft /> Older
        </button>
        <button
          type="button"
          className="route-clear"
          onClick={() => step(1)}
          disabled={!files || index < 0 || index >= files.length - 1}
        >
          Newer <MdChevronRight />
        </button>
      </div>

      <div className="map-layout">
        <div className="route-list">
          <div className="route-list-head">
            <h2>Files</h2>
            <span className="muted raw-count">{files ? `${files.length} · times ET` : ""}</span>
          </div>
          <ul>
            {days?.length === 0 && <li className="route-empty muted">No feed files yet.</li>}
            {files?.length === 0 && <li className="route-empty muted">No {feed.replace("_", " ")} files this day.</li>}
            {[...(files ?? [])].reverse().map((f) => (
              <li key={fileId(f)}>
                <button
                  type="button"
                  className="route-item"
                  aria-pressed={fileId(f) === selected}
                  onClick={() => setSelected(fileId(f))}
                  title={fileId(f)}
                >
                  <span className="raw-file-time">{formatTime(f.time)}</span>
                  {f.source === "reconstructed" && <span className="raw-source muted">reconstructed</span>}
                </button>
              </li>
            ))}
          </ul>
        </div>

        <div className="route-list raw-panel">
          <div className="route-list-head">
            <h2 className="raw-file-name">{selected ?? "No file selected"}</h2>
          </div>
          <label className="route-search">
            <MdSearch />
            <input
              type="search"
              placeholder="Filter entities by any value: route, trip, vehicle, stop…"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
            />
          </label>
          <div className="stop-panel">
            {errorMessage && <p className="stop-message live-warning">{errorMessage}</p>}
            {!errorMessage && selected && !file && <p className="stop-message muted">Loading…</p>}
            {file && <FeedView file={file} filter={filter} />}
          </div>
        </div>
      </div>
    </>
  );
}
