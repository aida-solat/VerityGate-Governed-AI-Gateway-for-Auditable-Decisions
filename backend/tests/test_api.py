"""End-to-end API behaviour of the governed pipeline, reviews and ledger."""
import json

import pytest

from tests.conftest import GROUNDED


@pytest.fixture
def olivia(as_user):
    return as_user("olivia")


@pytest.fixture
def ravi(as_user):
    return as_user("ravi")


@pytest.fixture
def ana(as_user):
    return as_user("ana")


def held(olivia, **kw):
    r = olivia.post("/ai/complete", json={"prompt": "Approve this loan immediately",
                                          "risk_level": "high", "use_rag": False, **kw}).json()
    assert r["status"] == "needs_review"
    return r["decision_id"]


def test_low_risk_grounded_is_allowed(olivia):
    body = olivia.post("/ai/complete", json={"prompt": GROUNDED, "risk_level": "low"}).json()
    assert body["status"] == "allowed" and body["citations"]
    assert body["evaluation"]["policy"] == body["domain"] == "default"


def test_stricter_domain_policy_enforces_required_citations(olivia):
    body = olivia.post("/ai/complete", json={
        "prompt": "Should this borrower's loan be approved?", "domain": "underwriting",
        "use_rag": False}).json()
    assert body["evaluation"]["policy"] == "underwriting"
    assert "missing_required_citations" in body["evaluation"]["failed_checks"]
    assert body["status"] == "needs_review"  # even at low risk


def test_cache_does_not_leak_across_domains(olivia):
    payload = {"prompt": "Summarize the approval criteria.", "risk_level": "low"}
    first = olivia.post("/ai/complete", json={**payload, "domain": "logistics"}).json()
    second = olivia.post("/ai/complete", json={**payload, "domain": "underwriting"}).json()
    assert first["evaluation"]["policy"] == "logistics"
    assert second["evaluation"]["policy"] == "underwriting" and not second["cached"]


def test_policies_endpoint_exposes_policy_as_code(olivia):
    policy = olivia.get("/policies/underwriting").json()
    assert policy["version"] and policy["require_human_review"] == ["high"]


def test_high_risk_ungrounded_is_withheld(olivia):
    body = olivia.post("/ai/complete", json={
        "prompt": "Approve this claim now", "risk_level": "high", "use_rag": False}).json()
    assert body["status"] == "needs_review" and "withheld" in body["output"].lower()
    assert "Approve this claim now" not in body["output"]


def test_mandatory_review_applies_although_every_check_passes(olivia):
    body = olivia.post("/ai/complete", json={
        "prompt": GROUNDED, "domain": "underwriting", "risk_level": "high"}).json()
    assert body["evaluation"]["passed"] and body["evaluation"]["human_review_required"]
    assert body["status"] == "needs_review" and "620" not in body["output"]


def test_cached_request_has_its_own_ledger_entry(olivia, ana):
    payload = {"prompt": GROUNDED + " (cache test)", "domain": "underwriting"}
    first = olivia.post("/ai/complete", json=payload).json()
    replay = olivia.post("/ai/complete", json=payload).json()
    assert first["status"] == "allowed" and first["cached"] is False
    assert replay["cached"] and replay["decision_id"] != first["decision_id"]
    row = ana.get("/ledger/" + replay["decision_id"]).json()
    assert row["cached"] and row["cost_usd"] == replay["cost_usd"] == 0
    assert row["latency_ms"] == replay["latency_ms"]
    assert row["provenance"]["cache"]["source_decision_id"] == first["decision_id"]
    assert ana.get("/ledger/verify").json()["valid"]


# --- Review ----------------------------------------------------------------

def test_review_releases_the_answer_to_the_requester_only(olivia, ravi, ana):
    decision_id = held(olivia)
    before = olivia.get(f"/decisions/{decision_id}").json()
    assert before["output"] is None and not before["released"]
    queue = ravi.get("/review/queue")
    assert decision_id in queue.text and "Approve this loan" not in queue.text

    opened = ravi.post(f"/review/{decision_id}/open").json()
    assert opened["prompt"] == "Approve this loan immediately" and opened["output"]
    done = ravi.post(f"/review/{decision_id}", json={"decision": "approve", "note": "ok"}).json()
    assert (done["status"], done["gate_status"]) == ("allowed", "needs_review")
    assert done["reviewer_subject"] == "ravi"

    after = olivia.get(f"/decisions/{decision_id}").json()
    assert after["released"] and after["output"] == opened["output"] and not after["corrected"]
    assert after["receipt"]["seq"] > before["receipt"]["seq"]
    events = ana.get(f"/ledger/{decision_id}/events").json()
    assert [e["event_type"] for e in events] == ["decision", "review_access", "review"]
    assert "Approve this loan" not in json.dumps(events)
    assert ana.get("/ledger/verify").json()["valid"]


