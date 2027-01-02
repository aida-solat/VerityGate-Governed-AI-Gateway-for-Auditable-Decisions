// Calls go through this site's /api route, which adds the caller's token.
export type GateStatus = "allowed" | "warned" | "needs_review" | "rejected";

export interface Citation {
  doc_id: string;
  revision: number;
  chunk: number;
  snippet: string;
  score: number;
  source: string | null;
  retrieval: Record<string, number | null>;
}

export interface Evaluation {
  faithfulness: number;
  citation_coverage: number;
  policy_score: number;
  passed: boolean;
  failed_checks: string[];
  policy: string;
  policy_version: string;
  combined_with: string[];
  human_review_required: boolean;
  judge: string;
  judge_fallback_reason: string | null;
  rationale: string | null;
}

export interface Receipt {
  tenant_id: string;
  seq: number;
  event_hash: string;
}

export interface CompletionResponse {
  decision_id: string;
  status: GateStatus;
  output: string;
  provider: string;
  domain: string;
  requested_risk: string;
  risk_level: string;
  citations: Citation[];
  evaluation: Evaluation;
  cost_usd: number;
  latency_ms: number;
  timings: Record<string, number>;
  cached: boolean;
  cache: { match: string; source_decision_id: string } | null;
  receipt: Receipt | null;
}

export interface Outcome {
  decision_id: string;
  status: GateStatus;
  gate_status: GateStatus;
  released: boolean;
  output: string | null;
  corrected: boolean;
  erased: boolean;
}

export interface LedgerEntry {
  decision_id: string;
  seq: number;
  status: GateStatus;
  gate_status: GateStatus;
  requested_risk: string;
  risk_level: string;
  provider: string;
  domain: string;
  requester_subject: string;
  faithfulness: number;
  citation_coverage: number;
  policy_score: number;
  cost_usd: number;
  latency_ms: number;
  cached: boolean;
  reviewer_subject: string | null;
  review_action: string | null;
  created_at: string;
  event_hash: string;
  prev_hash: string;
  provenance: {
    // Decisions recorded before 1.3 have no `combined_with`.
    evaluation: Omit<Evaluation, "combined_with"> & { combined_with?: string[] };
    citations: Omit<Citation, "snippet">[];
    retrieval?: { method: string; degraded: string[] };
    cache?: { source_decision_id: string };
  };
}

export interface QueueItem {
  decision_id: string;
  status: GateStatus;
  risk_level: string;
  domain: string;
  requester_subject: string;
  faithfulness: number;
  citation_coverage: number;
  failed_checks: string[];
  human_review_required: boolean;
}

export interface DecidedItem {
  decision_id: string;
  status: GateStatus;
  risk_level: string;
  domain: string;
  reviewer_subject: string;
  review_action: string;
}

export interface ReviewNote {
  note: string | null;
  erased: boolean;
}

export interface ReviewContent {
  prompt: string;
  output: string;
  citations: Citation[];
  failed_checks: string[];
  human_review_required: boolean;
}

export interface Verification {
  valid: boolean;
  entries: number;
  events: number;
  reason: string | null;
}

export interface Anchoring {
  status: "not_configured" | "anchored" | "missing" | "invalid";
  detail: string | null;
  events: number;
  anchored_through: number;
  unanchored_tail: number;
}

export interface LedgerEvent {
  seq: number;
  event_type: string;
  decision_id: string | null;
  created_at: string;
  event_hash: string;
  envelope: string;
}

export interface EvidenceDocument {
  doc_id: string;
  title: string;
  source: string;
  domain: string;
  classification: number;
  groups: string[];
  revision: number;
  chunks: number;
  active: boolean;
}

export interface Member {
  subject: string;
  roles: string[];
  clearance: number;
  groups: string[];
  active: boolean;
}

export interface TenantView {
  tenant_id: string;
  name: string;
  roles: string[];
  permissions: string[];
  domains: string[];
}

export interface Me {
  subject: string;
  tenants: TenantView[];
  deployment_profile: string;
  provider_mode: "mock" | "live";
  retrieval: string;
}

export interface DemoPerson {
  subject: string;
  memberships: { tenant: string; roles: string[] }[];
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

// The API's own message, without internals. Statuses that need the user to do
// something get words for it.
async function read<T>(response: Response): Promise<T> {
  if (response.ok) {
    return (response.status === 204 ? undefined : await response.json()) as T;
  }
  let message = "";
  try {
    const { detail } = await response.json();
    message = typeof detail === "string" ? detail : Array.isArray(detail)
      ? detail.map((d) => d.msg).join("; ")
      : detail.message;
    if (detail?.request_id) message += ` Ledger ID ${detail.request_id.slice(0, 12)}.`;
  } catch {
    message = "The server sent an unreadable answer.";
  }
  if (response.status === 401) message = "Your session has ended. Sign in again.";
  if (response.status === 429) {
    message = `Request limit reached. Try again in ${response.headers.get("Retry-After")} seconds.`;
  }
  throw new ApiError(response.status, message);
}

export function apiFor(tenant: string | null) {
  const call = <T,>(path: string, method = "GET", body?: unknown, extra?: HeadersInit) =>
    fetch(`/api${path}`, {
      method,
      headers: {
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        ...(tenant ? { "X-VerityGate-Tenant": tenant } : {}),
        ...extra,
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    }).then(read<T>);

  return {
    me: () => call<Me>("/me"),
    complete: (body: { prompt: string; risk_level: string; domain: string; use_rag: boolean }) =>
      call<CompletionResponse>("/ai/complete", "POST", body, {
        "Idempotency-Key": crypto.randomUUID(),
      }),
    myDecisions: () => call<LedgerEntry[]>("/decisions?limit=50"),
    outcome: (id: string) => call<Outcome>(`/decisions/${id}`),
    decided: () => call<DecidedItem[]>("/review/decided"),
    note: (id: string) => call<ReviewNote>(`/review/${id}/note`, "POST"),
    queue: () => call<QueueItem[]>("/review/queue"),
    open: (id: string) => call<ReviewContent>(`/review/${id}/open`, "POST"),
    review: (
      id: string,
      body: { decision: string; note?: string; corrected_output?: string },
    ) => call<LedgerEntry>(`/review/${id}`, "POST", body),
    ledger: () => call<LedgerEntry[]>("/ledger?limit=100"),
    events: () => call<LedgerEvent[]>("/ledger/events?limit=50"),
    verify: () => call<Verification>("/ledger/verify"),
    anchoring: () => call<Anchoring>("/ledger/anchoring"),
    evidence: () => call<EvidenceDocument[]>("/evidence"),
    publish: (id: string, body: unknown) =>
      call<EvidenceDocument>(`/evidence/${encodeURIComponent(id)}`, "PUT", body),
    revoke: (id: string) => call<void>(`/evidence/${encodeURIComponent(id)}`, "DELETE"),
    members: () => call<Member[]>("/members"),
  };
}

export type Api = ReturnType<typeof apiFor>;

export const session = {
  info: () =>
    fetch("/session").then(read<{ demo: boolean; signed_in: boolean; people: DemoPerson[] }>),
  signIn: (subject: string) =>
    fetch("/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ subject }),
    }).then(read<{ ok: boolean }>),
  signOut: () => fetch("/session", { method: "DELETE" }).then(read<{ ok: boolean }>),
};
