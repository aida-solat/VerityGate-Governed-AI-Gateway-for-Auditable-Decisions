# VerityGate v1.2.1

> **Known issues, added after release.** A later audit found defects in this version, including cached answers shared between prompts with different meanings, live traffic routed to the mock provider, invalid judge scores read as perfect scores, and ledger forks under concurrent writes. They are listed under **Unreleased** in the [changelog](../CHANGELOG.md).

A repeated completion could return a decision ID that was missing from the ledger. Cache hits now get their own ledger entry with the incoming prompt, the reused evaluation and zero additional model cost.

- Setting `REDIS_URL` now selects the Redis cache. The default local setup still uses memory.
- Ledger verification checks each stored predecessor link. The review screen records the reviewer's name and shows the original gate alongside the final outcome.
- The Compose dashboard reaches the API through its internal hostname, and the backend sets up tracing before serving requests.
- The API and dashboard package now report the same release version. CI checks version tags against both components and the release notes.

The [demo walkthrough](https://github.com/aida-solat/VerityGate-Governed-AI-Gateway-for-Auditable-Decisions/blob/v1.2.1/docs/DEMO.md) follows one grounded answer and one withheld answer through human review. Existing SQLite and PostgreSQL ledgers use the same schema.
