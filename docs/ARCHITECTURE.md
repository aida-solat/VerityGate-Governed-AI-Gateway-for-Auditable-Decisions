# VerityGate architecture

VerityGate makes a release decision after a provider returns an answer. The central interface is `POST /ai/complete`. Its response links the caller to a ledger record via `decision_id` and a ledger receipt. The dashboard uses the same HTTP interface as any other client.

```mermaid
flowchart LR
    UI[Dashboard or API client] --> R[Resolve provider and domain policy]
    R --> C{Identical allowed request cached?}
    C -->|Miss| E[Retrieve evidence]
    E --> M[Call approved provider]
    M -->|All attempts fail| F[Record failure, return error]
    M --> S[Score the output]
    S --> G[Apply risk gate]
    G --> L[(Decision ledger)]
    C -->|Hit| L
    L --> D[Decision response]
    L -->|Needs review| Q[Review queue]
    Q --> H[Record human outcome]
    H --> L
```

## Routing and providers

`PROVIDER_MODE` decides which providers exist. In `mock` mode only the offline mock is registered. In `live` mode only OpenAI and Anthropic adapters with an API key are registered, so no strategy or failure can route a live request to the mock. Ambiguous settings stop startup.

The default `risk` strategy favors cost for low risk, a quality/cost calculation for medium risk and quality for high risk, using static provider profiles. A policy can restrict vendors with `approved_providers`. A request that names an unknown or unapproved provider gets 422.

Each provider call has a timeout, a bounded number of retries with backoff, and a deadline for the whole completion. SDK retries are disabled so that these limits hold.

| Failure | Retried | Failover, if enabled | HTTP status |
| --- | --- | --- | --- |
| Timeout | yes | yes | 504 |
| Rate limit, connection error, 5xx | yes | yes | 503 |
| Empty or truncated answer | yes | yes | 502 |
| Authentication, unknown model | no | yes | 502 |
| Invalid request, vendor refusal, unrecognized error | no | no | 502 |

Failover is off by default because it sends the prompt and evidence to a second vendor. When on, it only uses providers the policy approves, and never replaces a provider the caller named. The second provider's answer goes through the same evaluation and gate. If every attempt fails, nothing is released and a `provider_failure` event records the attempts.

## Evidence

Retrieval filters the in-memory evidence store by domain, then ranks documents using 60% hashed-vector cosine similarity and 40% keyword overlap. Up to three positive-scoring matches become citations with their source and content hash. The four bundled documents cover underwriting and cold-chain logistics. A domain can have a policy even when it has no seeded evidence. PostgreSQL stores the decision ledger in Compose. The demo evidence index stays in application memory.

## Evaluation and release

At startup the API loads domain policies from YAML and refuses invalid files. Each policy provides thresholds for faithfulness, citation coverage and policy compliance, plus citation requirements and banned phrases. Its version is a digest of its content. A domain without a policy is evaluated against `default`, and the response sets `policy_fallback`. See the [policy files](../backend/app/governance/policies) and [evaluator](../backend/app/evaluation/pipeline.py).

The offline evaluator measures output/evidence similarity, the fraction of sentences similar to a citation and banned-phrase matches. With `USE_LLM_JUDGE=true`, a model supplies the faithfulness and compliance scores. `JUDGE_PROVIDER` selects it. If that is empty, the generating provider judges its own answer. Both scores must be JSON numbers from 0 to 1. Any other verdict is discarded, the heuristic runs, and `judge_fallback_reason` is set in the response, the ledger and a metric. Citation coverage and banned-phrase checks run in either mode.

| Risk | All checks pass | One ordinary failure | Multiple ordinary failures | Any banned phrase |
| --- | --- | --- | --- | --- |
| Low | allowed | warned | warned | rejected |
| Medium | allowed | warned | needs_review | rejected |
| High | allowed | needs_review | needs_review | rejected |

`allowed` and `warned` return the generated text. `needs_review` and `rejected` return a withholding message. The raw output is retained in the database. A high-risk answer that passes every check is released without a person. The rule matrix lives in the [risk gate](../backend/app/governance/risk.py).

## Cache and accounting

Only allowed answers are cached, and a hit requires an identical request: prompt, domain, risk, retrieval setting, forced provider and metadata. The key also contains the policy version, the evidence corpus version and a configuration version covering the application, evaluator, prompts, models, routing and judge settings.

