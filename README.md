# VerityGate

[![CI](https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/actions/workflows/ci.yml/badge.svg)](https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

VerityGate is a gateway between applications and language models. It decides when a model's answer may be released and when a person has to look first, and it keeps a record that can be checked afterward.

Each company (tenant) has its own people, evidence, policies and ledger. An answer is checked against that company's evidence and policy, and nothing is returned before the decision is recorded.

![Dashboard of an auditor: chain status, decisions, and one expanded decision with its original gate result, reviewer, applied policies, evidence and the reviewer's note](docs/assets/dashboard.png)

Built and designed by [Deciwa](https://github.com/aida-solat). The latest release is [v1.2.1](docs/RELEASE_NOTES_v1.2.1.md). This tree is unreleased work toward 1.3, which changes the API. See the [changelog](CHANGELOG.md).

## Try it

**In a terminal, offline.** Python 3.11, no Docker, no API key. The demo checks its own outcomes and fails if one is wrong.

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt
.venv/bin/python scripts/demo.py
```

**The full stack.** PostgreSQL with pgvector, Redis, real local retrieval models and the dashboard. The model download is about 225 MB.

```bash
python3 scripts/fetch_models.py
docker compose up -d --build --wait
```

Open the [dashboard](http://127.0.0.1:3010/) and choose a person. The [demo guide](docs/DEMO.md) has a three-minute walkthrough.

The people, companies and evidence are invented. Answers come from a mock model that repeats the question and its evidence, so the demo shows the controls and not the quality of a model.

## What happens to a question

| Step | What happens |
| --- | --- |
| Authorize | Verify the token, find the caller's role in the tenant, and refuse domains the caller may not work in. |
| Retrieve | Search the tenant's evidence by keyword and by meaning, limited to what this person may see. |
| Apply rules | The caller's domain and risk level are claims. The server adds the rules of every other domain that the question concerns, and can only make both stricter. |
| Generate | Ask a provider that both the tenant and the policy approve, within a deadline, with bounded retries and a circuit breaker. |
| Evaluate | Score grounding, citation coverage and policy language. |
| Gate | A deterministic rule decides: `allowed`, `warned`, `needs_review` or `rejected`. |
| Record | Recheck access and evidence, write a hash-chained event, and only then answer. The caller gets a receipt. |
| Review | A reviewer opens the withheld answer, which is itself recorded, and approves, corrects or rejects it once. |

## What is real and what is not

| Level | Capabilities |
| --- | --- |
| **Implemented and tested locally** | Token verification, roles, tenant isolation with PostgreSQL row-level security, persistent hybrid retrieval with real local models, exact-match caching, per-tenant ledger, authenticated review, policies combined across domains, evidence revisions that cannot widen access, externally signed checkpoints, retries, failover, circuit breaker, rate and concurrency limits, idempotent requests. |
| **Reference implementation** | The mock model, heuristic scores, example policies, demo sign-in, dashboard, and a signer that runs on the same machine as everything else. |
| **Written but not validated** | OpenAI and Anthropic adapters (tested against simulated responses only), sign-in through a real identity provider, and the AWS and Azure templates (they pass `terraform validate` and were never applied). |
| **Not built** | See the [roadmap](docs/ROADMAP.md). |

Limits that matter most:

- A question worded for one domain and meant for another can still get the wrong rules. The server found the right ones in 85 of 87 such cases in a synthetic test. Binding members to their domains is the dependable control.
- Scores measure text similarity. They do not prove that an answer is true.
- Unless the policy requires a person, a high-risk answer that passes every check is released.
- The ledger shows edits. Only a signed checkpoint kept elsewhere shows that a database administrator rebuilt all of it, and only up to the newest checkpoint.
- Retrieval was measured on 60 synthetic questions. It still returned weak evidence for 3 of 8 questions it should have left unanswered.
- It has not run in production and has had no independent security review.

## Measured results

On an 8-core Apple M2, with synthetic data and the mock model. The [reports](evaluation/reports) contain the raw results, including every miss.

| Retrieval, 42 held-out questions | Recall@3 | MRR@3 |
| --- | --- | --- |
| Keywords only | 0.74 | 0.72 |
| Meaning only | 0.98 | 0.95 |
| Hybrid with reranking (used) | 1.00 | 0.94 |

| Load, 2 API workers | Answers per second | p95 |
| --- | --- | --- |
| New questions, 8 clients | 65 | 171 ms |
| Cached answers, 8 clients | 366 | 34 ms |

The load test ran three times, and the report has the middle run. New questions ranged from 65 to 67 per second and cached answers from 334 to 369. These show gateway overhead, not model latency or the capacity of a deployment. Read [how retrieval was measured](docs/RETRIEVAL.md).

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [API and permissions](docs/API.md) · [Deployment](docs/DEPLOYMENT.md) · [Runbook](docs/RUNBOOK.md) · [Threat model](docs/THREAT_MODEL.md) · [Retrieval](docs/RETRIEVAL.md) · [Demo](docs/DEMO.md) · [Roadmap](docs/ROADMAP.md)

For contributions and disclosure, see [Contributing](CONTRIBUTING.md) and [Security](SECURITY.md). Released under the [Apache License 2.0](LICENSE).
