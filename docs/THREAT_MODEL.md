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
| Claiming a role or tenant | Neither is read from the request or the token. | |
| Naming a weaker domain or a lower risk | The server adds the rules of every domain whose evidence matches, of all domains if none does, and always for the general-purpose domain. It can raise the risk. Words that ask for a decision count in every domain. The same rules hold for cache, failover, review and retries, and a reviewer must belong to every domain involved. | Matching and phrases are heuristics. They missed 2 of 87 wrongly declared domains in a synthetic test, and a question can be worded to avoid them. Reserve domains for groups and set a minimum risk to bind a workflow. |
| A revision that exposes a restricted document | Left-out access rules are kept, wider ones are refused, and the check runs inside the publishing transaction. Withdrawing first does not help. | An administrator can publish the same text as a new document with a lower classification. The ledger shows who did. |
| Reviewer approves blindly, twice, or their own request | Opening is required and recorded. One review per decision. Own requests are refused. | Opening does not prove reading. Two colluding people can defeat this. |
| Approval of something the policy forbids | Banned phrases, lost domains and withdrawn evidence are checked again at approval, also for corrections. | Phrase matching misses paraphrase and ignores negation. |
| Unsupported or wrong answer | Evidence, citation and score checks. Policies can require a person. | Scores measure similarity, not truth. |
| Instructions hidden in evidence | Evidence is delimited and labeled as untrusted. Answers still pass the gate. Models have no tools or permissions to misuse. | Prompt injection is not solved. It can change an answer or influence the optional judge. |
| Restricted evidence reaching the wrong person | Clearance and group filters run before ranking, reranking and generation, in both channels. An answer can be read only by someone cleared for all of its evidence, including reviewers and requesters whose access was reduced later, and after a document was reclassified. | Document authors must classify correctly. |
| Edited ledger | Hash chain and cross-check of every column and text. The API's role cannot update or delete events. | |
| Rebuilt or truncated ledger | Signed checkpoints, verified by a separate program. | Events after the newest checkpoint. Checkpoints are only as independent as where the signer runs. A stolen retired key can backdate. False events are recorded faithfully. |
| Poisoned or stolen cache | An entry must match its source decision in the same tenant. | Redis holds answers and evidence in plain text. Restrict access to it. |
| Overload, or one tenant crowding out others | Body limits, rates, daily quota, concurrency shares, bounded queue. In the load test, the quiet tenant was never refused. | Its requests took three to six times as long in three runs, because retrieval shares the CPU. Unauthenticated requests are not rate limited. |
| Provider failure or runaway cost | Deadline, retry limits, breaker, quotas. Unknown costs are counted. | There is no spending cap in currency. |
| Cross-site requests to the dashboard | HttpOnly, SameSite=Strict cookie and an Origin check. Only listed API paths are forwarded. | There is no content security policy. |
| Vulnerable dependencies | On 1 January 2027 `pip-audit` and `pnpm audit --prod` reported none. | The lint toolchain had 29 advisories. It is not in the runtime image. Container base images were not scanned. |
| A dependency contacts its vendor | ONNX Runtime 1.32 sends usage telemetry to Microsoft by default. It is switched off before the library loads, and CI checks that the API image then opens no connection to the collector. See [outbound connections](#outbound-connections). | This is a setting in our own process, not a network barrier. Another dependency, an update or injected code could still connect out. |
| Exposure of raw text | Logs and metrics were tested for prompts, tokens and tenant names. Raw text is in one table and can be erased per decision. Afterward neither the cache nor a retry returns it. Reviewers' notes need the clearance of the evidence, and each reading is recorded. | Each reuse from the cache is a decision of its own, with its own copy to erase. Redis keeps an unusable copy for up to an hour, and backups until they expire. Retention is not automated. Encryption at rest is up to the database. |

## Outbound connections

**Telemetry is off. Egress is not restricted.** These are different controls:

| | What it does | Who enforces it | State |
| --- | --- | --- | --- |
| Telemetry switch | Asks one library not to send anything | The library itself | Done in code, for every deployment |
| Egress restriction | Blocks every destination that is not allowed, whatever the code does | The network: firewall, security group or network policy | Not provided. Neither the Compose file nor the cloud templates restrict outbound traffic. |

For real use, allow the API to reach only its database, Redis, identity provider, model providers and trace collector.

What was observed with ONNX Runtime 1.32.0 in a Docker network without a route out, against a stand-in for the collector:

- **By default** it connected about 10 seconds after loading. In one minute of embedding and reranking it sent one event, with the operating system, processor architecture, container type, library version, process name, session IDs and a hashed device ID. Marker texts placed in the query and the document were not in it.
- **After calling its `disable_telemetry_events()`** it sent the same event.
- **With `ORT_DISABLE_TELEMETRY=1`** it made no connection.

This is one version and one minute. The library's [source](https://github.com/microsoft/onnxruntime/blob/v1.32.0/onnxruntime/core/platform/telemetry_1ds.cc) defines more events, such as model names and hashes, run counts and filtered error messages. The stand-in did not receive any of those in this test. We found no evidence that prompts or evidence were sent, and have not proven that for every event.

## Blockers for real or regulated use

1. An identity provider and its token lifetimes, tested.
2. The signer and its key under separate administration, with protected storage.
3. Retention, erasure and backup rules for prompts, answers and evidence.
4. Evaluation on the domain's own labeled cases.
5. Live provider accounts, contracts and data-residency decisions.
6. Outbound network access limited to known destinations.
7. An independent security review and load tests on the target infrastructure.
