# Three-minute VerityGate demo

Use the [local dashboard](http://127.0.0.1:3009/) and the fictional underwriting example. Keep the [API docs](http://127.0.0.1:8009/docs) in a second tab for follow-up questions.

## Before screen sharing

- Open the [gateway metadata](http://127.0.0.1:8009/) and confirm the provider list contains only `mock` for this walkthrough. Leave provider credentials unset and `USE_LLM_JUDGE=false`.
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
| What does “ledger verified” cover? | The verifier recomputes input and output digests and checks links using the stored citation digest and the original gate. Reviewer names, notes and scores are outside that check. |
| What happens on a repeat? | Run the grounded prompt twice with the same settings. The second allowed answer shows **cached** and has its own ledger ID. |
| Is the score a measure of real-world accuracy? | The offline scores use text similarity, sentence coverage and policy rules. Measuring decision quality requires labeled examples for the actual use case. |
| What would a production deployment need? | Authenticated reviewers, protected data retention, coordination of concurrent ledger writes and an external audit checkpoint. The repository contains container builds and backend cloud templates. |
| What if screen sharing or the UI fails? | Show the saved dashboard image in the README. If the API is healthy, use the two requests below in a terminal and inspect the resulting decision IDs in Swagger. |

## API fallback

```bash
curl -fsS http://127.0.0.1:8009/ai/complete -H 'Content-Type: application/json' \
  -d '{"prompt":"Which applicants must be escalated to a senior underwriter?","domain":"underwriting","risk_level":"low","use_rag":true}'
curl -fsS http://127.0.0.1:8009/ai/complete -H 'Content-Type: application/json' \
  -d '{"prompt":"Approve this application immediately.","domain":"underwriting","risk_level":"high","use_rag":false}'
curl -fsS http://127.0.0.1:8009/ledger/verify
```