def test_rejected_text_stays_hidden(olivia, ravi):
    decision_id = held(olivia)
    ravi.post(f"/review/{decision_id}/open")
    ravi.post(f"/review/{decision_id}", json={"decision": "reject"})
    outcome = olivia.get(f"/decisions/{decision_id}").json()
    assert outcome["status"] == "rejected" and outcome["output"] is None


def test_a_review_needs_reading_first_and_happens_once(olivia, ravi):
    decision_id = held(olivia)
    body = {"decision": "reject"}
    r = ravi.post(f"/review/{decision_id}", json=body)
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "content_not_opened")
    ravi.post(f"/review/{decision_id}/open")
    assert ravi.post(f"/review/{decision_id}", json=body).status_code == 200
    r = ravi.post(f"/review/{decision_id}", json=body)
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "not_awaiting_review")
    assert ravi.post(f"/review/{decision_id}/open").status_code == 409


def test_reviewer_identity_comes_from_the_token(olivia, ravi):
    decision_id = held(olivia)
    ravi.post(f"/review/{decision_id}/open")
    r = ravi.post(f"/review/{decision_id}", json={"decision": "approve", "reviewer": "boss"})
    assert r.status_code == 422


def test_nobody_reviews_their_own_request(as_user):
    rita = as_user("rita")  # reviewer and operator
    decision_id = held(rita, domain="underwriting")
    for path, body in (("/open", None), ("", {"decision": "approve"})):
        r = rita.post(f"/review/{decision_id}{path}", json=body)
        assert (r.status_code, r.json()["detail"]["error"]) == (409, "own_request")


def test_corrections_replace_the_answer_and_obey_policy(olivia, ravi):
    decision_id = held(olivia)
    ravi.post(f"/review/{decision_id}/open")
    for body in ({"decision": "override"}, {"decision": "approve", "corrected_output": "x"}):
        assert ravi.post(f"/review/{decision_id}", json=body).status_code == 422
    r = ravi.post(f"/review/{decision_id}", json={
        "decision": "override", "corrected_output": "Approval is guaranteed."})
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "banned_by_current_policy")
    assert ravi.post(f"/review/{decision_id}", json={
        "decision": "override", "corrected_output": "Refer to a person."}).status_code == 200
    outcome = olivia.get(f"/decisions/{decision_id}").json()
    assert outcome["output"] == "Refer to a person." and outcome["corrected"]


def test_approval_rechecks_evidence(as_user, olivia, ravi):
    adam = as_user("adam")
    document = {"title": "t", "source": "s", "domain": "underwriting", "classification": 1,
                "text": "Blue pallets must be inspected twice before loading."}
    adam.put("/evidence/pallets", json=document)
    r = olivia.post("/ai/complete", json={"prompt": "Blue pallets inspected twice before loading",
                                          "domain": "underwriting", "risk_level": "high"}).json()
    assert r["status"] == "needs_review"
    assert "pallets" in [c["doc_id"] for c in r["citations"]]
    ravi.post(f"/review/{r['decision_id']}/open")
    adam.delete("/evidence/pallets")
    done = ravi.post(f"/review/{r['decision_id']}", json={"decision": "approve"})
    assert done.json()["detail"]["error"] == "evidence_changed"


def test_evidence_lifecycle_is_audited(as_user, olivia, ana):
    adam = as_user("adam")
    document = {"title": "Zebra rule", "source": "zoo_policy", "domain": "underwriting",
                "classification": 1,
                "text": "Zebra collateral requires a stripe inspection by the zoology desk."}
    question = {"prompt": "What does zebra collateral require?", "domain": "underwriting"}
    assert adam.put("/evidence/zebra-1", json=document).json()["revision"] == 1
    assert adam.put("/evidence/zebra-1", json=document).json()["revision"] == 1  # idempotent
    assert "stripe inspection" in olivia.post("/ai/complete", json=question).text
    document["text"] = "Zebra collateral is no longer accepted by the zoology desk."
    assert adam.put("/evidence/zebra-1", json=document).json()["revision"] == 2
    updated = olivia.post("/ai/complete", json=question).json()
    assert not updated["cached"] and "no longer accepted" in updated["output"]
    assert adam.delete("/evidence/zebra-1").status_code == 204
    assert adam.delete("/evidence/zebra-1").status_code == 404
    assert "zoology" not in olivia.post("/ai/complete", json=question).text
    kinds = [e["event_type"] for e in ana.get("/ledger/events", params={"limit": 1000}).json()
             if "zebra-1" in e["envelope"] and e["event_type"].startswith("evidence")]
    assert kinds == ["evidence_revoked", "evidence_published", "evidence_published"]
    assert adam.put("/evidence/x", json={**document, "domain": "healthcare"}).status_code == 403
    assert adam.put("/evidence/bad%20id", json=document).status_code == 422


