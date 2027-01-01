# Roadmap

Nothing on this page is implemented. The [threat model](THREAT_MODEL.md) explains why the first group blocks real use.

| Milestone | Why it is separate | Done when |
| --- | --- | --- |
| **Real identity provider** | Needs an account and a login flow for the dashboard | Sign-in, expiry, key rotation and sign-out are tested against one |
| **Independent signer** | Needs administration and storage that the API's operators do not control | Checkpoints are signed on a schedule by another party, and stored where they cannot be overwritten |
| **Data lifecycle** | Needs retention rules | Prompts, answers, old evidence revisions and backups expire on schedule, and the ledger still verifies |
| **Evaluation on real cases** | Needs domain data and experts | False releases and needless escalations are measured per domain, and thresholds follow from them |
| **Live providers** | Costs money and needs contracts | Both adapters are tested against real accounts, with data residency as part of provider approval |
| **Cloud deployment** | Needs an account | One template has been applied, load tested and restored from backup |
| **Retrieval as a service** | Changes the process layout | Retrieval scales apart from the API, and a busy tenant no longer slows others |
| **Lexical search at scale** | PostgreSQL full-text indexes do not work under row-level security | Keyword search stays fast with a million chunks in one tenant |
| **Recognizing missing evidence** | The current cutoff either misses paraphrases or lets weak matches through | Measured on a larger, independent set |
| **Appeals and multiple reviewers** | Changes the review model | A review can be corrected, with both events kept |
