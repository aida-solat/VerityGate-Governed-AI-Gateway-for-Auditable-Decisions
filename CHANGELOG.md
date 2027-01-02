# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Work toward 1.3. Both components report `1.3.0-dev`. **The API changes incompatibly.**

### Breaking

- Every route needs a token, a membership and a permission. There is no anonymous access.
  See [the changes from v1.2.1](docs/API.md#changes-from-v121).
- Ledgers belong to tenants. Older ledgers are kept unchanged as a read-only archive, checked with
  `python -m app.admin verify-legacy`. They are not assigned to a tenant.
- Outside the demo profile, run `python -m app.migrate` as the schema owner before starting the API.
- Unsafe or ambiguous settings stop startup, for example a provider key without `PROVIDER_MODE`.
- Policy files with unknown keys, thresholds outside 0..1 or duplicate domains stop startup.
- An unknown domain is refused. It used to get the default policy.
- `default` is held to the rules of all the tenant's domains. It used to be the weakest policy.
- A new document must state its domain and classification.
- A missing required citation sends an answer to review at every risk level. At low risk it used to
  be released with a warning.
- The bundled underwriting, healthcare and anti-money-laundering policies require a person at high risk.
- Compose uses other ports, because the old ones often collided.

### Added

- Identity from signed tokens, roles, and tenants isolated in code and by PostgreSQL row-level security.
- Persistent hybrid retrieval with pgvector, local embedding and reranking models, document
  revisions, and clearance and group access. Measured on a frozen dataset.
- Reviewers see the withheld answer and can correct it. Opening it is recorded.
- Requesters can fetch the outcome of their own decisions after a review.
- Externally signed ledger checkpoints, with a separate verifier.
- Circuit breaker, tenant rates and quotas, bounded concurrency, body limits.
- Idempotency keys. Each claim has an owner, so a worker that outlives its claim can neither release
  its answer nor disturb the worker that replaced it.
- The rules of every domain that a question concerns are combined. The ledger records which, and why.
  Domains can be reserved for groups, and wording that asks for a decision raises the risk.
- Reviewers and auditors can read the note of a review, if cleared for its evidence. It is recorded.
- Browser tests.
- Costs of judge calls, a count of calls with unknown cost, and time per stage.
- Erasing the raw text of a decision without breaking the ledger.
- Self-checking demo, smoke test, load test, failure drill and retrieval evaluation.
- A dashboard per role, which keeps tokens on its server side.

### Changed

- Cache matching is exact, per tenant and per access rights. Each hit is compared with its source
  and its question, which costs about a sixth of the throughput of cached answers.
- Retries, timeouts and failover share one request deadline.
- Next.js 15.5, React 19, FastAPI 0.170 and OpenTelemetry 1.46, because the previous versions had
  known vulnerabilities.

### Fixed

- ONNX Runtime sent usage telemetry to Microsoft by default. It is now switched off before the
  library loads. This does not restrict the network: see the
  [threat model](docs/THREAT_MODEL.md#outbound-connections).

Defects of earlier 1.3 builds, which were never released:

- The caller's choice of domain could avoid the mandatory rules of another domain.
- Publishing a revision without access rules reset them to internal. Revisions now keep them and
  cannot widen access, and the dashboard shows them.
- A retry after the decision's text was erased ended in a bare 500. It is now 410, and the cache no
  longer serves erased text.
- A retry returned an answer that a reviewer had rejected after its release.
- A review written after an erasure was reported as tampering, and a correction could be released
  without checking the erased citations.
- The explanation of an LLM judge was kept in the response and the ledger, where it could repeat
  withheld text and could not be erased.
- In the offline demo, a change to evidence stayed in effect although its ledger event had failed.
- Publishing, withdrawing and member changes did not check again whether the administrator still had
  the right when they took effect.
- Withdrawing evidence in the dashboard had no confirmation.
- Opening, deciding and reading a note did not check again whether the reviewer still had access
  after waiting for the ledger.
- A cached answer was compared with its source decision, but not with the question. Someone who can
  write to the cache could have moved one answer to another question.
- The review queue left out the longest waiting cases beyond 100. It now starts with them.
- Some malformed input ended in a bare 500, and the dashboard's proxy followed `..` in paths.
- The documentation miscounted the retrieval questions: 18 dev and 42 test, not 17 and 43. No score changed.

Defects of v1.2.1:

- Low-risk, `cost` and `latency` routing sent live traffic to the mock provider even when a real
  provider was configured. An unknown forced provider or strategy was silently replaced.
- Prompts with different meanings shared cached answers: "approve Alice, reject Bob" matched
  "approve Bob, reject Alice". Cached answers also survived changes to the evidence.
- A judge verdict of `NaN`, `Infinity` or anything above 1 became a perfect score. A `NaN` policy
  threshold disabled its check, and a misspelled policy key was ignored.
- Banned phrases were missed when split by a line break or a double space.
- Concurrent appends forked the ledger chain, and a clock stepping back made a valid chain fail.
- Two simultaneous reviews both succeeded, and the first outcome was lost.
- Ledger verification did not notice edits to scores, evidence, provider, timestamps or reviews.
- Provider calls could wait 10 minutes per attempt, with hidden SDK retries. A failure returned a
  bare 500 and left no audit record.
- The default Anthropic model had been retired. Cost estimates were about 1000 times too high.
- Cloud templates ran the mock provider in production without saying so.

## [1.2.1] - 2026-12-30

### Added

- Three-minute demo walkthrough and dashboard screenshot.
- CI checks for component versions, release tag names and matching release notes.

### Fixed

- Record cached completions with their own ledger IDs and incremental cost.
- Select the Redis adapter when configured and preserve cached responses across JSON serialization.
- Check stored predecessor links during ledger verification.
- Capture the Compose API destination in the dashboard build and initialize tracing before serving requests.
- Attribute dashboard reviews to the supplied reviewer and retain the original gate result on screen.
- Report the release version consistently in the API and dashboard package.
- Normalize GHCR image names to lowercase in the main workflow.

## [1.2.0] - 2026-06-17

### Added

- AWS and Azure backend infrastructure templates and dependency locks.
- PostgreSQL, Redis, collector, Prometheus and Grafana services in Compose.
- Redis cache adapter, OpenTelemetry instrumentation and a provisioned Grafana dashboard.
- Healthcare and anti-money-laundering example policies, a threat model and a deployment guide.
- Main-branch container image publication workflow. See the [release notes](docs/RELEASE_NOTES_v1.2.0.md) for the tagged build outcome.

## [0.1.0] - 2026-06-04

Initial source baseline, recorded at commit `1c4550f`.

### Added

- Apache 2.0 license, contribution and security policies, and GitHub contribution templates.
- Risk-aware provider router with mock, OpenAI, and Anthropic providers, including an
  offline path without API keys.
- Hybrid dense + sparse RAG retrieval with citations and per-domain filtering.
- Evaluation pipeline scoring faithfulness, citation coverage, and policy
  compliance, with an optional LLM-as-judge and automatic heuristic fallback.
- Policy-as-code: per-domain governance thresholds and banned claims loaded
  from version-controlled YAML, exposed at `GET /policies`.
- Deterministic risk gates (`allowed` / `warned` / `needs_review` / `rejected`)
  decided by rules over scores and risk level — never by the LLM.
- Tamper-evident, hash-chained decision ledger with `GET /ledger/verify`.
- Human-in-the-loop review workflow (approve / override / reject).
- Semantic cache partitioned by governance scope to prevent cross-domain leaks.
- Prometheus metrics for cost, latency, gate outcomes, and evaluation failures.
- Next.js 14 dashboard (Radix UI + Tailwind) with playground, KPIs, review
  queue, ledger view, and chain-verification status.
- pytest suite and GitHub Actions CI (micromamba backend, pnpm frontend).

[Unreleased]: https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/compare/v1.2.1...HEAD
[1.2.1]: https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/releases/tag/v1.2.1
[1.2.0]: https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/releases/tag/v1.2.0
[0.1.0]: https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/commit/1c4550fe9cede9d11388dac469efc0f5b215f807
