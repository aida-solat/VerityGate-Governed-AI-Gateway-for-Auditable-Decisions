# Running and deploying VerityGate

## Offline demo

`python scripts/demo.py` needs only the Python packages. `python scripts/demo.py serve` starts the API for the dashboard on port 8019. See the [demo guide](DEMO.md).

## Full stack with Compose

```bash
python3 scripts/fetch_models.py
docker compose up -d --build --wait
python3 scripts/smoke.py http://127.0.0.1:3010
```

| Service | Address | Variable |
| --- | --- | --- |
| Dashboard | http://127.0.0.1:3010 | `VG_DASHBOARD_PORT` |
| API and its documentation | http://127.0.0.1:8010/docs | `VG_API_PORT` |
| PostgreSQL, Redis | 5442, 6389 | `VG_POSTGRES_PORT`, `VG_REDIS_PORT` |
| Prometheus, Grafana | 9091, 3011, with `--profile observability` | `VG_PROMETHEUS_PORT`, `VG_GRAFANA_PORT` |

Everything binds to loopback. A `migrate` container creates the schema as the owner and exits. The API connects with fewer rights. Set `OTEL_ENABLED=true` to send traces to the collector.

`docker compose down` keeps the data. Adding `-v` deletes the database: see [resetting the demo](DEMO.md#optional-reset-the-demo) first. Use `docker compose -p NAME` for a second, separate stack.

## Shared deployment

Set `DEPLOYMENT_PROFILE=shared`. The [runbook](RUNBOOK.md) has the steps. You need:

- PostgreSQL 16 or later with pgvector 0.8 or later, and separate owner and API roles
- Redis
- an OpenID Connect provider that signs access tokens with an asymmetric key, for the audience `AUTH_AUDIENCE`
- TLS in front of the API and the dashboard
- the model files, mounted read-only
- provider keys from a secret store
- a firewall or network policy that limits [outbound connections](THREAT_MODEL.md#outbound-connections)

The dashboard has no login of its own outside the demo. Put an identity-aware proxy in front of it that adds the `Authorization` header. This has not been tested with a real one.

## Settings

The [example file](../backend/.env.example) lists every common setting. The API reads the environment and `backend/.env`.

| Setting | Default | Notes |
| --- | --- | --- |
| `DEPLOYMENT_PROFILE` | `demo` | `demo`, `integration` or `shared` |
| `AUTH_ISSUER`, `AUTH_AUDIENCE`, `AUTH_JWKS_URL`, `AUTH_ALGORITHMS` | | Required without the demo issuer. `AUTH_JWKS_FILE` is an alternative to the URL. |
| `PROVIDER_MODE` | `mock` | `live` needs a provider key |
| `RETRIEVAL_BACKEND`, `MODELS_DIR`, `RERANKER_ENABLED` | `reference`, `../.models`, true | `postgres` outside the demo |
| `REDIS_URL`, `DEPLOYMENT_ID` | empty, `local` | The ID keeps deployments on one Redis apart |
| `REQUEST_DEADLINE_SECONDS` | 90 | The whole request |
| `PROVIDER_TIMEOUT_SECONDS`, `PROVIDER_MAX_RETRIES`, `PROVIDER_DEADLINE_SECONDS` | 30, 1, 60 | Per attempt, per provider, per stage |
| `PROVIDER_FAILOVER` | false | Limited to approved providers |
| `BREAKER_THRESHOLD`, `BREAKER_COOLDOWN_SECONDS` | 5, 30 | Per provider and model |
| `MAX_CONCURRENT_COMPLETIONS`, `MAX_QUEUED_COMPLETIONS` | 16, 32 | Per process. Tenant limits are in the tenant's configuration. |
| `USE_LLM_JUDGE`, `JUDGE_PROVIDER` | false | An empty judge provider means the generating provider judges itself |
| `CACHE_TTL_SECONDS` | 3600 | |
| `CHECKPOINT_DIR`, `CHECKPOINT_MAX_AGE_SECONDS` | empty, 0 | See the runbook |
| `METRICS_TOKEN` | empty | Bearer token for `/metrics`, which is absent without it |
| `CORS_ALLOW_ORIGINS` | empty | The dashboard does not need it |

The dashboard reads `BACKEND_URL` and `DEMO_LOGIN` when it starts.

## Upgrading an existing ledger

1. Stop every process that uses the database and back it up. For SQLite: `sqlite3 veritygate.db ".backup 'backup.db'"`.
2. Run `python -m app.migrate`. It adds tables and columns, and changes no existing record. In the demo profile the API does this itself when it starts.
3. Run `python -m app.admin verify-legacy` and keep the output, including the archive digest.

Old records stay a separate, read-only archive. They are not assigned to a tenant, because nothing in them says whose they are. There is no automatic downgrade, but v1.2.1 ignores the new tables. Records it writes after the upgrade are outside the new ledgers.

From an earlier 1.3 build there is nothing to convert. One thing to check: those builds could widen access to a document when it was revised. As the owner, run `python -m app.admin widened <tenant>`. It lists documents in use that an earlier revision protected better. If the classification fell or the groups are gone, publish the document again with the right ones. If the domain or the groups were replaced, withdraw it and publish it under a new ID. The command reports nothing and exits with 0 once all are repaired.

 Evidence, decisions, ledgers and checkpoints stay as they are. Policies have new versions, so cached answers end, and a retry of a request from before the upgrade gets 409 `idempotency_policy_changed`.

## Cloud templates

[AWS](../infra/aws) and [Azure](../infra/azure) describe the API with PostgreSQL, Redis and logs, for the `shared` profile. They pass `terraform validate`. They have not been applied, and they still need TLS, a secret store instead of plain environment values, the model files in the image, a migration step, provider keys and the signer.

## CI

[CI](../.github/workflows/ci.yml) runs the tests on PostgreSQL with pgvector and Redis with the real models, both demos, frontend checks and the Compose stack. Images are published only from `main`.
