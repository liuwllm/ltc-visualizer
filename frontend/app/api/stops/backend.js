// The browser can't reach the backend (it's only on the Docker network), so
// the stop panel's live requests go through these route handlers.
const BACKEND_URL = process.env.BACKEND_URL ?? "http://localhost:3000";

export async function proxy(path) {
  try {
    const res = await fetch(`${BACKEND_URL}${path}`, { cache: "no-store" });
    return new Response(await res.text(), {
      status: res.status,
      headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
    });
  } catch {
    return Response.json({ error: "backend unavailable" }, { status: 502 });
  }
}
