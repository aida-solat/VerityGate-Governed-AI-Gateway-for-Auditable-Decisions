# Proposed extensions

Nothing on this page is implemented. Each item is a separate engineering milestone because it changes a trust boundary or needs infrastructure that this repository does not have. The [threat model](THREAT_MODEL.md) describes the current gaps.

| Milestone | Why it is separate | Done when |
| --- | --- | --- |
| **Authenticated access and reviewer roles** | Needs an identity provider and changes every endpoint. Until then, reviewer names are only claims. | Reviews carry a verified subject, permissions separate callers from reviewers, reads are authorized and CORS is restricted. |
| **Reviewer access to withheld content** | Reviewers currently decide from scores and failed checks. Showing the prompt, evidence and answer without authentication would expose sensitive text. | An authorized reviewer can read the withheld answer and evidence, and each access is recorded. |
| **External ledger checkpoints** | Needs a store or signer that database administrators do not control. | Head hashes are signed or written to write-once storage on a schedule, and verification checks them automatically. |
| **Mandatory human approval by policy** | Changes the gate matrix. Today a high-risk answer that passes every check is released. | A policy can require a review for chosen risk levels, whatever the scores. |
| **Evaluation on labeled cases** | Needs domain data and experts. Current thresholds are examples. | False-release and escalation rates are measured per domain and thresholds are justified by them. |
| **Tenant isolation** | Affects policies, evidence, cache keys and ledger chains. | Each tenant has separate data and its own chain, which also raises append throughput. |
| **Managed evidence index** | Replaces the in-memory demo store. | Documents are versioned outside the process and citations resolve to an exact revision. |
| **Data lifecycle** | Deleting raw text must not break verification. | Raw prompts and outputs can be redacted or expired while their digests stay verifiable. |
| **Overload protection** | Needs traffic data to tune. | Rate limits, budgets and a circuit breaker exist and have been load tested. |