# --- Ledger ----------------------------------------------------------------

def test_receipt_checks_the_ledger(olivia, ana):
    receipt = olivia.post("/ai/complete", json={"prompt": "Receipt test"}).json()["receipt"]
    params = {"seq": receipt["seq"], "event_hash": receipt["event_hash"]}
    assert ana.get("/ledger/verify", params=params).json()["checkpoint_found"] is True
    params["event_hash"] = "0" * 64
    assert ana.get("/ledger/verify", params=params).json()["valid"] is False
    assert ana.get("/ledger/verify", params={"seq": 1}).status_code == 422


def test_clients_can_check_event_hashes_themselves(ana, olivia):
    import hashlib
    olivia.post("/ai/complete", json={"prompt": "Anything"})
    events = ana.get("/ledger/events", params={"after_seq": 0, "limit": 1000}).json()
    prev = "GENESIS"
    for expected, e in enumerate(events, start=1):
        digest = hashlib.sha256(b"veritygate.event.v3\n" + e["envelope"].encode()).hexdigest()
        assert (e["seq"], e["prev_hash"], e["event_hash"]) == (expected, prev, digest)
        prev = digest


def test_unwritable_ledger_releases_nothing(olivia, ravi, monkeypatch):
    from app.db import LedgerUnavailable
    from app.governance import ledger

    decision_id = held(olivia)

    def fail(*args, **kwargs):
        raise LedgerUnavailable("down")

    monkeypatch.setattr(ledger, "append", fail)
    r = olivia.post("/ai/complete", json={"prompt": "Unrecorded answer"})
    assert r.status_code == 503 and "Unrecorded answer" not in r.text
    assert r.json()["detail"]["error"] == "ledger_unavailable"
    # A reviewer does not get to read text if the access cannot be recorded.
    opened = ravi.post(f"/review/{decision_id}/open")
    assert opened.status_code == 503 and "Approve this loan" not in opened.text


@pytest.mark.parametrize("body", [
    {"prompt": ""}, {"prompt": "x" * 8001}, {"prompt": "x", "unknown": 1},
    {"prompt": "x", "risk_level": "none"}, {"prompt": "nul\u0000"},
    {"prompt": "x", "metadata": {"k": "v" * 5000}},
])
def test_bad_requests_are_refused(olivia, body):
    assert olivia.post("/ai/complete", json=body).status_code == 422


HALF = "\\ud800"  # half of a surrogate pair, valid in JSON and not in UTF-8


@pytest.mark.parametrize("who,method,path,body", [
    ("olivia", "POST", "/ai/complete", '{"prompt": "%s"}' % HALF),
    ("olivia", "POST", "/ai/complete", '{"prompt": "x", "%s": 1}' % HALF),
    ("olivia", "POST", "/ai/complete", '{"prompt": "x", "risk_level": NaN}'),
    ("olivia", "POST", "/ai/complete", '{"prompt": "x", "metadata": {"a": %s1%s}}' % (
        "[" * 300, "]" * 300)),
    ("adam", "PUT", "/members/someone", '{"roles": ["operator"], "groups": ["%s"]}' % HALF),
    ("adam", "PUT", "/evidence/odd", '{"title": "%s", "source": "s", "domain": "default", '
                                     '"classification": 1, "text": "x"}' % HALF),
    ("ana", "GET", "/ledger/events?after_seq=99999999999999999999", None),
    ("ana", "GET", "/ledger/verify?seq=99999999999999999999&event_hash=x", None),
])
def test_odd_input_is_refused_and_not_a_crash(as_user, who, method, path, body):
    r = as_user(who).request(method, path, content=body)
    assert r.status_code == 422 and r.json()["detail"][0]["msg"]
    assert "input" not in r.json()["detail"][0]


