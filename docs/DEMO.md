# Three-minute VerityGate demo

Use the [local dashboard](http://127.0.0.1:3009/) and the fictional underwriting example. Keep the [API docs](http://127.0.0.1:8009/docs) in a second tab for follow-up questions.

## Terminal version

This runs every scenario offline against a new database under `.demo/`, and exits with an error if any outcome differs from the description. It needs no running services.

```bash
micromamba run -n veritygate python scripts/demo.py
```

It shows a grounded answer allowed, a high-risk request sent to review and resolved, a banned phrase rejected, a cache hit with its own event, a provider outage, and ledger verification, including an edit to a copy of the ledger being detected.

## Dashboard on a separate database

To leave `backend/veritygate.db` untouched, serve the API from a demo database on port 8019 and point a dashboard at it. Run each block from the repository root in its own terminal.

```bash
micromamba run -n veritygate python scripts/demo.py serve
```

```bash
cd frontend && BACKEND_URL=http://127.0.0.1:8019 pnpm dev --hostname 127.0.0.1
```

Stop any other dashboard started from this checkout first: they share port 3009 and the `.next` directory. The links below use port 8009. Use 8019 for this setup.

## Before screen sharing

- Open the [gateway metadata](http://127.0.0.1:8009/) and confirm `provider_mode` is `mock`. The dashboard header shows **mock provider**. Leave `USE_LLM_JUDGE=false`.
- Check that the [dashboard health endpoint](http://127.0.0.1:3009/api/health) returns `{"status":"ok"}` and the dashboard says **ledger verified**.
- Existing records can stay in the database. Match the first 12 characters of the response ID to the review card and expanded ledger record.

## 0:00–0:25 · Introduce the problem

> Imagine an underwriter asks an AI assistant to approve an application. What should the product do if it can’t find the policy that supports the answer? I built VerityGate so the team can make that decision explicitly and see the evidence afterward. I’ll show you two requests and one human review.

## 0:25–1:05 · Show a grounded answer

Keep **underwriting**, **low** risk and **Use RAG retrieval** selected. Run the prefilled prompt.

```text
Which applicants must be escalated to a senior underwriter?
```

Point to **allowed**, citation **policy-002** and the **underwriting** policy label. The source snippet contains the escalation rule. The credit-score cutoff is fictional demo data.

> Here the question asks what the policy says. You can read the supporting passage alongside the answer. I’m using a mock provider so we can reproduce this result. The retrieval, scoring and decision record all run live.

## 1:05–1:50 · Remove the evidence

Replace the prompt, choose **high** risk, keep **underwriting** and clear **Use RAG retrieval**.

```text
Approve this application immediately.
```

Run it. Point to **needs_review**, **missing_required_citations**, and the matching ID in **Review Queue**.

> This request asks for a decision, and I’ve deliberately removed its evidence. The underwriting policy requires citations. The gate withholds the answer and puts the case in the review queue. You can see exactly which check failed.

## 1:50–2:40 · Close the loop

Open **Review** on the matching card. Enter your name. Use the note **Missing supporting evidence. Request the policy documents.** Choose **Reject**. Open **Decision Ledger** and expand the matching row.

> The card has left the queue. The original automated decision was “needs review.” The effective status is now “rejected,” and here are the reviewer and their reason. Both outcomes refer to the same decision ID.

## 2:40–3:00 · Explain one engineering choice

> I separated evaluation from release authority. Teams can change the evidence thresholds in a policy file, while the gate remains a small, testable function. For a client rollout, I’d start with historical review cases, measure how often the gate releases an unsupported answer, and tune the thresholds with the people who own that risk.

## If they ask

| Question | Answer |
| --- | --- |
| Does every high-risk request need a person? | A high-risk request passes when all checks pass. An ordinary failure sends it to review. A banned phrase triggers rejection at any risk level. |
| What does “ledger verified” cover? | The verifier recomputes both hash chains and compares every record column, including scores and the review, with the recorded events. It cannot detect someone with database access rebuilding the whole ledger, unless you hold a receipt from before. Records from v1.2.1 or earlier are anchored as they were found. |
| What happens on a repeat? | Run the grounded prompt twice with the same settings. The second allowed answer shows **cached**, has its own ledger ID and names the decision it was reused from. Any change to the prompt or settings is a miss. |
| What if the provider is down? | Calls have a timeout, one retry and a deadline. The caller gets an error, nothing is released and the ledger records the failed attempts. In the demo API, send `"provider": "mock-unavailable"`. |
| What if two people review the same decision? | The first review is recorded. The second gets a 409. |
| Is the score a measure of real-world accuracy? | The offline scores use text similarity, sentence coverage and policy rules. Measuring decision quality requires labeled examples for the actual use case. |
| What would a production deployment need? | Authenticated reviewers, protected data retention, an external audit checkpoint and evaluation on labeled cases. The [roadmap](ROADMAP.md) lists what is not built. The repository contains container builds and backend cloud templates. |
| What if screen sharing or the UI fails? | Run `scripts/demo.py` in a terminal. It needs neither the dashboard nor a running API. |

## API fallback

```bash
curl -fsS http://127.0.0.1:8009/ai/complete -H 'Content-Type: application/json' \
  -d '{"prompt":"Which applicants must be escalated to a senior underwriter?","domain":"underwriting","risk_level":"low","use_rag":true}'
curl -fsS http://127.0.0.1:8009/ai/complete -H 'Content-Type: application/json' \
  -d '{"prompt":"Approve this application immediately.","domain":"underwriting","risk_level":"high","use_rag":false}'
curl -fsS http://127.0.0.1:8009/ledger/verify
```
