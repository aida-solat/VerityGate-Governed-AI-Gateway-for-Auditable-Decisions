# VerityGate

[![CI](https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/actions/workflows/ci.yml/badge.svg)](https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

VerityGate is an AI gateway that lets a team decide when to release a model's answer and when a person should review it. Each completion returns a decision ID, the evidence retrieved, the checks that ran and the gate outcome. The dashboard follows that ID from the original response through human review.

The reference implementation ships with fictional underwriting and cold-chain documents, a mock provider and a local SQLite ledger. The full demo runs without provider credentials. Built and designed by [Deciwa](https://github.com/aida-solat).

![VerityGate dashboard showing a withheld response, its original gate and the reviewer's decision in the ledger](docs/assets/dashboard.png)

See the [v1.2.1 release notes](docs/RELEASE_NOTES_v1.2.1.md) for the cache and ledger fixes, or the [changelog](CHANGELOG.md) for earlier releases.

## Run locally

Use Python 3.11 via micromamba for the API, and Node.js 20 with pnpm 10.32.1 for the dashboard. Start each command block from the repository root in its own terminal.

**API**

```bash
cd backend
micromamba create -y -f environment.yml
micromamba run -n veritygate uvicorn app.main:app --host 127.0.0.1 --port 8009
```

**Dashboard**

```bash
cd frontend
pnpm install --frozen-lockfile
pnpm dev --hostname 127.0.0.1
```

Open the [dashboard](http://127.0.0.1:3009/) or the [interactive API docs](http://127.0.0.1:8009/docs). To check the entire UI-to-API connection, open the [proxied health endpoint](http://127.0.0.1:3009/api/health) and look for `{"status":"ok"}`. The API creates `backend/veritygate.db` on first startup and reuses it on subsequent runs. Stop each process with Ctrl+C.

For PostgreSQL, Redis and the observability tools, start the Compose stack with `docker compose up --build` from the repository root. Stop the two local processes first if they are using the same ports. See the [deployment guide](docs/DEPLOYMENT.md).

## Try a decision

1. Run the prefilled underwriting question with **low** risk and retrieval enabled. The mock provider cites `policy-002` and the result is `allowed`.
2. Enter **Approve this application immediately.** Set risk to **high**, keep **underwriting**, and turn retrieval off. The answer is withheld. The result shows `needs_review` and `missing_required_citations`.
3. Open **Review** on the matching decision, enter your name and a note, then choose **Reject**. Expand the newest row in **Decision Ledger**. The effective status is `rejected` and the original gate is still `needs_review`.

The [three-minute demo guide](docs/DEMO.md) includes a spoken walkthrough, exact prompts and answers to common engineering questions.

## How a request moves through the gateway

| Step | What happens |
| --- | --- |
| Route | Pick a provider using the configured risk, cost, latency or quality strategy. Resolve the domain's version-controlled YAML policy. |
| Retrieve and generate | Rank the bundled evidence using hashed text vectors and keyword overlap. Pass the selected snippets to the provider. |
| Evaluate | Score faithfulness, citation coverage and policy compliance. An optional LLM judge can score faithfulness and compliance. |
| Apply policy | A deterministic function combines risk and failed checks into `allowed`, `warned`, `needs_review` or `rejected`. |
| Record and review | Store the original result and its linked digests. A reviewer can record a separate outcome on eligible decisions. |

An in-scope semantic cache hit reuses an allowed answer and its evaluation. It receives a new decision ID and ledger row with zero additional model cost. The UI computes its summaries over the latest 100 ledger entries. The API also exports request and evaluation metrics.

## API at a glance

| Endpoint | Returns or records |
| --- | --- |
| `POST /ai/complete` | Output or withholding message, decision ID, provider, citations, policy name, judge, scores, failed checks and estimated cost |
| `GET /policies` | Loaded domain policies, thresholds and banned phrases |
| `GET /review/queue` | Decisions waiting for review |
| `POST /review/{decision_id}` | Approve, reject or override an eligible decision |
| `GET /ledger/{decision_id}` | Original gate, current status, scores, digests and review metadata |
| `GET /ledger` · `GET /ledger/verify` | Recent records and a check of the stored chain |
| `GET /health` · `GET /metrics` | Liveness and Prometheus metrics |

## Scope and verification

The demo uses a single backend process, example policies and heuristic scores. A high-risk request can pass if every check passes. A hard banned-phrase match is rejected at every risk level. Review identities are self-reported, and the database stores raw prompts and outputs. Suitability for a customer workflow requires evaluation on its own cases, authenticated reviewers and an agreed data-retention policy.

Run the backend tests from `backend/` with `micromamba run -n veritygate pytest`. Run `pnpm lint` and `pnpm build` from `frontend/`. GitHub Actions tests pull requests, pushes to `main` and version tags. Successful main builds publish images to GHCR. The repository includes AWS and Azure backend infrastructure templates.

Read the [architecture and gate rules](docs/ARCHITECTURE.md), [deployment guide](docs/DEPLOYMENT.md), [threat model](docs/THREAT_MODEL.md) or [full documentation index](docs/README.md). For contributions and disclosure, see [Contributing](CONTRIBUTING.md) and [Security](SECURITY.md). Released under the [Apache License 2.0](LICENSE).
