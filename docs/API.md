# API and permissions

Every route except the health checks needs `Authorization: Bearer <token>`. The token proves who the caller is. Roles, clearance and groups come from the `memberships` table, never from the token or the request.

A member of several tenants names one in the `X-VerityGate-Tenant` header. The header only selects among memberships the caller already has.

## Roles

| Role | May |
| --- | --- |
| `operator` | Ask questions and read the outcome of their own |
| `reviewer` | List, open and decide withheld answers, and read notes, except on their own requests |
| `auditor` | Read and verify the tenant's ledger, without prompts or answers, and read reviewers' notes |
| `admin` | Manage members and evidence, except their own membership |

A person can have several roles. Nobody inherits another role.

## Routes

| Route | Permission |
| --- | --- |
| `POST /ai/complete` | `completion:create` |
| `GET /decisions` · `GET /decisions/{id}` | `decision:read_own` |
| `GET /review/queue` · `GET /review/decided` · `POST /review/{id}/open` · `POST /review/{id}` | `review:decide` |
| `POST /review/{id}/note` | `review:read_note` (reviewer, auditor) |
| `GET /ledger` · `GET /ledger/{id}` · `GET /ledger/{id}/events` · `GET /ledger/events` · `GET /ledger/verify` · `GET /ledger/anchoring` | `ledger:read` |
| `GET /policies` · `GET /policies/{domain}` | `policy:read` (every role) |
| `GET /evidence` | `evidence:read` |
| `PUT /evidence/{doc_id}` · `DELETE /evidence/{doc_id}` | `evidence:manage` |
| `GET /members` · `PUT /members/{subject}` | `member:manage` |
| `GET /me` | any valid token |
| `GET /health` · `GET /ready` | public, no details |
| `GET /metrics` | `METRICS_TOKEN`, absent if unset |
| `GET /demo/people` · `POST /demo/token` | public, and only mounted with the demo issuer |

A [test](../backend/tests/test_auth.py) compares this list with what each route enforces, and fails if a route is added without a permission.

## Completion

```json
{"prompt": "...", "domain": "underwriting", "risk_level": "low", "use_rag": true,
 "provider": null, "metadata": {}}
```

- `domain` must be one the caller may work in. Without it, the tenant's default domain is used.
- `domain` and `risk_level` are claims. The server can add the rules of other domains and raise the risk. The response shows them in `evaluation.combined_with`, `requested_risk` and `risk_level`. A domain that is reserved for others appears as `another domain`. [Whose rules apply](ARCHITECTURE.md#whose-rules-apply) explains when.
- `provider` forces one provider. It is never replaced by another.
- Send an `Idempotency-Key` header (8 to 200 characters) when retrying. The same key and request return the same decision for 24 hours, with `Idempotency-Replayed: true`, or say why it can no longer be shown. If a reviewer has corrected or rejected a released answer since, the retry returns that result. The `receipt` is always that of the original decision.

The response has the answer or a withholding message, `citations` with document revision and how each was found, `evaluation`, `usage` with costs, `timings`, and a `receipt` of `seq` and `event_hash`. Keep the receipt outside the system to check later that the event still exists: `GET /ledger/verify?seq=...&event_hash=...`.

`usage.unknown_cost_calls` counts failed calls that a vendor may still bill. Their cost is not in the sums.

## Evidence

```json
{"title": "...", "source": "...", "text": "...",
 "domain": "underwriting", "classification": 2, "groups": ["credit-risk"]}
```

`classification` is 0 (public), 1 (internal) or 2 (restricted). `domain` and `classification` are required for a new document. In a revision, `domain`, `classification` and `groups` may be left out and then stay as they are. A value that would let more people see the document is refused.

## Errors

Errors have the form `{"detail": {"error": "...", "message": "..."}}`. Input validation uses FastAPI's list format, without repeating the refused value.

| Status | `error` | Meaning |
| --- | --- | --- |
| 400 | `tenant_required`, `domain_required` | Choose one |
| 401 | | No usable token. The reason is only logged. |
| 403 | `not_a_member`, `permission_denied`, `domain_not_authorized` | Not allowed. An unknown tenant looks the same as a foreign one. |
| 403, 409 | `authorization_changed`, `evidence_changed`, `content_erased` | It changed during the request. Nothing was released or published. |
| 404 | | Not found in your tenant |
| 409, 403 | `above_your_clearance` | The answer uses evidence you may not read |
| 409 | `content_not_opened`, `own_request`, `not_awaiting_review`, `banned_by_current_policy`, `content_redacted`, `domain_not_authorized` | The review is not possible |
| 409 | `not_reviewed` | There is no note yet |
| 409 | `protection_reduced` | The revision would widen access. `fields` says how. Nothing was published. |
| 409 | `idempotency_key_reused`, `idempotency_in_progress` | See above |
| 409 | `idempotency_evidence_changed`, `idempotency_policy_changed` | The earlier answer is no longer valid. Ask again with a new key. |
| 410 | `content_erased` | The text of this decision was erased for good. `request_id` names the record. Nothing was asked again. |
| 409 | `idempotency_claim_lost` | The request ran too long and a retry with its key took over. Nothing was released. Retry with the same key to get the other result. |
| 413 | `too_large` | Bodies are limited to 64 KB, evidence to 1 MB |
| 422 | `provider_selection`, `policy_conflict` | Unknown or unapproved provider, or the policies that apply approve no common one |
| 422 | `invalid_value` | The database cannot store a value, such as a NUL character |
| 429 | `rate_limit_minute`, `rate_limit_day` | See `Retry-After` |
| 502, 503, 504 | `provider_failure` | No provider answered. The `kind` and attempts are included. |
| 503 | `queue_full`, `queue_timeout` | Too much concurrent work |
| 503 | `retrieval_unavailable`, `ledger_unavailable`, `database_unavailable`, `checkpoint_stale` | Something required is missing, so nothing was released |

## Changes from v1.2.1

There is no anonymous access and no compatibility mode for it.

| v1.2.1 | Now |
| --- | --- |
| Open to anyone | Token, membership and permission required |
| `reviewer` in the review body | Taken from the token. Sending it is an error. |
| Review without seeing the answer | `POST /review/{id}/open` first |
| `GET /ledger` shows one global ledger | One ledger per tenant, for auditors |
| `decision_hash`, `input_hash`, `evidence_hash` | `event_hash`, with digests inside the event `envelope` |
| Unknown `domain` uses the default policy | 403 |
| `default` is the weakest policy | `default` is held to the rules of all the tenant's domains |
| `GET /` metadata | `GET /me` |
