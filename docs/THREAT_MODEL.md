# VerityGate threat model

What the code defends against, how that was checked, and what remains. "Tested" means an automated test in this repository. No independent party has reviewed or attacked the system.

## Trust

- **Trusted:** the operator, the identity provider, the migration role, the signer and the policy files.
- **Not trusted:** request contents, token headers, evidence text, model answers, cache contents and other tenants.
- **Partly trusted:** the API's database role. It can add to a ledger but not change it.

## Threats

| Threat | Defense | Remaining risk |
| --- | --- | --- |
| Forged, expired or misdirected token | Asymmetric signatures, one issuer, strict audience, required times, configured keys. 21 kinds of bad token are tested. | Not tested with a real identity provider. A stolen token works until it expires: there is no revocation list, but deactivating the membership takes effect at once. |
| Access to another tenant | Filters in code plus forced row-level security, tested by sending raw SQL as the API's role. Foreign IDs look like missing ones. | Someone who fully controls the API process can bind any tenant. The defense is against mistakes and injected SQL, not a compromised server. |
| Claiming a role, tenant or lower risk | None of them is read from the request or the token. | |
| Reviewer approves blindly, twice, or their own request | Opening is required and recorded. One review per decision. Own requests are refused. | Opening does not prove reading. Two colluding people can defeat this. |
| Approval of something the policy forbids | Banned phrases, lost domains and withdrawn evidence are checked again at approval, also for corrections. | Phrase matching misses paraphrase and ignores negation. |
| Unsupported or wrong answer | Evidence, citation and score checks. Policies can require a person. | Scores measure similarity, not truth. |
| Instructions hidden in evidence | Evidence is delimited and labeled as untrusted. Answers still pass the gate. Models have no tools or permissions to misuse. | Prompt injection is not solved. It can change an answer or influence the optional judge. |
| Restricted evidence reaching the wrong person | Clearance and group filters run before ranking, reranking and generation, in both channels. An answer can be read only by someone cleared for all of its evidence, including reviewers and requesters whose access was reduced later. | Document authors must classify correctly. |
| Edited ledger | Hash chain and cross-check of every column and text. The API's role cannot update or delete events. | |
| Rebuilt or truncated ledger | Signed checkpoints, verified by a separate program. | Events after the newest checkpoint. Checkpoints are only as independent as where the signer runs. A stolen retired key can backdate. False events are recorded faithfully. |
| Poisoned or stolen cache | An entry must match its source decision in the same tenant. | Redis holds answers and evidence in plain text. Restrict access to it. |
| Overload, or one tenant crowding out others | Body limits, rates, daily quota, concurrency shares, bounded queue. In the load test, the quiet tenant was never refused. | Its requests took about four times as long, because retrieval shares the CPU. Unauthenticated requests are not rate limited. |
| Provider failure or runaway cost | Deadline, retry limits, breaker, quotas. Unknown costs are counted. | There is no spending cap in currency. |
| Cross-site requests to the dashboard | HttpOnly, SameSite=Strict cookie and an Origin check. Only listed API paths are forwarded. | There is no content security policy. |
| Vulnerable dependencies | On 1 January 2027 `pip-audit` and `pnpm audit --prod` reported none. | The lint toolchain had 29 advisories. It is not in the runtime image. Container base images were not scanned. |
| Exposure of raw text | Logs and metrics were tested for prompts, tokens and tenant names. Raw text is in one table and can be erased per decision. | Backups keep erased text until they expire. Retention is not automated. Encryption at rest is up to the database. |

## Blockers for real or regulated use

1. An identity provider and its token lifetimes, tested.
2. The signer and its key under separate administration, with protected storage.
3. Retention, erasure and backup rules for prompts, answers and evidence.
4. Evaluation on the domain's own labeled cases.
5. Live provider accounts, contracts and data-residency decisions.
6. An independent security review and load tests on the target infrastructure.
