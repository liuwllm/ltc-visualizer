// GTFS-realtime .pb files (see collector/rawfiles.py), decoded for the raw
// data viewer. RAW_DIR is a ":"-separated list of root folders (e.g. the
// laptop's archive store and the external drive), each holding both sources:
//
//     <root>/raw/YYYY/MM/DD/YYYYMMDDTHHMMSSZ_<feed>.pb            (as LTC sent them)
//     <root>/reconstructed/YYYY/MM/DD/YYYYMMDDTHHMMSSZ_<feed>.pb  (rebuilt from Mongo)
//
// where the folders are the UTC day. A missing root (an unplugged drive) is
// skipped. The same file in several roots (a copy mid-move) is listed once,
// read from the first root that has it. Files are only ever addressed by
// source and name: the path is rebuilt from them, so a request can't reach
// anything else.

import { readdir, readFile } from "node:fs/promises";
import path from "node:path";
import GtfsRealtimeBindings from "gtfs-realtime-bindings";

const { FeedMessage } = GtfsRealtimeBindings.transit_realtime;

const ROOTS = (process.env.RAW_DIR ?? "/data/store").split(path.delimiter).filter(Boolean);
export const FEEDS = ["trip_updates", "vehicle_positions"];
export const SOURCES = ["raw", "reconstructed"];

const NAME = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z_(trip_updates|vehicle_positions)\.pb$/;
const DATE = /^(\d{4})-(\d{2})-(\d{2})$/;

// {source, name, feed, time (ISO), dirs} for a completed file's source and
// name, or null; dirs are the folders it would be in, one per root.
function parseName(source, name) {
  const m = NAME.exec(name);
  if (!m || !SOURCES.includes(source)) return null;
  const [, y, mo, d, h, mi, s, feed] = m;
  const dirs = ROOTS.map((root) => path.join(root, source, y, mo, d));
  return { source, name, feed, time: `${y}-${mo}-${d}T${h}:${mi}:${s}Z`, dirs };
}

async function entries(dir) {
  try {
    return await readdir(dir, { withFileTypes: true });
  } catch (err) {
    if (err.code === "ENOENT") return [];
    throw err;
  }
}

async function numberedDirs(dir, digits) {
  return (await entries(dir))
    .filter((e) => e.isDirectory() && e.name.length === digits && /^\d+$/.test(e.name))
    .map((e) => e.name)
    .sort();
}

// UTC days ("YYYY-MM-DD") that have a folder in any root and source, newest
// first.
export async function listDays() {
  const days = new Set();
  for (const root of ROOTS.flatMap((r) => SOURCES.map((s) => path.join(r, s)))) {
    for (const y of await numberedDirs(root, 4)) {
      for (const m of await numberedDirs(path.join(root, y), 2)) {
        for (const d of await numberedDirs(path.join(root, y, m), 2)) days.add(`${y}-${m}-${d}`);
      }
    }
  }
  return [...days].sort().reverse();
}

// Completed files of one UTC day ("YYYY-MM-DD") from every root and source,
// optionally of one feed, oldest first (raw before reconstructed at the same
// time); null if the date is malformed.
export async function listFiles(date, feed) {
  const m = DATE.exec(date);
  if (!m) return null;
  const files = new Map(); // "source/name" -> file
  for (const root of ROOTS) {
    for (const source of SOURCES) {
      for (const e of await entries(path.join(root, source, m[1], m[2], m[3]))) {
        const f = e.isFile() && parseName(source, e.name);
        const key = f && `${source}/${f.name}`;
        if (f && (!feed || f.feed === feed) && !files.has(key)) files.set(key, f);
      }
    }
  }
  return [...files.values()]
    .sort((a, b) => a.name.localeCompare(b.name) || SOURCES.indexOf(a.source) - SOURCES.indexOf(b.source))
    .map(({ source, name, feed, time }) => ({ source, name, feed, time }));
}

// The decoded file as plain JSON (enums as names, 64-bit ints as numbers),
// or null if there is no such file. Throws a SyntaxError if it won't decode.
export async function readFeed(source, name) {
  const file = parseName(source, name);
  if (!file) return null;
  let bytes;
  for (const dir of file.dirs) {
    try {
      bytes = await readFile(path.join(dir, name));
      break;
    } catch (err) {
      if (err.code !== "ENOENT" && err.code !== "ENOTDIR") throw err;
    }
  }
  if (!bytes) return null;
  let message;
  try {
    message = FeedMessage.decode(bytes);
  } catch (err) {
    throw new SyntaxError(`can't decode ${name}: ${err.message}`);
  }
  return {
    source,
    name,
    feed: file.feed,
    time: file.time,
    bytes: bytes.length,
    message: FeedMessage.toObject(message, { longs: Number, enums: String, bytes: String }),
  };
}
