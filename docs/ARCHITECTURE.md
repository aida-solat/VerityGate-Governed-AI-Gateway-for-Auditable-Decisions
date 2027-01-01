# VerityGate architecture

```mermaid
flowchart LR
    U[Dashboard or client] -->|token| A[Verify identity, membership, permission]
    A --> L1[Rate limit and admission]
    L1 --> C{Same request cached<br/>for the same access?}
    C -->|No| R[Search permitted evidence]
    R --> P[Approved provider]
    P --> E[Evaluate]
    E --> G[Deterministic gate]
    C -->|Yes| W
    G --> W[Recheck access and evidence,<br/>append to tenant ledger]
    W --> O[Answer or withholding message,<br/>with receipt]
    W -->|needs review| H[Reviewer opens and decides]
    H --> W2[Append review]
    S[External signer] -.->|reads events,<br/>signs checkpoints| W
```

The API is a FastAPI application. PostgreSQL holds tenants, evidence and ledgers. Redis holds the cache and shared limits, and can be lost without losing answers or records. The dashboard is a Next.js application that keeps the caller's token on its server side.

## Deployment profiles

| | `demo` | `integration` | `shared` |
| --- | --- | --- | --- |
| For | Trying it offline | The real stack on one machine | Anything other people can reach |
| Database | SQLite | PostgreSQL | PostgreSQL, no default password |
| Retrieval | In-memory keywords | Hybrid | Hybrid |
| Sign-in | Demo issuer | Demo issuer allowed | Your identity provider |
| Redis | Optional | Optional | Required |

The profile is independent of `PROVIDER_MODE`, which is `mock` or `live`. Unsafe combinations stop startup. So does a PostgreSQL role that could bypass row-level security, a table where it is not forced, or an old schema.

## Identity and tenants

The API accepts tokens with an asymmetric signature from one configured issuer, for its own audience, with the time claims it requires. Keys come from a configured location, never from the token.

Each request resolves the caller's membership from the database. A session is then bound to one tenant, and isolation is applied twice:

- **In code.** Every query filters by the bound tenant. An unbound session raises an error.
- **In PostgreSQL.** Row-level security is enabled and forced on every tenant table. The tenant is set for each transaction, so a pooled connection cannot keep it. The API connects as a role that owns nothing, and cannot change or delete ledger events.

Access is checked again in the transaction that releases an answer. If the caller's membership or the cited evidence changed in the meantime, the answer is discarded and a `release_blocked` event is written.

SQLite has no row-level security. That is why it is limited to the demo profile.

## Policy and gate

Policies are [YAML files](../backend/app/governance/policies), one per domain. Their version is a digest of their content. Invalid files stop startup. The tenant's configuration lists its domains and can raise the minimum risk and narrow the providers.

| Outcome | When |
| --- | --- |
| `rejected` | The answer contains a banned phrase, at any risk level |
| `needs_review` | The policy requires a person at this risk level, or required citations are missing |
| `allowed` | Every check passes |
| `needs_review` | High risk and any failed check, or medium risk and more than one |
| `warned` | Any other failed check. The answer is released with a warning. |

The first matching row applies. The bundled underwriting, healthcare and anti-money-laundering policies require a person at high risk. The model does not choose the outcome. If the optional LLM judge is on, two scores come from a model and can influence it. An unusable verdict falls back to the heuristic scores, and the reason is recorded.

## Providers

| Failure | Retried | Other provider, if enabled | Opens the circuit |
| --- | --- | --- | --- |
| Timeout, rate limit, connection error, 5xx | yes | yes | yes |
| Empty or truncated answer | yes | yes | no |
| Authentication, unknown model | no | yes | yes |
| Invalid request, refusal, unrecognized error | no | no | no |

All stages share one request deadline. SDK retries are disabled so that these limits hold. A provider that ignores cancellation cannot hold the caller, and the number of such abandoned calls is limited.

The circuit breaker counts failures per provider and model. After five in a row it skips the provider for 30 seconds, then lets one probe through. Failover is off by default because it sends data to a second vendor. A forced provider is never replaced. An answer from a second provider passes the same evaluation and gate.

## Cache and idempotency

