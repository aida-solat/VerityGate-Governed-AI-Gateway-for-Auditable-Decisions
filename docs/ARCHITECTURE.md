# VerityGate architecture

VerityGate makes a release decision after a provider returns an answer. The central interface is `POST /ai/complete`. Its response links the caller to a ledger record via `decision_id`. The dashboard uses the same HTTP interface as any other client.

```mermaid
flowchart LR
    UI[Dashboard or API client] --> R[Resolve provider and domain policy]
    R --> C{Allowed answer in scope?}
    C -->|Miss| E[Retrieve evidence]
    E --> M[Call provider]
    M --> S[Score the output]
    S --> G[Apply risk gate]
    G --> L[(Decision ledger)]
    C -->|Hit| L
    L --> D[Decision response]
    L -->|Needs review| Q[Review queue]
    Q --> H[Record human outcome]
    H --> L
```

## Routing and evidence

The router registers a mock provider and adds OpenAI or Anthropic when the corresponding API key is configured. The default `risk` strategy favors cost for low risk, a quality/cost calculation for medium risk and quality for high risk. The router uses static provider profiles. A completion error from the selected provider propagates to the caller. The optional judge has its own fallback behavior.

Retrieval filters the in-memory evidence store by domain, then ranks documents using 60% hashed-vector cosine similarity and 40% keyword overlap. Up to three positive-scoring matches become citations. The four bundled documents cover underwriting and cold-chain logistics. A domain can have a policy even when it has no seeded evidence. PostgreSQL stores the decision ledger in Compose. The demo evidence index stays in application memory.

## Evaluation and release

At startup the API loads domain policies from YAML. Unknown or absent domains resolve to the default policy for evaluation. Each policy provides thresholds for faithfulness, citation coverage and policy compliance, plus citation requirements and banned phrases. The response exposes the policy name, judge and failed checks. See the [policy files](../backend/app/governance/policies) and [evaluator](../backend/app/evaluation/pipeline.py).

The offline evaluator measures output/evidence similarity, the fraction of sentences similar to a citation and banned-phrase matches. With `USE_LLM_JUDGE=true`, the selected provider can supply faithfulness and compliance scores. If its verdict cannot be used, the gateway runs the heuristic evaluator. Citation coverage and banned-phrase checks run in either mode.

| Risk | All checks pass | One ordinary failure | Multiple ordinary failures | Any banned phrase |
| --- | --- | --- | --- | --- |
| Low | allowed | warned | warned | rejected |
| Medium | allowed | warned | needs_review | rejected |
| High | allowed | needs_review | needs_review | rejected |

`allowed` and `warned` return the generated text. `needs_review` and `rejected` return a withholding message. The raw output is retained in the database. The rule matrix lives in the [risk gate](../backend/app/governance/risk.py).

## Cache and accounting

Only allowed answers enter the semantic cache. The scope includes domain, effective policy, risk, retrieval setting, requested and selected provider, selected model when available, judge setting and application version. Within a scope, matching uses cosine similarity with a configurable threshold (default 0.92). On a hit, the gateway reuses the answer, citations and scores, records the incoming prompt under a new ID, marks the row cached and records zero incremental model cost.

Local development uses process memory. Setting `REDIS_URL` selects the shared Redis adapter. A Redis read error behaves as a miss, and a failed cache write leaves the committed decision intact. The implementation scans entries within a scope. Cache lifetime and invalidation on source-document changes need an explicit policy before using a changing corpus. Provider cost values are estimates for the completion call. They exclude separate judge calls.

## Ledger and human review

Each entry stores the prompt, output, evidence text, provider, scores, timestamps and original gate. Its digest links the preceding decision digest, an input digest (prompt, risk and domain), the digest of the original citation list, the output digest and the original gate.

`GET /ledger/verify` recalculates the input and output digests and checks the predecessor links and decision digests in creation order. It uses the stored citation digest. Review metadata, evaluation scores and raw evidence text are outside the recomputation. Verification describes the current database snapshot. The reference deployment has no external audit checkpoint and assumes one ledger writer. Multi-worker deployments need serialized appends before relying on chain order.

The dashboard lists `needs_review` records and supports approve or reject. The API also accepts eligible `warned` records and supports `override` with a correction annotation. A review changes the effective `status` and records the supplied reviewer, action, note and time. The original `gate_status` stays in the chain. Reviewer identity is caller-supplied.

## Design trade-offs

| Decision | Operational consequence | When to revisit |
| --- | --- | --- |
| Keep policy thresholds and release rules separate from the evaluator | The same scores and risk level produce a repeatable gate outcome. Threshold changes can shift the volume of human reviews. | Calibrate against labeled cases when adding a domain or changing the judge. |
| Commit the ledger row before returning a response, including on cache hits | Every successful completion ID can be looked up. A database write failure also prevents an otherwise usable answer from being served. | If the API needs an availability target that allows deferred auditing, define the delivery and recovery guarantees first. |
| Keep the original gate and the effective review status in one decision record | A reviewer can resolve a case while the original gate remains visible. The current schema records one resolution. | Add a separate review-event history if the workflow needs appeals, multiple reviewers or authenticated sign-off. |

## Implementation map

| Concern | Source |
| --- | --- |
| Request orchestration and cache path | [Gateway service](../backend/app/service.py) |
| Schemas and response fields | [Pydantic models](../backend/app/schemas) |
| Model selection and adapters | [Providers](../backend/app/providers) |
| Evidence store and ranking | [Retrieval](../backend/app/rag) |
| Recording and verifying decisions | [Ledger](../backend/app/governance/ledger.py) |
| Review eligibility and updates | [Review API](../backend/app/api/review.py) |
| Browser workflow | [Dashboard](../frontend/app/page.tsx) |
| Local stack and cloud templates | [Deployment guide](DEPLOYMENT.md) |
