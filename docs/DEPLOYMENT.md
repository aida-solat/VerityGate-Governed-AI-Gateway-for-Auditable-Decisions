# Running and deploying VerityGate

For a screen-share demo, use the [two-process quickstart](../README.md#run-locally). It runs with SQLite and an in-memory cache. Compose adds PostgreSQL, Redis and observability. The Terraform directories describe optional backend infrastructure for AWS and Azure.

## Local Compose stack

From the repository root, with Docker running:

```bash
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:3009/api/health
curl -fsS http://127.0.0.1:8009/ledger/verify
```

| Service | Local address | What to check |
| --- | --- | --- |
| Dashboard | [Port 3009](http://127.0.0.1:3009/) | The header shows the ledger verification result. |
| API | [Port 8009](http://127.0.0.1:8009/docs) | Interactive endpoint schemas and requests. |
| PostgreSQL / Redis | `127.0.0.1:5432` / `127.0.0.1:6379` | Compose waits for both health checks before starting the API. |
| Prometheus | [Targets](http://127.0.0.1:9090/targets) | The backend exposes application metrics at `/metrics`. |
| Grafana | [Governance Overview](http://127.0.0.1:3000/d/veritygate-overview/) | Provisioned dashboard. Run several completions to populate the charts. |
| OpenTelemetry Collector | `4317` gRPC, `4318` HTTP, `8888` metrics | Backend spans are exported to the collector log. |

The Compose port mappings bind to loopback. Grafana allows anonymous viewing and has local admin credentials `admin/admin`. Local PostgreSQL data persists in the `pg_data` named volume. Stop the stack with `docker compose down` to preserve the ledger. The two-process SQLite ledger and the Compose PostgreSQL ledger are independent.

If a port is already in use, stop the conflicting demo process or change the **host** port in Compose. Keep the service ports and internal hostnames intact. If the page loads but the API panel fails, check `/api/health` through the dashboard, then inspect `docker compose logs backend frontend`.

## Runtime configuration

For a native run, start in `backend/` so the app can read `backend/.env`. Copy the [example environment](../backend/.env.example) if overrides are needed. For Compose, set overrides on the backend service.

| Setting | Default and behavior |
| --- | --- |
| `DATABASE_URL` | Local SQLite file. Compose uses a `postgresql+psycopg` connection. |
| `PROVIDER_MODE` | `mock`. `live` requires a provider key. Setting a key without choosing a mode, or `ENVIRONMENT=production` with `mock`, stops startup. |
| `REDIS_URL` | Empty selects in-memory caching. Compose uses `redis://redis:6379/0`. |
| `ROUTING_STRATEGY` | `risk`. Other options are `cost`, `latency` and `quality`. |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` | Empty by default. Used in live mode. Set the model with `OPENAI_MODEL` or `ANTHROPIC_MODEL`, verify account access to it, and update the matching `*_USD_PER_MTOK` prices. |
| `PROVIDER_TIMEOUT_SECONDS`, `PROVIDER_MAX_RETRIES`, `PROVIDER_DEADLINE_SECONDS` | 30 seconds per attempt, 1 retry per provider, 60 seconds in total. The judge has a separate budget with the same limits. |
| `PROVIDER_FAILOVER` | False. When true, tries the next provider that the policy approves. |
| `USE_LLM_JUDGE`, `JUDGE_PROVIDER` | False and empty. When enabled, the judge scores the output. An empty judge provider means the generating provider. |
| `CACHE_ENABLED`, `CACHE_TTL_SECONDS`, `CACHE_MAX_ENTRIES` | True, 3600 and 1000. The entry limit applies to the in-memory cache. |
| `CACHE_SIMILARITY_THRESHOLD` | 0.92. Used only by policies that set `semantic_cache: true`. |
| `LEDGER_LOCK_TIMEOUT_SECONDS` | 15. How long an append waits before the API returns 503. |
| `OTEL_ENABLED`, `OTEL_EXPORTER_ENDPOINT` | Tracing is off in native development. Compose uses the collector on port 4317. |
| `BACKEND_URL` | Frontend proxy target. Local development defaults to `http://127.0.0.1:8009`. Production builds capture the rewrite destination at build time. Compose passes `http://backend:8009` as a build argument. Rebuild the frontend image when changing it. |

Thresholds and banned phrases for bundled domains live in [policy YAML](../backend/app/governance/policies). Restart the backend after editing these files. The `MIN_*` environment settings supply a baseline only if the default YAML policy is absent.

## Upgrading an existing ledger

1. Stop every process that uses the database and back it up. For SQLite, `sqlite3 veritygate.db ".backup 'veritygate-backup.db'"`.
2. Check the old ledger with `GET /ledger/verify` before upgrading. A chain that is already broken stays reported as broken.
3. Start the new version. It adds the `ledger_events` table and changes no existing row. The first new decision or review also writes an anchor event covering the old records.

Rolling back is possible: v1.2.1 ignores the new table, and its verifier accepts the new records. Records it writes after that have no events, and a later upgrade reports them.

## Cloud templates

| Target | Included | Operator-supplied prerequisites |
| --- | --- | --- |
| [AWS](../infra/aws) | ECS/Fargate backend, HTTP ALB, VPC, RDS PostgreSQL, ElastiCache and CloudWatch | Existing S3 state bucket and backend image in ECR, `ecr_repo_url`, `db_password`, ingress TLS, access controls and a reachable telemetry endpoint |
| [Azure](../infra/azure) | Backend Container App, PostgreSQL Flexible Server, Redis and Log Analytics | Existing Azure state storage and backend image in ACR, subscription selection, `acr_login_server`, `db_password`, registry pull identity, database connectivity and a reachable telemetry endpoint |

Both templates set `ENVIRONMENT=production` and `PROVIDER_MODE=live`, so the API does not start until you also supply a provider key as a secret. They provision the API. Host the dashboard separately and build it with the API's reachable address. Update sample resource names, and set up private secrets and state access. Several API replicas can share one PostgreSQL ledger. Appends run one at a time. The Azure `backend_url` output already includes `https://`. The AWS `alb_dns` output is a hostname.

To check the templates locally without opening remote state or creating resources, run these commands from either Terraform directory:

```bash
terraform init -backend=false -lockfile=readonly
terraform validate
```

For an actual environment, configure its state backend and variables, run a separate initialization and review the plan with the deployment owner. The [threat model](THREAT_MODEL.md) lists controls still required for shared or regulated data.

## CI and observability

The [GitHub Actions workflow](../.github/workflows/ci.yml) runs backend tests and frontend lint/build. Successful pushes to `main` publish backend and frontend images to GHCR with the commit SHA and `latest` tags. Cloud deployment is a separate operator action.

Prometheus scrapes request counts, gate outcomes, failed checks, provider failures and failovers, judge fallbacks, cache hits, estimated completion cost and a latency histogram. Review actions have separate outcome labels. Grafana reads Prometheus. The local collector logs traces, and a production trace store requires a configured exporter.
