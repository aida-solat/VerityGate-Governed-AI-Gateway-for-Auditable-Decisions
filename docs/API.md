# API and permissions

Every route except the health checks needs `Authorization: Bearer <token>`. The token proves who the caller is. Roles, clearance and groups come from the `memberships` table, never from the token or the request.

A member of several tenants names one in the `X-VerityGate-Tenant` header. The header only selects among memberships the caller already has.

## Roles

| Role | May |
| --- | --- |
| `operator` | Ask questions and read the outcome of their own |
| `reviewer` | List, open and decide withheld answers, except their own requests |
| `auditor` | Read and verify the tenant's ledger, without prompts or answers |
| `admin` | Manage members and evidence, except their own membership |

A person can have several roles. Nobody inherits another role.

## Routes

| Route | Permission |
| --- | --- |
| `POST /ai/complete` | `completion:create` |
| `GET /decisions` · `GET /decisions/{id}` | `decision:read_own` |
| `GET /review/queue` · `POST /review/{id}/open` · `POST /review/{id}` | `review:decide` |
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

- `domain` must belong to the tenant. Without it, the tenant's default domain is used.
- `risk_level` is a request. The response shows `requested_risk` and the effective `risk_level`.
- `provider` forces one provider. It is never replaced by another.
- Send an `Idempotency-Key` header (8 to 200 characters) when retrying. The same key and request return the same decision for 24 hours, with `Idempotency-Replayed: true`.

The response has the answer or a withholding message, `citations` with document revision and how each was found, `evaluation`, `usage` with costs, `timings`, and a `receipt` of `seq` and `event_hash`. Keep the receipt outside the system to check later that the event still exists: `GET /ledger/verify?seq=...&event_hash=...`.

`usage.unknown_cost_calls` counts failed calls that a vendor may still bill. Their cost is not in the sums.

## Errors

Errors have the form `{"detail": {"error": "...", "message": "..."}}`. Input validation uses FastAPI's list format.

| Status | `error` | Meaning |
| --- | --- | --- |
| 400 | `tenant_required`, `domain_required` | Choose one |
| 401 | | No usable token. The reason is only logged. |
| 403 | `not_a_member`, `permission_denied`, `domain_not_authorized` | Not allowed. An unknown tenant looks the same as a foreign one. |
| 403, 409 | `authorization_changed`, `evidence_changed` | It changed while the answer was prepared. Nothing was released. |
| 404 | | Not found in your tenant |
| 409, 403 | `above_your_clearance` | The answer uses evidence you may not read |
| 409 | `content_not_opened`, `own_request`, `not_awaiting_review`, `banned_by_current_policy` | The review is not possible |
| 409 | `idempotency_key_reused`, `idempotency_in_progress` | See above |
| 409 | `idempotency_claim_lost` | The request ran too long and a retry with its key took over. Nothing was released. Retry with the same key to get the other result. |
| 413 | `too_large` | Bodies are limited to 64 KB, evidence to 1 MB |
| 422 | `provider_selection` | Unknown or unapproved provider |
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
| `GET /` metadata | `GET /me` |
