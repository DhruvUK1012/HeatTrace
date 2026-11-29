// Server-only: the route handlers use this to switch between the mock JSON
// and the cloud read API. HT_API_KEY is read here and never reaches the
// browser (no NEXT_PUBLIC_ prefix, and no client component imports this file).
import { NextResponse } from "next/server";

const TIMEOUT_MS = 8000;

// Mock is the default, so a fresh clone or a preview deploy with no env vars
// still renders. Set HT_USE_MOCK=false to read from AWS.
export function mockMode(): boolean {
  return process.env.HT_USE_MOCK !== "false";
}

// Forwards a request to HT_API_URL + path with the x-api-key header.
// Only real JSON is passed through: a 2xx JSON body as is, and a 4xx JSON body
// (for example an unknown worker) with its status. A 4xx that is not JSON
// (API Gateway's HTML or text error pages) becomes a JSON { error } with the
// same status. Everything else becomes a 502 with a JSON { error } body that
// carries the read API's own error message when it sent one.
export async function proxy(path: string, init: RequestInit = {}): Promise<NextResponse> {
  const base = process.env.HT_API_URL;
  const key = process.env.HT_API_KEY;
  if (!base || !key) {
    return NextResponse.json(
      { error: "HT_API_URL and HT_API_KEY must be set when HT_USE_MOCK=false." },
      { status: 500 }
    );
  }

  try {
    const res = await fetch(base.replace(/\/$/, "") + path, {
      ...init,
      headers: { ...init.headers, "x-api-key": key },
      cache: "no-store",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    const type = res.headers.get("content-type") ?? "";
    const isJson = /^application\/(.+\+)?json\b/i.test(type);
    const isClientError = res.status >= 400 && res.status < 500;

    if (isJson && (res.ok || isClientError)) {
      return new NextResponse(await res.text(), {
        status: res.status,
        headers: { "content-type": type },
      });
    }
    if (isClientError) {
      return NextResponse.json(
        { error: `Read API returned ${res.status} for ${path}.` },
        { status: res.status }
      );
    }
    if (res.ok) {
      return NextResponse.json(
        { error: `Read API sent ${type || "an unlabelled body"} instead of JSON for ${path}.` },
        { status: 502 }
      );
    }
    // 5xx: keep read_api's own message (it names the bad table item and the
    // Lambda request id), so the dashboard shows what actually went wrong.
    const detail = await upstreamError(res, isJson);
    return NextResponse.json(
      { error: `Read API returned ${res.status} for ${path}${detail ? `: ${detail}` : "."}` },
      { status: 502 }
    );
  } catch (err) {
    const reason = err instanceof Error ? err.message : String(err);
    return NextResponse.json(
      { error: `Read API unreachable for ${path}: ${reason}` },
      { status: 502 }
    );
  }
}

// The { error } from a JSON error body, or a short slice of a text body
// (API Gateway's own 5xx pages, such as "Internal Server Error").
async function upstreamError(res: Response, isJson: boolean): Promise<string> {
  const text = (await res.text()).trim();
  if (isJson) {
    try {
      const body: unknown = JSON.parse(text);
      if (body && typeof body === "object" && "error" in body && typeof body.error === "string") {
        return body.error;
      }
    } catch {
      // Labelled JSON but not parseable: show the raw text below.
    }
  }
  return text.slice(0, 300);
}
