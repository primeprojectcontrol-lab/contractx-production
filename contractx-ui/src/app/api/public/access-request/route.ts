import { NextRequest, NextResponse } from "next/server";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

function respond(body: object, status: number) {
  return NextResponse.json(body, { status, headers: { "Cache-Control": "no-store" } });
}

export async function POST(request: NextRequest) {
  const origin = request.headers.get("origin");
  // This only blocks some browser-origin abuse; it is not authorization or rate limiting.
  const allowed = new Set([new URL(request.url).origin, "https://contractx.co", "https://www.contractx.co"]);
  if (origin && !allowed.has(origin)) return respond({ ok: false, error: "Invalid request origin." }, 403);
  if (!request.headers.get("content-type")?.toLowerCase().startsWith("application/json"))
    return respond({ ok: false, error: "Invalid content type." }, 415);
  const raw = await request.text();
  if (raw.length > 8192) return respond({ ok: false, error: "Request too large." }, 413);
  let body: unknown;
  try { body = JSON.parse(raw); } catch { return respond({ ok: false, error: "Invalid JSON." }, 400); }
  if (!body || typeof body !== "object" || Array.isArray(body))
    return respond({ ok: false, error: "Invalid form submission." }, 400);

  // Use the backend's private URL or public backend base URL, not a secret token in the browser.
  const base = process.env.CONTRACTX_FASTAPI_URL?.replace(/\/$/, "");
  if (!base) {
    console.error("EOI proxy: CONTRACTX_FASTAPI_URL missing");
    return respond({ ok: false, error: "Registration service unavailable." }, 503);
  }
  try {
    const response = await fetch(`${base}/api/v1/access-requests`, {
      method: "POST", cache: "no-store", signal: AbortSignal.timeout(20000),
      headers: { "Content-Type": "application/json", "Origin": origin ?? "https://www.contractx.co" },
      body: JSON.stringify(body),
    });
    const data: unknown = await response.json().catch(() => null);
    if (response.status === 201 && data && typeof data === "object" &&
        (data as { success?: unknown }).success === true &&
        typeof (data as { request_id?: unknown }).request_id === "string") {
      return respond({ ok: true, request_id: (data as { request_id: string }).request_id }, 201);
    }
    console.error("EOI backend request rejected", { status: response.status });
    const clientError = response.status === 422 ? "Please check your information and try again." :
      response.status === 403 ? "Registration was not permitted." :
      "We could not save your registration. Please try again or email info@contractx.co.";
    return respond({ ok: false, error: clientError }, response.status >= 400 && response.status < 500 ? response.status : 503);
  } catch (error) {
    console.error("EOI backend unreachable", error instanceof Error ? error.name : "unknown");
    return respond({ ok: false, error: "Registration service temporarily unavailable." }, 503);
  }
}
