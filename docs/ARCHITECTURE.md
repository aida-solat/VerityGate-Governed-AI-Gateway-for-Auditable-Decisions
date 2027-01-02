# VerityGate architecture

```mermaid
flowchart LR
    U[Dashboard or client] -->|token| A[Verify identity, membership, permission]
    A --> L1[Rate limit and admission]
    L1 --> C{Same request cached<br/>for the same access?}
    C -->|No| R[Search permitted evidence]
    R --> D[Add the rules of<br/>every domain concerned]
    D --> P[Approved provider]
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

Policies are [YAML files](../backend/app/governance/policies), one per domain. Their version is a digest of their content. Invalid files stop startup. The tenant's configuration lists its domains and can raise the minimum risk, narrow the providers, and reserve a domain for members of certain groups.

### Whose rules apply

A request names a domain and a risk level. Both are claims. The server decides which policies apply, records them with the reason, and holds the request to the strictest combination: the highest thresholds, all banned phrases, required citations and mandatory reviews of any of them, and only providers that all of them approve. If no provider is left, the request is refused.

| Request | Rules |
| --- | --- |
| A workflow domain, and its evidence matches the question best | That domain |
| A workflow domain, but evidence of another domain matches at least as well | Both |
| A question that asks for a decision in the words of another domain, such as "should we approve" for underwriting | Both |
| Nothing matches, or the search is off, so that nothing shows what it is about | Every domain of the tenant |
| The general-purpose domain `default`, or no domain if that is the tenant's default | Every domain of the tenant. It searches all of their evidence, so it is never the weaker choice. |
| A domain the tenant lacks, or the member may not use | Refused |

| Risk | Meaning |
| --- | --- |
| Requested | The caller's own statement. `low` and `medium` are for information, `high` is for a decision about a case. |
| Raised by policy or tenant | The highest minimum of all domains that apply. Set `min_risk: high` where every request is a decision. |
| Raised by wording | Phrases such as "should we approve" make it `high`, whichever domain is named. |

Matching compares the closest passage of each domain that the caller may see. Together with the phrases it is a safety net and not a classifier. It can only add rules, so an error costs a review. On the synthetic [evaluation](RETRIEVAL.md#does-the-server-notice-the-wrong-domain) it missed 2 of 87 wrongly declared domains. Someone who words a question for one domain and means another can avoid it. It also sees only evidence that the caller may see, so a domain that is reserved for others is recognized by its wording alone. The dependable controls are on the server: give each person or service account only the domains of its workflow, with `groups`, and set their minimum risk.

The same combination is used for the cache key, a second provider, the gate, a reviewer's approval and retries. A reviewer must be allowed to work in every domain whose rules applied. So if domains are reserved, somebody has to be a reviewer for all of them: a question under `default`, or without matching evidence, concerns them all. `app.admin` warns if there is nobody. Callers see which domains were added, except the names and thresholds of domains that are reserved for others. An answer is not replayed if the rules have changed since.

### Gate

| Outcome | When |
| --- | --- |
| `rejected` | The answer contains a banned phrase, at any risk level |
| `needs_review` | The policy requires a person at this risk level, or required citations are missing |
| `allowed` | Every check passes |
| `needs_review` | High risk and any failed check, or medium risk and more than one |
| `warned` | Any other failed check. The answer is released with a warning. |

The first matching row applies. The bundled underwriting, healthcare and anti-money-laundering policies require a person at high risk. The model does not choose the outcome. If the optional LLM judge is on, two scores come from a model and can influence it. An unusable verdict falls back to the heuristic scores, and the reason is recorded.

## Evidence

Each publication is a new revision. A new document must state its domain and classification. A revision keeps the domain, classification and groups that it does not mention, also after a withdrawal. It can narrow access. It is refused if it would widen it, and there is no command to declassify a document. An administrator can still publish the same text as another document, which then states its own classification in the ledger.

The rules are settled inside the transaction that publishes, after checking again that the administrator still has the right. Past answers follow both the rules of the revision they cite and the current rules of the document.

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

An idempotency key covers client retries. It returns the earlier decision, unless the access, rules or evidence behind it changed (409) or its text was erased (410). None of these asks a model again. The first request claims the key for a limited time and completes it in the same transaction as the decision. If its worker dies, the claim runs out and a retry takes over.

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

Raw text is separate so that an operator can erase it. The digests stay and the chain remains valid. Erased text is not returned by the cache or a retry, and nothing can be approved or corrected afterward, because the citations are gone as well. The explanation that an LLM judge may give is discarded, because it can quote the answer.

A reviewer's note can be read by reviewers and auditors whose clearance covers the decision's evidence, and not by the person who asked. Reading it is an event, like opening the answer, because a note can repeat what was withheld.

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
