# Three-minute VerityGate demo

## Set up once

```bash
python3 scripts/fetch_models.py
docker compose up -d --build --wait
.venv/bin/python scripts/publish_checkpoint.py --api http://127.0.0.1:8010
```

## Before each demo

These commands keep all data. The smoke test asks a few questions, which adds decisions to the demo ledger.

```bash
docker compose ps
python3 scripts/smoke.py http://127.0.0.1:3010
```

If a service is not running, start it and run the smoke test again:

```bash
docker compose up -d --wait
```

If Docker does not work, use the offline demo. It needs no services and no network:

```bash
.venv/bin/python scripts/demo.py --quick
```

Run `publish_checkpoint.py` again if you want the newest events covered by a signature. It only adds a checkpoint.

Open http://127.0.0.1:3010. The header should say **integration profile**, **mock provider** and **hybrid retrieval** once you sign in.

## Walkthrough

**0:00 · The problem.**

> An underwriter asks an AI assistant about an applicant. Someone has to answer three questions afterward: what was it based on, who let it through, and has the record been changed? VerityGate is built around those questions. The data and the model are mocked. The retrieval, access control and ledger are real.

**0:20 · A supported answer.** Sign in as **olivia**. Run the prefilled question at **low** risk.

Point to **allowed**, `policy-002` with its revision, how it was found, and the receipt.

> She sees the passage behind the answer, and whether keywords or meaning found it. The receipt identifies the ledger entry.

**0:50 · High risk goes to a person.** Set risk to **high** and run it again.

> Every check passed. It is withheld anyway, because this company's policy requires a person here.

**1:10 · The review.** **Switch person**, **ravi**, **Open**. Show the answer and evidence, then **Approve**.

> Opening it is recorded before he sees it. He cannot approve without opening, approve his own request, or release a banned phrase.

**1:40 · Another company.** **Switch person**, **omar**, run the prefilled question.

> Same question, and a document with the same ID. Borealis has its own rule: 580 instead of 620. PostgreSQL itself refuses to hand over the other company's rows.

**2:05 · The record.** **Switch person**, **ana**. Expand the newest high-risk decision.

> The original result is still "needs review", next to ravi's approval. She sees who and why, and not the text. She can read ravi's note, and that is recorded too.

**2:30 · The limit.** Point to **Signed checkpoint**.

> A hash chain shows edits. Someone with full database access could rebuild all of it. So a separate program signs checkpoints with a key this system does not have. Anything after the last checkpoint is not covered yet, and the tile says how much that is.

## In a terminal

These need no running services. Both create a new database and check every outcome.

```bash
.venv/bin/python scripts/demo.py --quick     # offline, about a minute to talk through
.venv/bin/python scripts/demo.py             # offline, all scenarios
.venv/bin/python scripts/demo.py --postgres postgresql+psycopg://veritygate_owner:local-owner-only@127.0.0.1:5442/postgres
```

The last one uses the PostgreSQL of the Compose stack, in a database of its own. It adds retrieval by meaning. All of them also show what the dashboard cannot: a provider outage, failover, and a ledger that was rebuilt so well that only the checkpoint notices.

## The dashboard without Docker

```bash
.venv/bin/python scripts/demo.py serve
```

```bash
cd frontend && pnpm install && DEMO_LOGIN=true BACKEND_URL=http://127.0.0.1:8019 pnpm dev --hostname 127.0.0.1 -p 3019
```

Open http://127.0.0.1:3019. This uses the in-memory keyword store, so changes to evidence are lost when the API stops. Stop any other dashboard started from the same directory first, because they share `.next`.

## Questions

| Question | Answer |
| --- | --- |
| Does every high-risk answer need a person? | If the policy says so. The bundled underwriting, healthcare and anti-money-laundering policies do. Others release it when every check passes. |
| Can someone pick the `default` domain to avoid the rules? | No. It is held to the rules of all the company's domains together. If another domain's evidence fits the question, that domain's rules apply too. |
| Does a high score mean it is true? | No. Scores compare texts. Truth needs labeled cases from the domain. |
| Is the log immutable? | No. The API cannot change it, edits are detected, and a rebuild is detected up to the last signed checkpoint. |
| What if the model provider fails? | Bounded retries, then an approved second provider if enabled, otherwise an error. Nothing is released, and the attempts are recorded. |
| What if the database fails? | No answers. Recording comes first. |
| Was a real model used? | Not for answers. The embedding and reranking models are real and run locally. |

## Optional: reset the demo

> **Warning: this permanently deletes the demo database**, with every decision, review and ledger event in it. It is not part of preparing a demo, and a failed smoke test is not a reason for it. Try `docker compose up -d --wait` and `docker compose logs backend` first.

Only if you want empty ledgers:

1. Keep a copy of the database:

   ```bash
   docker compose exec -T postgres pg_dump -U veritygate_owner -Fc veritygate > "veritygate-demo-$(date +%Y%m%d-%H%M%S).dump"
   ```

2. Move the checkpoints and the signing key away. Do not delete them: without them, the old ledger can no longer be checked. The signer refuses to sign a new ledger that contradicts an old one.

   ```bash
   mv .checkpoints ".checkpoints-$(date +%Y%m%d-%H%M%S)"
   ```

3. Delete the database and start again:

   ```bash
   docker compose down --volumes
   ```

   Then follow [Set up once](#set-up-once).