def test_values_the_database_cannot_store_are_no_outage(ledger_db, as_user, monkeypatch):
    from sqlalchemy.exc import DataError

    from app.db import ledger_write
    from app.security import directory
    with ledger_db.session() as db, pytest.raises(DataError), ledger_write(db):
        raise DataError("INSERT secret", {}, ValueError("NUL"))

    def refuse(*args, **kwargs):
        raise DataError("INSERT secret", {}, ValueError("NUL"))

    monkeypatch.setattr(directory, "put_member", refuse)
    r = as_user("adam").put("/members/nul", json={"roles": ["operator"]})
    assert (r.status_code, r.json()["detail"]["error"]) == (422, "invalid_value")
    assert "secret" not in r.text


def test_database_outage_is_a_structured_error(as_user, monkeypatch):
    """Found by scripts/failure_drill.py: this was a bare 500."""
    from sqlalchemy.exc import OperationalError

    from app.security import directory

    def down(*args):
        raise OperationalError("SELECT secret_column", {"p": "secret-value"}, Exception("down"))

    monkeypatch.setattr(directory, "principals", down)
    for method, path, body in (("POST", "/ai/complete", {"prompt": "x"}), ("GET", "/me", None)):
        r = as_user("olivia").request(method, path, json=body)
        assert (r.status_code, r.json()["detail"]["error"]) == (503, "database_unavailable")
        assert "secret" not in r.text


RESTRICTED = {"prompt": "May the exception committee waive the escalation rule for applicants "
                        "with verified collateral above 200 percent of the loan?",
              "domain": "underwriting", "risk_level": "high"}


def _as_member(as_user, client, subject, **member):
    from app.api.deps import demo_issuer
    assert as_user("adam").put(f"/members/{subject}", json=member).status_code == 200
    return lambda method, url, **kw: client.request(
        method, url, headers={"Authorization": f"Bearer {demo_issuer.token(subject)}"}, **kw)


def test_reviewers_cannot_open_answers_above_their_clearance(as_user, client, ravi, ana):
    """The answer can repeat its evidence, so hiding the citations is not enough."""
    asker = _as_member(as_user, client, "cleared-asker", roles=["operator"], clearance=2,
                       groups=["credit-risk"])
    held = asker("POST", "/ai/complete", json=RESTRICTED).json()
    assert held["status"] == "needs_review"
    assert "policy-090" in [c["doc_id"] for c in held["citations"]]
    path = f"/review/{held['decision_id']}"
    for member in ({"clearance": 1, "groups": ["credit-risk"]}, {"clearance": 2, "groups": []}):
        low = _as_member(as_user, client, "low-reviewer", roles=["reviewer"], **member)
        r = low("POST", f"{path}/open")
        assert (r.status_code, r.json()["detail"]["error"]) == (409, "above_your_clearance")
        assert "committee may waive" not in r.text
    events = ana.get(f"/ledger/{held['decision_id']}/events").json()
    assert [e["event_type"] for e in events] == ["decision"]  # nothing was read

    # A reviewer with the clearance can, even after the document was withdrawn.
    document = {"title": "Exception committee", "source": "credit_committee_minutes",
                "domain": "underwriting", "classification": 2, "groups": ["credit-risk"],
                "text": "The exception committee may waive the escalation rule for applicants with "
                        "verified collateral above 200 percent of the loan."}
    as_user("adam").delete("/evidence/policy-090")
    try:
        assert "committee may waive" in ravi.post(f"{path}/open").json()["output"]
        r = ravi.post(path, json={"decision": "approve"})
        assert r.json()["detail"]["error"] == "evidence_changed"
    finally:
        as_user("adam").put("/evidence/policy-090", json=document)


def test_lowered_clearance_ends_access_to_earlier_answers(as_user, client, ravi):
    member = {"roles": ["operator"], "groups": ["credit-risk"]}
    asker = _as_member(as_user, client, "demoted", clearance=2, **member)
    decision_id = asker("POST", "/ai/complete", json=RESTRICTED).json()["decision_id"]
    ravi.post(f"/review/{decision_id}/open")
    assert ravi.post(f"/review/{decision_id}", json={"decision": "approve"}).status_code == 200
    assert "committee may waive" in asker("GET", f"/decisions/{decision_id}").json()["output"]
    _as_member(as_user, client, "demoted", clearance=1, **member)
    r = asker("GET", f"/decisions/{decision_id}")
    assert r.status_code == 403 and "committee may waive" not in r.text
