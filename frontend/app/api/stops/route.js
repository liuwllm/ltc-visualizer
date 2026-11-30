import { proxy } from "./backend";

// GET /api/stops?q=<text>: stop search.
export async function GET(request) {
  const q = new URL(request.url).searchParams.get("q") ?? "";
  return proxy(`/stops?${new URLSearchParams({ q })}`);
}
