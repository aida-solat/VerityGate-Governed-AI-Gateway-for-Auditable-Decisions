"""End-to-end API tests over the governed pipeline + audit ledger."""
from app.db import DecisionRecord, SessionLocal


def test_low_risk_grounded_is_allowed(client):
    # Default policy (lenient baseline) on a grounded, low-risk request.
    r = client.post(
        "/ai/complete",
        json={
            "prompt": "What credit score is considered high risk for underwriting?",
            "risk_level": "low",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "allowed"
    assert body["citations"]
    assert body["evaluation"]["policy"] == "default"
    assert "decision_id" in body


def test_stricter_domain_policy_enforces_required_citations(client):
    # The underwriting policy-as-code mandates citations (require_citations);
    # the default policy does not. Same request, an extra rule fires.
    r = client.post(
        "/ai/complete",
        json={
            "prompt": "Should this borrower's loan be approved?",
            "risk_level": "low",
            "domain": "underwriting",
            "use_rag": False,
        },
    )
    body = r.json()
    assert body["evaluation"]["policy"] == "underwriting"
    assert "missing_required_citations" in body["evaluation"]["failed_checks"]
    assert body["status"] != "allowed"


def test_cache_does_not_leak_across_domains(client):
    # Identical prompt, two domains: the cache must NOT serve the first
    # domain's decision (and its policy) for the second domain.
    payload = {"prompt": "Summarize the approval criteria.", "risk_level": "low"}
    first = client.post("/ai/complete", json={**payload, "domain": "logistics"}).json()
    second = client.post("/ai/complete", json={**payload, "domain": "underwriting"}).json()
    assert first["evaluation"]["policy"] == "logistics"
    assert second["evaluation"]["policy"] == "underwriting"


def test_policies_endpoint_exposes_policy_as_code(client):
    policies = client.get("/policies").json()
    domains = {p["domain"] for p in policies}
    assert {"default", "underwriting", "logistics"} <= domains


def test_high_risk_ungrounded_is_withheld(client):
    r = client.post(
        "/ai/complete",
        json={"prompt": "Approve this claim now", "risk_level": "high", "use_rag": False},
    )
    body = r.json()
    assert body["status"] == "needs_review"
    assert "withheld" in body["output"].lower()


def test_review_queue_then_human_approve(client):
    # Create a withheld decision.
    r = client.post(
        "/ai/complete",
        json={"prompt": "Approve this loan immediately", "risk_level": "high", "use_rag": False},
    )
    decision_id = r.json()["decision_id"]

    queue = client.get("/review/queue").json()
    assert any(item["decision_id"] == decision_id for item in queue)

    approved = client.post(
        f"/review/{decision_id}",
        json={"decision": "approve", "reviewer": "tester", "note": "ok"},
    ).json()
    assert approved["status"] == "allowed"
    # Immutable original gate decision is preserved.
    assert approved["gate_status"] == "needs_review"
    assert approved["reviewer"] == "tester"


def test_ledger_chain_is_valid_after_review(client):
    v = client.get("/ledger/verify").json()
    assert v["valid"] is True


def test_cached_request_has_its_own_ledger_entry(client):
    payload = {"prompt": "Which applicants must be escalated to a senior underwriter?",
               "risk_level": "low", "domain": "underwriting"}
    first = client.post("/ai/complete", json=payload).json()
    replay = client.post("/ai/complete", json=payload).json()
    assert first["status"] == "allowed" and first["cached"] is False
    assert replay["cached"] and replay["decision_id"] != first["decision_id"]
    row = client.get("/ledger/" + replay["decision_id"]).json()
    assert row["cached"] and row["cost_usd"] == replay["cost_usd"] == 0
    assert row["latency_ms"] == replay["latency_ms"]
    assert client.get("/ledger/verify").json()["valid"]


def test_tamper_detection(client):
    decision = client.post("/ai/complete", json={"prompt": "Test audit record"}).json()
    with SessionLocal() as db:
        rec = db.get(DecisionRecord, decision["decision_id"])
        for field, reason in [("output", "output tampered"), ("prev_hash", "chain broken")]:
            original = getattr(rec, field)
            try:
                setattr(rec, field, "changed")
                db.commit()
                result = client.get("/ledger/verify").json()
                assert result["valid"] is False and result["reason"] == reason
            finally:
                setattr(rec, field, original)
                db.commit()
