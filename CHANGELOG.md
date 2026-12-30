# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
