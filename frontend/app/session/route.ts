// Demo sign-in: choose a synthetic person. Disabled unless DEMO_LOGIN=true.
import { NextRequest, NextResponse } from "next/server";
import { BACKEND, DEMO_LOGIN, SESSION_COOKIE, crossSite, problem } from "@/lib/server";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest) {
  if (!DEMO_LOGIN) return NextResponse.json({ demo: false, signed_in: true, people: [] });
  const signed_in = request.cookies.has(SESSION_COOKIE);
  try {
    const response = await fetch(`${BACKEND}/demo/people`, { cache: "no-store" });
    return NextResponse.json({ demo: true, signed_in, people: response.ok ? await response.json() : [] });
  } catch {
    return problem(502, "api_unreachable", "The API does not answer.");
  }
}

export async function POST(request: NextRequest) {
  if (!DEMO_LOGIN) return problem(404, "not_found", "Demo sign-in is disabled.");
  if (crossSite(request)) return problem(403, "cross_site", "Not from the dashboard.");
  const { subject } = await request.json().catch(() => ({ subject: null }));
  const response = await fetch(`${BACKEND}/demo/token`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ subject: String(subject) }),
    cache: "no-store",
  }).catch(() => null);
  if (!response?.ok) return problem(401, "sign_in_failed", "No such demo user.");
  const { access_token, expires_in } = await response.json();
  const result = NextResponse.json({ ok: true });
  result.cookies.set(SESSION_COOKIE, access_token, {
    httpOnly: true,
    sameSite: "strict",
    secure: request.nextUrl.protocol === "https:",
    path: "/",
    maxAge: expires_in,
  });
  return result;
}

export async function DELETE(request: NextRequest) {
  if (crossSite(request)) return problem(403, "cross_site", "Not from the dashboard.");
  const result = NextResponse.json({ ok: true });
  result.cookies.delete(SESSION_COOKIE);
  return result;
}
