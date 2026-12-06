import { proxy } from "../../stops/backend";

// GET /api/live/stops: every stop with its live deviation, for the real-time map.
export async function GET() {
  return proxy("/live/stops");
}
