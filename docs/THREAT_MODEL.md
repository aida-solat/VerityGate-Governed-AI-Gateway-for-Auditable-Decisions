# VerityGate threat model

This reference application is designed for local evaluation with synthetic data. The dashboard calls the API, which reads its evidence in memory and writes decision records to SQLite or PostgreSQL. Redis can store allowed responses. Enabling external providers sends the prompt and any retrieved context to the selected provider.

## Controls and remaining work

| Concern | Implemented behavior | Boundary or deployment requirement |
| --- | --- | --- |
| Unsupported answers | Domain policies define score thresholds, required citations and banned phrases. The gate can warn, withhold or reject. | Heuristic similarity is a proxy for support. Measure false releases and unnecessary escalations on representative labeled cases. |
| Model-based scoring | The optional judge supplies two scores. Citation checks and the gate run in application code. A malformed verdict triggers heuristic fallback. | Judge scores can affect release. Monitor the judge label and evaluate errors against reviewed examples. |
| Reviewer identity | The application records a supplied name, action, time and note alongside the original gate. | The API has no authentication or role checks. Shared use needs authenticated identities and authorization on read and review operations. |
| Audit integrity | The verifier recalculates input/output digests and checks the original gate chain and predecessor links. | Review fields, scores and raw evidence are outside verification. Independent checkpoints, serialized writes and protected retention are deployment work. |
| Cached decisions | Only allowed results are cached, partitioned by policy and request settings. Each hit has its own ledger ID. | Define expiry, corpus invalidation, tenant isolation and access controls before using a shared changing knowledge base. |
| Sensitive data | The mock demo runs locally with synthetic evidence. Environment files and local databases are ignored by Git. Container builds exclude local env files. | Raw prompts, evidence, outputs and reviewer notes persist in the database. Define redaction, retention, access, encryption and deletion policies for customer data. |
| Cost and availability | Metrics expose request volume, completion cost estimates and latency. The default mock has zero provider cost. | Add budgets, rate and size limits, provider timeouts/retries appropriate to the workload, alerts and load testing. |
| Network and supply chain | Compose publishes to loopback. Python dependencies are pinned and pnpm installs from a lockfile. CI runs tests and builds images. | Manage secrets, IAM, TLS, image scanning, patching and backup recovery for each deployed environment. |

Revisit these assumptions when introducing another tenant, a live provider, an authenticated reviewer population or multiple API replicas. See the [architecture](ARCHITECTURE.md) for what each ledger entry covers and the [security policy](../SECURITY.md) for private disclosure.
