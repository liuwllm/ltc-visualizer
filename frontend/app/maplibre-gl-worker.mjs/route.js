import { readFile } from "node:fs/promises";
import path from "node:path";

// MapLibre runs tile parsing in a module worker that it loads from next to its
// own script, which doesn't exist once bundled. Serve the installed package's
// worker here instead (RouteMap points setWorkerUrl at this route), so it always
// matches the installed maplibre-gl version.
const WORKER = path.join(process.cwd(), "node_modules/maplibre-gl/dist/maplibre-gl-worker.mjs");

export async function GET() {
  return new Response(await readFile(WORKER), {
    headers: {
      "Content-Type": "text/javascript; charset=utf-8",
      "Cache-Control": "public, max-age=86400",
    },
  });
}
