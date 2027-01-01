// Server-side only: where the API is and how the caller's token reaches it.
import { NextRequest, NextResponse } from "next/server";

export const BACKEND = process.env.BACKEND_URL || "http://127.0.0.1:8009";

// The demo login asks the API's demo issuer for a token. That endpoint exists
// only in the demo and integration profiles. Anywhere else an identity-aware
// proxy in front of the dashboard must supply the Authorization header.
export const DEMO_LOGIN = process.env.DEMO_LOGIN === "true";

export const SESSION_COOKIE = "vg_session";

// Browsers attach the session cookie to requests from this site only
// (SameSite=Strict). Checking Origin as well covers older browsers.
export function crossSite(request: NextRequest): boolean {
  const origin = request.headers.get("origin");
  if (!origin) return request.headers.get("sec-fetch-site") === "cross-site";
  try {
    return new URL(origin).host !== request.headers.get("host");
  } catch {
    return true;
  }
}

export function problem(status: number, error: string, message: string) {
  return NextResponse.json({ detail: { error, message } }, { status });
}
