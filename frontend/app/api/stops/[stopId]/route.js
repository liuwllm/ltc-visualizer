import { proxy } from "../backend";

// GET /api/stops/<stopId>: the stop, its routes and live arrivals.
export async function GET(request, { params }) {
  const { stopId } = await params;
  return proxy(`/stops/${encodeURIComponent(stopId)}`);
}
