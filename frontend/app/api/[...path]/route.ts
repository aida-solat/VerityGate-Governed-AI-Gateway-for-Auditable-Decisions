// Forwards dashboard requests to the API with the caller's token. The browser
// never sees the token, and only the API decides what the caller may do.
import { NextRequest, NextResponse } from "next/server";
import { BACKEND, DEMO_LOGIN, SESSION_COOKIE, crossSite, problem } from "@/lib/server";

export const dynamic = "force-dynamic";

const AREAS = new Set([
  "me", "ai", "decisions", "review", "ledger", "policies", "evidence", "members", "health",
]);

async function forward(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
) {
  const params = await context.params;
  // Next.js already resolves dots. If it ever did not, `fetch` would, after this check.
  const climbs = params.path.some((part) => /^\.{1,2}$/.test(part));
  if (climbs || !AREAS.has(params.path[0])) return problem(404, "not_found", "No such API.");
  if (request.method !== "GET" && crossSite(request)) {
    return problem(403, "cross_site", "Requests must come from the dashboard itself.");
  }
  const headers = new Headers({ Accept: "application/json" });
  const token = DEMO_LOGIN ? request.cookies.get(SESSION_COOKIE)?.value : undefined;
  const authorization = token
    ? `Bearer ${token}`
    : DEMO_LOGIN ? null : request.headers.get("authorization");
  if (authorization) headers.set("Authorization", authorization);
  for (const name of ["content-type", "x-veritygate-tenant", "idempotency-key"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const path = params.path.map(encodeURIComponent).join("/");
  try {
    const response = await fetch(`${BACKEND}/${path}${request.nextUrl.search}`, {
      method: request.method,
      headers,
      body: request.method === "GET" ? undefined : await request.arrayBuffer(),
      cache: "no-store",
      redirect: "manual",
    });
    const passed = new Headers({ "Cache-Control": "no-store" });
    for (const name of ["content-type", "retry-after", "idempotency-replayed"]) {
      const value = response.headers.get(name);
      if (value) passed.set(name, value);
    }
    return new NextResponse(response.status === 204 ? null : response.body, {
      status: response.status,
      headers: passed,
    });
  } catch {
    return problem(502, "api_unreachable", "The API does not answer.");
  }
}

export { forward as GET, forward as POST, forward as PUT, forward as DELETE };
