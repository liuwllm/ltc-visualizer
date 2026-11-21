"use client";

import { useState } from "react";
import { MdArrowDownward, MdArrowUpward, MdBarChart, MdTableRows } from "react-icons/md";

const TICKS = [0, 25, 50, 75, 100];
const fmtPct = (x) => (x == null ? "—" : `${x}%`);

// Ranked horizontal bars of on-time % per route, one hue. routes: rows from
// /metrics/punctuality/routes (with samples). overall: on-time % across all
// routes, drawn as a reference line.
export default function OnTimeChart({ routes, overall }) {
  const [ascending, setAscending] = useState(false);
  const [showTable, setShowTable] = useState(false);
  const [tip, setTip] = useState(null); // {route, x, y}

  const sorted = routes.toSorted(
    (a, b) =>
      (ascending ? a.onTimePct - b.onTimePct : b.onTimePct - a.onTimePct) ||
      a.route.localeCompare(b.route, undefined, { numeric: true }),
  );
  const hovered = tip && routes.find((r) => r.route === tip.route);

  const showTip = (route, e) => {
    const chart = e.currentTarget.closest(".bar-chart").getBoundingClientRect();
    const row = e.currentTarget.getBoundingClientRect();
    const x = e.clientX ? e.clientX - chart.left : row.left - chart.left + row.width / 2;
    setTip({ route, x, y: row.bottom - chart.top + 6 });
  };

  return (
    <figure className="card chart-card">
      <div className="chart-head">
        <figcaption>
          <strong>Share of buses on time</strong>
          <span className="muted">{routes.length} routes · hover a bar for early and late</span>
        </figcaption>
        <button type="button" className="pill" onClick={() => setAscending(!ascending)}>
          {ascending ? <MdArrowUpward /> : <MdArrowDownward />}
          {ascending ? "Lowest first" : "Highest first"}
        </button>
        <button type="button" className="pill" onClick={() => setShowTable(!showTable)}>
          {showTable ? <MdBarChart /> : <MdTableRows />}
          {showTable ? "Chart" : "Table"}
        </button>
      </div>

      {showTable ? (
        <table className="chart-table">
          <thead>
            <tr>
              <th scope="col">Route</th>
              <th scope="col">On time</th>
              <th scope="col">Early</th>
              <th scope="col">Late</th>
              <th scope="col">Samples</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((r) => (
              <tr key={r.route}>
                <th scope="row">{r.route}</th>
                <td>{fmtPct(r.onTimePct)}</td>
                <td>{fmtPct(r.earlyPct)}</td>
                <td>{fmtPct(r.latePct)}</td>
                <td>{r.samples.toLocaleString()}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <div className="bar-chart" onPointerLeave={() => setTip(null)}>
          <div className="bar-plot">
            {/* Hairline grid at each tick, and the all-routes reference line. */}
            <div className="bar-grid" aria-hidden>
              {TICKS.map((t) => (
                <span key={t} style={{ left: `${t}%` }} />
              ))}
              {overall != null && (
                <span className="bar-reference" style={{ left: `${overall}%` }}>
                  <em>All routes {overall}%</em>
                </span>
              )}
            </div>
            {sorted.map((r) => (
              <div
                key={r.route}
                className={`bar-row${tip?.route === r.route ? " hovered" : ""}`}
                tabIndex={0}
                aria-label={`Route ${r.route}: ${r.onTimePct}% on time, ${r.earlyPct}% early, ${r.latePct}% late, ${r.samples} samples`}
                onPointerMove={(e) => showTip(r.route, e)}
                onFocus={(e) => showTip(r.route, e)}
                onBlur={() => setTip(null)}
              >
                <span className="bar-label">{r.route}</span>
                <span className="bar-track">
                  <span className="bar" style={{ width: `${r.onTimePct}%` }} />
                  <span className="bar-value" style={{ left: `${r.onTimePct}%` }}>
                    {r.onTimePct}%
                  </span>
                </span>
              </div>
            ))}
          </div>
          <div className="bar-axis" aria-hidden>
            {TICKS.map((t) => (
              <span key={t} style={{ left: `${t}%` }}>
                {t}%
              </span>
            ))}
          </div>
          {hovered && (
            <div className="chart-tip" style={{ left: tip.x, top: tip.y }} role="status">
              <strong>{hovered.onTimePct}% on time</strong>
              <span>Route {hovered.route}</span>
              <span>
                {hovered.earlyPct}% early · {hovered.latePct}% late
              </span>
              <span className="muted">{hovered.samples.toLocaleString()} samples</span>
            </div>
          )}
        </div>
      )}
    </figure>
  );
}
