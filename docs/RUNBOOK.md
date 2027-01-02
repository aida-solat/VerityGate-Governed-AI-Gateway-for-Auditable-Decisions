# Runbook

Commands run from `backend/` with the settings of the deployment. "As the owner" means with `DATABASE_URL` set to the schema owner, not the API's role.

## First deployment

1. Create the database, an owner role, and the API's role. [init-roles.sh](../infra/postgres/init-roles.sh) shows the rights. If the owner is not a superuser, a superuser must run `CREATE EXTENSION vector`.
2. As the owner, set `DB_RUNTIME_ROLE` if the API's role is not `veritygate_app`, and run `python -m app.migrate`.
3. Put the model files in `MODELS_DIR` with `scripts/fetch_models.py --dest`.
4. Create a tenant and its first admin:

   ```bash
   python -m app.admin tenant "Example" --id example --config tenant.json
   python -m app.admin member example <subject from the identity provider> --roles admin
   ```

   `tenant.json` needs `domains`, for example `{"domains": {"underwriting": {"min_risk": "medium"}}, "default_domain": "underwriting"}`. Limits and `approved_providers` are optional. Add `"groups": ["credit-risk"]` to a domain to reserve it for members of that group, and `"min_risk": "high"` if every request in it is a decision.
5. Start the API. It refuses to start if something is unsafe, and says what.
6. `GET /ready` must return 200.

## People

Admins manage members with `PUT /members/{subject}`. Set `"active": false` to remove someone. It applies to their next request, and to answers being prepared for them. Nobody can change their own membership, so keep two admins. To recover from having none, use `app.admin member` as the owner.

## Evidence

`PUT /evidence/{doc_id}` publishes a new revision at once, or not at all. `DELETE` withdraws it from search and from cached answers. The old text stays in the database so that earlier citations can be checked. There is no command yet that erases it.

A revision keeps the domain, classification and groups it does not mention, and cannot widen them. `python -m app.admin widened <tenant>` lists documents that were widened by earlier builds. If a document was classified too strictly, withdraw it and publish the text under a new ID.

## Policies and settings

Restart the API after changing them. Cached answers from before no longer match.

## Backup and restore

- Back up as a role that bypasses row-level security. `pg_dump` stops with an error otherwise, because row-level security is forced even for the owner.
- After a restore, as the owner, run `python -m app.admin verify <tenant>` for each tenant and compare the head with the newest checkpoint. Restoring an old backup looks like truncation to the checkpointer, and it should.
- Backups contain prompts and answers, including text erased later.

## Checkpoints

Run the checkpointer where the administrators of the API and its database have no access.

```bash
python vgcheckpoint.py keygen --dir /secure/signer            # once
export VERITYGATE_TOKEN=...                                   # of an auditor
python vgcheckpoint.py export --url https://api.example --tenant example --out events.jsonl
python vgcheckpoint.py sign --dir /secure/signer --tenant example --events events.jsonl
```

Publish the `.checkpoints.jsonl` files and `trust.json` to storage that others can read and not change, and give verifiers the trust file through another channel. Never publish `signing.pem`.

- **How often:** events are unprotected until the next checkpoint. Choose the interval accordingly. `CHECKPOINT_MAX_AGE_SECONDS` makes the API stop if it is missed.
- **Rotating the key:** run `keygen` again. Old checkpoints stay valid. Distribute the new trust file.
- **If the key leaks:** rotate, and compare all checkpoints with copies that verifiers kept. A thief can backdate signatures to before the rotation.

## When something is wrong

| Symptom | Meaning | Do |
| --- | --- | --- |
| `GET /ledger/verify` is not valid | Something was changed outside the API | Keep a copy of the database. Look at `issues`. Compare with a backup and the checkpoints. Do not repair the ledger. |
| The checkpointer refuses to sign | The ledger contradicts an earlier signature | Treat it as tampering or a restored backup until explained. |
| 503 `checkpoint_stale` | Checkpoints are late or do not match | Run the checkpointer. If it refuses, see above. |
| 503 `ledger_unavailable`, `database_unavailable` | The database does not answer, or a lock took over 15 seconds | Check PostgreSQL. Nothing was released. |
| 503 `circuit_open` | A provider failed repeatedly | It is probed every 30 seconds. Check `veritygate_provider_failures_total`. |
| 502 with `auth` or `misconfigured` | Key or model name is wrong | Fix the setting and restart. |
| 503 `retrieval_unavailable`, `embedding_model_mismatch` | Documents were embedded with another model | Publish them again. |
| 409 `idempotency_in_progress` after a crash | The key is held for up to 150 seconds | Retry later with the same key. |
| 409 `idempotency_claim_lost` | A request outlived its claim and was replaced. Its answer was discarded. | Retry with the same key. If it repeats, look for paused processes or long lock waits. |
| Redis is down | Answers continue without cache. Limits apply per process. | Restore Redis. |
| A token was stolen | It works until it expires | Deactivate the member. |

## Erasing a decision's text

As the owner: `python -m app.admin redact <tenant> <decision ID> --reason "..."`. The digests and the event stay. From then on, a retry gets 410 and the cache no longer serves the text. Two kinds of copies remain:

- An answer that was reused from the cache is a decision of its own. Find them in `GET /ledger` by `provenance.cache.source_decision_id`, and erase each.
- Redis keeps the entry for up to an hour, unused. Run `cache-clear` to remove it now. Backups keep it until they expire.

## Clearing the cache

`python -m app.admin cache-clear`. Normally not needed, because changes to access, evidence, policy and settings already end old entries.

## Practicing failures

`scripts/failure_drill.py` stops and kills parts of a disposable Compose stack and checks what must still hold. The [last report](../evaluation/reports/failure_drill.json) covers Redis and PostgreSQL outages, a killed API under load and during an import, a full restart, and backup and restore.
