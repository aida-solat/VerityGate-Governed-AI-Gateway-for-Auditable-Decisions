# Contributing to VerityGate

Thanks for your interest in VerityGate. This project values correctness and
auditability over feature count, so contributions are reviewed with the same
governance mindset the product itself embodies.

## Ground rules

- Be respectful. This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
- Keep changes focused. One logical change per pull request.
- Governance is deterministic by design. The LLM never decides gate outcomes —
  do not introduce changes that let a model approve or reject its own output.
- Every behavioral change should come with a test.

## Project layout

```
backend/       FastAPI service
frontend/      Next.js dashboard (Radix UI + Tailwind)
checkpointer/  External ledger signer. Shares no code with the backend.
e2e/           Browser tests of a running stack
evaluation/    Frozen retrieval dataset and measured reports
scripts/       Demo, smoke test, load test, failure drill, evaluation
```

## Local setup

Use Python 3.11 with `backend/requirements.txt`, and Node.js 20 with pnpm for the dashboard. `scripts/fetch_models.py` downloads the retrieval models. Use the [demo walkthrough](docs/DEMO.md) to check a change that affects decisions or human review.

## Before you open a pull request

Run the full check suite locally — CI runs the same steps.

Backend:

```bash
cd backend
pytest -q -rs
python ../scripts/demo.py
```

Without `TEST_POSTGRES_URL` and `TEST_REDIS_URL` the PostgreSQL and Redis tests
are skipped, which includes everything about row-level security and persistent
retrieval. CI sets both. Locally, use a superuser URL of an empty, disposable
database with pgvector: its `public` schema is dropped, and a role
`vg_test_app` is created.

Frontend:

```bash
cd frontend
pnpm lint && pnpm exec tsc --noEmit
pnpm build
```

Browser, against a disposable Compose stack:

```bash
cd e2e
pnpm install && pnpm exec playwright install chromium
E2E_URL=http://127.0.0.1:3010 pnpm test
```

## Pull request checklist

- [ ] Tests added or updated, and the suite passes.
- [ ] No new lint or type errors.
- [ ] Public behavior changes are reflected in the `README.md`.
- [ ] Deterministic governance guarantees are preserved.
- [ ] A new route declares its permission, and a new tenant table has row-level security.
- [ ] Commit messages are clear and scoped.

## Commit style

Short, imperative subject lines (e.g. `add per-domain policy override`,
`fix cache scope leak`). Group unrelated changes into separate commits.

## Reporting bugs and requesting features

Use the GitHub issue templates. For security issues, **do not** open a public
issue — see [SECURITY.md](SECURITY.md).

---

VerityGate is built & designed by **Deciwa**.
