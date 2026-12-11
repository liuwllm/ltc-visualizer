import { proxy } from "../../stops/backend";

// GET /api/raw/days, /api/raw/files?date=&feed=, /api/raw/files/<raw|reconstructed>/<name>:
// the raw and reconstructed feed files, for the raw data viewer.
export async function GET(request, { params }) {
  const { path } = await params;
  const { search } = new URL(request.url);
  return proxy(`/raw/${path.map(encodeURIComponent).join("/")}${search}`);
}