A cached answer is reused only for an identical request by someone with identical access, under the same policy, evidence and configuration versions, within an hour. Before use it is compared with its source decision in the ledger. A hit is a new decision with its own event.

An idempotency key covers client retries. The first request claims the key for a limited time and completes it in the same transaction as the decision. If its worker dies, the claim runs out and a retry takes over.

A worker that is only slow may still be running at that point. Every claim therefore has a random owner, which is checked inside the transaction that records the decision. A worker that lost its claim records no decision and releases nothing. Its work appears in the ledger as `release_blocked`. It also cannot complete or free the claim of its successor.

This gives one recorded decision per key. It does not give one model call per key: after a crash or a takeover the provider is asked again, and may bill again.

## Ledger

Each tenant has a chain. An event's hash covers its whole envelope: tenant, sequence, previous hash, type, time, actor with roles, and body. A decision's body has the effective risk, policy rules and version, evidence references, scores, provider attempts, costs, cache source and digests of the raw text.

| Table | Holds | The API's role may |
| --- | --- | --- |
| `tenant_events` | The chain | Add |
| `tenant_decisions` | Current state | Add, and set the review once |
| `decision_content` | Prompt, answer, evidence text, review note and correction | Add, and set the review fields |

Appends take a lock per tenant, so tenants do not wait for each other. Unique constraints refuse a fork even without the lock. If an event cannot be written, nothing is released.

Raw text is separate so that an operator can erase it. The digests stay and the chain remains valid.

`GET /ledger/verify` recomputes the chain and compares every column and text with it. It finds edits. It cannot find a chain that was rebuilt from scratch, because the hashes are not secret.

### Checkpoints

The [checkpointer](../checkpointer/vgcheckpoint.py) is a separate program with its own Ed25519 key. It exports the events as an auditor, recomputes them with its own code, and signs the newest hash. It refuses to sign a ledger that contradicts what it signed before. Verifiers need only the public trust file.

A rebuilt or truncated ledger then fails verification, up to the newest checkpoint. Later events are protected by the next one. The API can read checkpoints, show how much is covered, and stop releasing answers if `CHECKPOINT_MAX_AGE_SECONDS` is exceeded. It never has a signing key.

### Older ledgers

Records from v1.2.1 and earlier, and from unreleased 1.3 builds, stay in their own tables with their original hashes. They belong to no tenant, are not served by the API, and can be verified with `python -m app.admin verify-legacy`.

## Trade-offs

| Decision | Consequence | Reconsider when |
| --- | --- | --- |
| Commit before answering | Every answer can be looked up. A database outage stops answers. | Availability matters more than a complete record. |
| One lock per tenant ledger | No forks. A tenant's decisions are written one at a time, at a few milliseconds each. | One tenant needs hundreds of decisions per second. |
| Exact-match cache | Few hits, and no answer to another question. Real embeddings also place "approve Alice, reject Bob" above 0.92 similarity with its opposite. | Not for consequential questions. |
| Retrieval models inside the API process | No text leaves the process. CPU limits throughput, and a busy tenant slows others down. | Retrieval needs to scale separately. |
| Concurrency limits per process | Simple. With N replicas a tenant can have N times as much work running. | Strict global limits are needed. |
| One review per decision | No conflicting outcomes. A mistaken review cannot be undone. | Appeals or several reviewers are needed. |

## Implementation map

| Concern | Source |
| --- | --- |
| Request flow | [service.py](../backend/app/service.py) |
| Tokens, roles, memberships | [security/](../backend/app/security) |
| Tables, tenant binding, locks | [db.py](../backend/app/db.py) |
| Migrations and row-level security | [migrations/](../backend/app/migrations), [migrate.py](../backend/app/migrate.py) |
| Retrieval | [rag/](../backend/app/rag) |
| Providers, retries, failover | [providers/](../backend/app/providers) |
| Breaker, rates, admission | [limits/](../backend/app/limits) |
| Policy, gate, ledger, checkpoints | [governance/](../backend/app/governance) |
| External signer | [checkpointer/](../checkpointer) |
| Dashboard | [frontend/](../frontend/app/page.tsx) |