- **Expiry.** Entries expire after `CACHE_TTL_SECONDS` (default one hour). A hit does not extend it.
- **Invalidation.** Changing a policy, a document or a covered setting changes the key, so old entries stop matching at once. The in-memory cache is also emptied by a restart. For Redis, delete the keys matching `vg:cache:v2:*`.
- **Integrity.** Before serving a hit, the gateway compares the answer, citations and evaluation with the source decision in the ledger. A mismatch, or an entry from another database, counts as a miss.
- **Provenance.** A hit gets a new decision ID, zero model cost, and a ledger event naming the source decision and its event hash.

A policy can set `semantic_cache: true` to also match similar prompts by cosine similarity, for low-risk requests only. No bundled policy does. The bundled embedding ignores word order, so prompts with opposite meanings can be identical to it.

Setting `REDIS_URL` selects the shared Redis adapter. Redis errors behave as misses. Cost values are estimates from configured token prices for the completion call. They exclude judge calls and failed attempts.

## Ledger and human review

The ledger has two linked parts, written in one transaction before the response is sent.

| | `decisions` | `ledger_events` |
| --- | --- | --- |
| Holds | Current state of each decision, with raw prompt, output and evidence | Append-only history: `decision`, `review`, `provider_failure`, `legacy_anchor` |
| Hash covers | Input, citation digest, output and original gate (unchanged since v0.1.0) | The full event: policy rules and version, citations, evaluation, provider attempts, cache source, digests of the raw text |
| Written by | Insert, then one review update | Insert only |

**Concurrency.** Appends take a single writer lock: `BEGIN IMMEDIATE` on SQLite, a transaction-scoped advisory lock on PostgreSQL. It works across threads, processes and hosts. Unique constraints on the event chain reject a fork even from a writer that skips the lock. Appends are therefore serialized, which limits write throughput. If the lock or database is unavailable, the API returns 503 and releases nothing.

**Reviews.** The dashboard lists `needs_review` records and supports approve or reject. The API also accepts `warned` records and supports `override` with a correction. Eligibility is checked under the writer lock, so the first review wins and any other gets 409. The original decision event never changes. Reviewer identity is caller-supplied and marked `self-reported`.

**Verification.** `GET /ledger/verify` recomputes both chains and compares every column of every record with its events, on one consistent snapshot. It reports edits, deletions, forks and records without an event.

**What it cannot show.** Hashes are unkeyed and stored beside the data. Someone with write access could rebuild the entire ledger or drop its newest events. Each completion returns a receipt, `ledger_seq` and `ledger_event_hash`. A receipt stored elsewhere can be passed to `/ledger/verify` to expose both. Nothing stores receipts automatically.

**Older ledgers.** Records from before the event log keep their original hashes and are never rewritten or backfilled, so they have no stored provenance. The first append anchors them with one digest over all their columns. It fixes their state from then on and says nothing about earlier changes. If the old chain was already broken, verification keeps reporting it.

## Design trade-offs

| Decision | Operational consequence | When to revisit |
| --- | --- | --- |
| Keep policy thresholds and release rules separate from the evaluator | The same scores and risk level produce a repeatable gate outcome. Threshold changes can shift the volume of human reviews. | Calibrate against labeled cases when adding a domain or changing the judge. |
| Commit the ledger row before returning a response, including on cache hits | Every successful completion ID can be looked up. A database write failure also prevents an otherwise usable answer from being served. | If the API needs an availability target that allows deferred auditing, define the delivery and recovery guarantees first. |
| Allow one review per decision | Conflicting outcomes cannot both be recorded. A mistaken review cannot be corrected through the API. | Add appeal and multi-reviewer events if the workflow needs them. The event log can hold them. |
| Serialize ledger appends | The chain cannot fork, at the cost of one append at a time across all replicas. | Partition into one chain per tenant if append throughput becomes the limit. |
| Match cached requests exactly | Fewer hits, and no answer to a different question. | Enable `semantic_cache` for a low-risk domain only after testing a real embedding model on its prompts. |

## Implementation map

| Concern | Source |
| --- | --- |
| Request orchestration and cache path | [Gateway service](../backend/app/service.py) |
| Schemas and response fields | [Pydantic models](../backend/app/schemas) |
| Model selection, adapters, retries and failover | [Providers](../backend/app/providers) |
| Evidence store and ranking | [Retrieval](../backend/app/rag) |
| Recording and verifying decisions | [Ledger](../backend/app/governance/ledger.py) |
| Writer lock and tables | [Database](../backend/app/db.py) |
| Review API | [Review](../backend/app/api/review.py) |
| Browser workflow | [Dashboard](../frontend/app/page.tsx) |
| Local stack and cloud templates | [Deployment guide](DEPLOYMENT.md) |
