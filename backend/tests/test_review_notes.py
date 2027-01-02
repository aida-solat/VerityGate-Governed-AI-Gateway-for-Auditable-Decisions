"""A reviewer's note can be read by those who check reviews, and nobody else.

Until 1.3.0-dev notes were stored and hashed, but no route returned them.
"""
import json

import pytest

from app.db import SessionLocal, bind_tenant
from app.demo_data import ACME, BOREALIS
from app.governance import ledger
from app.schemas import ReviewRequest
from tests.conftest import GROUNDED, LedgerDb
from tests.test_ledger import record

NOTE = "Score 612 is below the limit, see policy-002."


def decide(as_user, requester="olivia", reviewer="ravi", decision="approve", note=NOTE, **body):
    held = as_user(requester).post("/ai/complete", json={
        "prompt": GROUNDED, "domain": "underwriting", "risk_level": "high", **body}).json()
    assert held["status"] == "needs_review"
    path = f"/review/{held['decision_id']}"
    assert as_user(reviewer).post(f"{path}/open").status_code == 200
    r = as_user(reviewer).post(path, json={"decision": decision, "note": note})
    assert r.status_code == 200, r.text
    return held["decision_id"]


def error(response):
    return response.status_code, response.json()["detail"]["error"]


@pytest.mark.parametrize("who", ["ravi", "ana"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_reviewers_and_auditors_read_the_note_and_leave_a_trace(as_user, who, decision):
    decision_id = decide(as_user, decision=decision)
    r = as_user(who).post(f"/review/{decision_id}/note")
    assert r.status_code == 200 and r.json()["note"] == NOTE and not r.json()["erased"]
    assert (r.json()["reviewer_subject"], r.json()["review_action"]) == ("ravi", decision)
    last = json.loads(as_user("ana").get(f"/ledger/{decision_id}/events").json()[-1]["envelope"])
    assert (last["type"], last["actor"]["subject"]) == ("review_access", who)
    assert last["body"] == {"fields": ["review_note"]}
    assert as_user("ana").get("/ledger/verify").json()["valid"]


@pytest.mark.parametrize("who", ["olivia", "adam"])
def test_operators_and_admins_cannot_read_notes(as_user, who):
    """Not even the one who asked: a note may repeat what was withheld."""
    decision_id = decide(as_user, decision="reject")
    assert error(as_user(who).post(f"/review/{decision_id}/note")) == (403, "permission_denied")
    for path in (f"/decisions/{decision_id}", "/decisions"):
        assert "below the limit" not in as_user("olivia").get(path).text


def test_the_requester_cannot_read_it_as_a_reviewer_either(as_user):
    asker = as_user("rita")  # operator and reviewer of Borealis
    adam_like = as_user("omar")
    held = asker.post("/ai/complete", json={
        "prompt": GROUNDED, "domain": "underwriting", "risk_level": "high"}).json()
    assert error(asker.post(f"/review/{held['decision_id']}/note")) == (409, "own_request")
    assert adam_like.post(f"/review/{held['decision_id']}/note").status_code == 403


def test_other_tenants_learn_nothing(as_user):
    decision_id = decide(as_user)
    for who, tenant in (("rita", None), ("casey", BOREALIS)):
        missing = as_user(who, tenant).post("/review/no-such-decision/note")
        r = as_user(who, tenant).post(f"/review/{decision_id}/note")
        assert (r.status_code, r.json()) == (404, missing.json())
        assert as_user(who, ACME).post(f"/review/{decision_id}/note").status_code == (
            200 if who == "casey" else 403)
    assert decision_id not in as_user("rita").get("/review/decided").text


def test_a_note_needs_the_clearance_of_the_evidence(as_user, client):
    from app.api.deps import demo_issuer
    adam = as_user("adam")
    adam.put("/members/quinn", json={"roles": ["operator"], "clearance": 2,
                                     "groups": ["credit-risk"]})
    headers = {"Authorization": f"Bearer {demo_issuer.token('quinn')}"}
    held = client.post("/ai/complete", headers=headers, json={
        "prompt": "May the exception committee waive the escalation rule for applicants with "
                  "verified collateral above 200 percent of the loan?",
        "domain": "underwriting", "risk_level": "high"}).json()
    assert "policy-090" in [c["doc_id"] for c in held["citations"]]
    path = f"/review/{held['decision_id']}"
    ravi = as_user("ravi")
    ravi.post(f"{path}/open")
    ravi.post(path, json={"decision": "approve", "note": "The committee may waive this."})
    assert error(as_user("ana").post(f"{path}/note")) == (409, "above_your_clearance")
    assert ravi.post(f"{path}/note").json()["note"] == "The committee may waive this."
    events = as_user("ana").get(f"/ledger/{held['decision_id']}/events").json()
    assert [e["event_type"] for e in events].count("review_access") == 2  # not ana's attempt


def test_undecided_and_unexplained_reviews(as_user):
    held = as_user("olivia").post("/ai/complete", json={
        "prompt": GROUNDED, "domain": "underwriting", "risk_level": "high"}).json()
    path = f"/review/{held['decision_id']}"
    assert error(as_user("ana").post(f"{path}/note")) == (409, "not_reviewed")
    silent = decide(as_user, note=None)
    assert as_user("ana").post(f"/review/{silent}/note").json()["note"] is None


def test_erased_notes_are_reported_as_erased(as_user):
    decision_id = decide(as_user)
    with SessionLocal() as db:
        bind_tenant(db, ACME)
        ledger.redact_content(db, decision_id, "erasure request")
    r = as_user("ana").post(f"/review/{decision_id}/note").json()
    assert r["note"] is None and r["erased"] is True


def test_decided_list_has_no_text(as_user):
    decision_id = decide(as_user, decision="reject")
    listed = as_user("ravi").get("/review/decided")
    newest = listed.json()[0]
    assert (newest["decision_id"], newest["review_action"]) == (decision_id, "reject")
    assert newest["reviewer_subject"] == "ravi" and newest["domain"] == "underwriting"
    assert "below the limit" not in listed.text and GROUNDED not in listed.text


def test_ledger_outage_hides_the_note(as_user, monkeypatch):
    from app.db import LedgerUnavailable
    decision_id = decide(as_user)

    def fail(*args, **kwargs):
        raise LedgerUnavailable("down")

    monkeypatch.setattr(ledger, "append", fail)
    r = as_user("ana").post(f"/review/{decision_id}/note")
    assert r.status_code == 503 and "below the limit" not in r.text


# --- Below the API, on both databases --------------------------------------

@pytest.fixture
def reviewed(ledger_db):
    with ledger_db.session() as db:
        record(db, ledger_db.principal(), 1)
    ravi = ledger_db.principal("ravi")
    with ledger_db.session(subject="ravi") as db:
        ledger.open_for_review(db, ravi, "d1", lambda *_: True)
        ledger.record_review(db, ravi, "d1", ReviewRequest(decision="reject", note=NOTE),
                             lambda *_: None)
    return ledger_db


def read(made: LedgerDb, who="ana", domains=None, may_read=True):
    from dataclasses import replace
    principal = made.principal(who)
    if domains is not None:
        from app.security.access import DomainRule
        rules = {d: DomainRule(groups=[] if d in domains else ["others"])
                 for d in principal.tenant.domains}
        principal = replace(principal, tenant=principal.tenant.model_copy(
            update={"domains": rules}))
    with made.session(subject=who) as db:
        return ledger.read_note(db, principal, "d1", lambda *_: may_read)


def test_domain_and_clearance_are_checked_below_the_api(reviewed):
    assert read(reviewed)[1:] == (NOTE, False)
    with pytest.raises(ledger.ReviewConflict, match="domain_not_authorized"):
        read(reviewed, domains=["logistics"])
    with pytest.raises(ledger.ReviewConflict, match="above_your_clearance"):
        read(reviewed, may_read=False)
    with reviewed.session() as db:
        assert len(ledger.list_events(db, event_type="review_access")) == 2  # opened, read once
        assert ledger.verify_chain(db)["valid"]


def test_reading_a_note_does_not_count_as_opening_the_answer(ledger_db):
    """Both are `review_access` events. Only one shows the withheld text."""
    with ledger_db.session() as db:
        record(db, ledger_db.principal(), 1)
    ravi = ledger_db.principal("ravi")
    with ledger_db.session(subject="ravi") as db:
        ledger.record_event(db, ravi, "review_access", {"fields": ["review_note"]}, "d1")
        with pytest.raises(ledger.ReviewConflict, match="content_not_opened"):
            ledger.record_review(db, ravi, "d1", ReviewRequest(decision="reject"), lambda *_: None)


# --- Access that ends while a review waits for the ledger ------------------

@pytest.mark.parametrize("change", [{"active": False}, {"clearance": 0}, {"roles": ["auditor"]}])
@pytest.mark.parametrize("step", ["open", "decide", "note"])
def test_reviewers_who_lost_access_meanwhile_get_nothing(ledger_db, change, step):
    from app.db import ledger_write
    from app.security import directory
    from app.security.access import Classification, Role
    from app.security.demo_issuer import ISSUER
    with ledger_db.session() as db:
        record(db, ledger_db.principal(), 1)
    ravi = ledger_db.principal("ravi")
    reject = ReviewRequest(decision="reject", note=NOTE)
    with ledger_db.session(subject="ravi") as db:
        if step != "open":
            ledger.open_for_review(db, ravi, "d1", lambda *_: True)
        if step == "note":
            ledger.record_review(db, ravi, "d1", reject, lambda *_: None)
    with ledger_db.session(subject="adam") as db, ledger_write(db):
        directory.put_member(db, ISSUER, "ravi", active=change.get("active", True),
                             roles=[Role(r) for r in change.get("roles", ["reviewer"])],
                             clearance=Classification(change.get("clearance", 2)),
                             groups=["credit-risk"])
    with ledger_db.session(subject="ravi") as db:
        before = len(ledger.list_events(db))
        with pytest.raises(directory.AccessDenied, match="authorization_changed"):
            if step == "open":
                ledger.open_for_review(db, ravi, "d1", lambda *_: True)
            elif step == "decide":
                ledger.record_review(db, ravi, "d1", reject, lambda *_: None)
            else:
                ledger.read_note(db, ravi, "d1", lambda *_: True)
        assert len(ledger.list_events(db)) == before


def test_the_longest_waiting_case_comes_first(as_user, monkeypatch):
    original = ledger.list_entries
    monkeypatch.setattr(ledger, "list_entries", lambda db, **kw: original(db, **{**kw, "limit": 2}))
    for n in range(3):
        as_user("olivia").post("/ai/complete", json={
            "prompt": f"{GROUNDED} ({n})", "domain": "underwriting", "risk_level": "high"})
    monkeypatch.undo()
    everything = as_user("ravi").get("/review/queue").json()
    times = [e["created_at"] for e in everything]
    assert times == sorted(times) and len(times) >= 3
    monkeypatch.setattr(ledger, "list_entries", lambda db, **kw: original(db, **{**kw, "limit": 2}))
    assert as_user("ravi").get("/review/queue").json() == everything[:2]


def test_a_case_that_was_opened_very_often_keeps_its_history(as_user):
    held = as_user("olivia").post("/ai/complete", json={
        "prompt": GROUNDED, "domain": "underwriting", "risk_level": "high"}).json()
    path, ravi = f"/review/{held['decision_id']}", as_user("ravi")
    for _ in range(101):
        ravi.post(f"{path}/open")
    ravi.post(path, json={"decision": "approve"})
    events = as_user("ana").get(f"/ledger/{held['decision_id']}/events").json()
    assert len(events) == 103 and events[-1]["event_type"] == "review"
    outcome = as_user("olivia").get(f"/decisions/{held['decision_id']}").json()
    assert outcome["receipt"]["seq"] == events[-1]["seq"]
