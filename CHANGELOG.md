# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Correctness and audit hardening of v1.2.1. Both components report `1.3.0-dev`.

### Upgrade notes

- **Provider mode is explicit.** The API refuses to start if a provider key is set without
  `PROVIDER_MODE`, if `live` has no key, or if `ENVIRONMENT=production` runs in mock mode.
- **Existing ledgers open unchanged.** Startup adds one table, `ledger_events`. The first append
  writes an anchor event with a digest over the existing rows. No existing row is rewritten, except
  that reviewing a pending record updates its review columns, as before.
- Back up the database first, and stop every v1.2.1 process that uses it. A row written by an old
  process after the upgrade is reported as `decision has no ledger event`.
- Policy files with unknown keys, thresholds outside 0..1 or duplicate domains stop startup.
- An unknown forced provider returns 422. `override` requires `corrected_output`, and a blank
  reviewer is refused.
- Provider errors return structured 502, 503 or 504 responses instead of 500.

### Fixed

- Low-risk, `cost` and `latency` routing sent live traffic to the mock provider even when a real
  provider was configured. An unknown forced provider or strategy was silently replaced.
- Prompts with different meanings shared cached answers: "approve Alice, reject Bob" matched
  "approve Bob, reject Alice". Cached answers also survived changes to the evidence and ignored
  request metadata.
- A judge verdict of `NaN`, `Infinity` or anything above 1 became a perfect score. A `NaN` policy
  threshold disabled its check, and a misspelled policy key was ignored.
- Banned phrases were missed when split by a line break or a double space.
- Concurrent appends forked the ledger chain, and a clock stepping back made a valid chain fail.
- Two simultaneous reviews both succeeded, and the first outcome was lost.
- Ledger verification did not notice edits to scores, evidence, provider, timestamps or reviews.
- Provider calls could wait 10 minutes per attempt, with hidden SDK retries. A failure returned a
  bare 500 and left no audit record.
- The default Anthropic model had been retired. Cost estimates used per-million prices per thousand
  tokens, about 1000 times too high.
- Cloud templates ran the mock provider in production without saying so.

### Added

- Append-only ledger events with policy, evidence, evaluation, provider and cache provenance.
  Reviews and provider failures are their own events. New endpoints: `GET /ledger/events` and
  `GET /ledger/{decision_id}/events`.
- Ledger receipts on each completion, and `GET /ledger/verify?seq=&event_hash=` to check one.
- Cache expiry, a size limit, version-based invalidation and a check against the source decision.
- Bounded timeouts, retries and a deadline. Opt-in failover limited by `approved_providers`.
- `scripts/demo.py`, an offline demo that checks its own outcomes. CI runs it, and runs the ledger
  and cache tests on PostgreSQL and Redis.

### Changed

- Cache matching is exact. Semantic matching is a per-policy opt-in for low-risk requests.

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
