"""After an operator erases a decision's text, nothing brings it back.

Until 1.3.0-dev a retry with the decision's idempotency key ended in a bare 500,
and the cache could hand out the erased answer for up to an hour.
"""
import asyncio

import pytest

from app.db import SessionLocal, TenantEvent, bind_tenant
from app.demo_data import ACME
from app.governance import ledger
from app.schemas import CompletionRequest
from tests.conftest import GROUNDED, LedgerDb, ScriptedProvider

ANSWER = ("Applicants with a credit score below 620 are classified as high risk and must be "
          "escalated to a senior underwriter.")


def ask(gateway, ledger_db, key=None, **kw):
    req = CompletionRequest(prompt=GROUNDED, domain="underwriting", **kw)
    with ledger_db.session() as db:
        return asyncio.run(gateway.complete(req, ledger_db.principal(), db, key))


def erase(ledger_db, decision_id):
    with LedgerDb(ledger_db.owner_url, ledger_db.owner_url).session() as db:
        ledger.redact_content(db, decision_id, "erasure request 41")


def history(ledger_db):
    with ledger_db.session() as db:
        assert ledger.verify_chain(db)["valid"]
        return [(e.seq, e.event_hash) for e in db.query(TenantEvent).order_by(TenantEvent.seq)]


@pytest.mark.parametrize("risk", ["low", "high"])
def test_replay_after_erasure(ledger_db, make_gateway, risk):
    provider = ScriptedProvider("openai", ANSWER)
    gateway = make_gateway(provider)
    made, _ = ask(gateway, ledger_db, "erased-key", risk_level=risk)
    before = history(ledger_db)
    erase(ledger_db, made.decision_id)
    after = history(ledger_db)
    assert after[:-1] == before  # one event was added, none was changed
    for _ in range(2):  # the key stays taken, so a retry never asks again
        with pytest.raises(ledger.ContentErased) as gone:
            ask(gateway, ledger_db, "erased-key", risk_level=risk)
        assert gone.value.decision_id == made.decision_id 
    assert len(provider.calls) == 1 and history(ledger_db) == after
    # A new key is a new question, by the caller's own choice.
    again, replayed = ask(gateway, ledger_db, "another-key", risk_level=risk)
    assert not replayed and again.decision_id != made.decision_id and len(provider.calls) == 2


def test_the_cache_does_not_return_erased_text(ledger_db, make_gateway):
    provider = ScriptedProvider("openai", ANSWER)
    gateway = make_gateway(provider)
    made, _ = ask(gateway, ledger_db)
    assert ask(gateway, ledger_db)[0].cached
    erase(ledger_db, made.decision_id)
    fresh, _ = ask(gateway, ledger_db)
    assert not fresh.cached and len(provider.calls) == 2


def test_text_erased_during_a_cache_hit_is_not_released(ledger_db, make_gateway):
    """The erasure happens after the entry was checked against its source."""
    gateway = make_gateway(ScriptedProvider("openai", ANSWER))
    made, _ = ask(gateway, ledger_db)
    original = ledger.cached_answer_matches_source

    def check_then_erase(db, response):
        valid = original(db, response)
        db.rollback()
        erase(ledger_db, made.decision_id)
        return valid

    with pytest.MonkeyPatch.context() as m:
        m.setattr(ledger, "cached_answer_matches_source", check_then_erase)
        with pytest.raises(ledger.ReleaseBlocked, match="content_erased"):
            ask(gateway, ledger_db)
    with ledger_db.session() as db:
        assert len(ledger.list_entries(db)) == 1


# --- Over HTTP -------------------------------------------------------------

def erase_in_app(decision_id):
    with SessionLocal() as db:
        bind_tenant(db, ACME)
        ledger.redact_content(db, decision_id, "erasure request 41")


def test_the_caller_is_told_that_it_is_gone(as_user):
    body = {"prompt": f"{GROUNDED} (to be erased)", "domain": "underwriting"}
    headers = {"Idempotency-Key": "http-erased-key"}
    olivia = as_user("olivia")
    made = olivia.post("/ai/complete", json=body, headers=headers).json()
    assert "620" in made["output"]
    outcome = olivia.get(f"/decisions/{made['decision_id']}").json()
    assert outcome["output"] and not outcome["erased"]
    erase_in_app(made["decision_id"])

    r = olivia.post("/ai/complete", json=body, headers=headers)
    detail = r.json()["detail"]
    assert (r.status_code, detail["error"]) == (410, "content_erased")
    assert detail["request_id"] == made["decision_id"]
    assert "credit score" not in r.text and "erasure request" not in r.text
    outcome = olivia.get(f"/decisions/{made['decision_id']}").json()
    assert outcome["erased"] and outcome["released"] and outcome["output"] is None
    # Nobody else can learn from the key that there was anything.
    other = as_user("omar").post("/ai/complete", json=body, headers=headers)
    assert other.status_code == 200 and made["decision_id"] not in other.text
    assert as_user("omar").get(f"/decisions/{made['decision_id']}").status_code == 404


def test_an_answer_rejected_after_its_release_is_not_replayed(as_user):
    """Warned answers are released at once, and a reviewer may still reject them."""
    body = {"prompt": "What credit score is considered high risk for underwriting?",
            "domain": "underwriting", "metadata": {"case": "late rejection"}}
    headers = {"Idempotency-Key": "http-late-reject"}
    olivia, ravi = as_user("olivia"), as_user("ravi")
    made = olivia.post("/ai/complete", json=body, headers=headers).json()
    assert made["status"] == "warned"
    path = f"/review/{made['decision_id']}"
    assert ravi.post(f"{path}/open").status_code == 200
    assert ravi.post(path, json={"decision": "reject"}).status_code == 200
    again = olivia.post("/ai/complete", json=body, headers=headers).json()
    assert again["decision_id"] == made["decision_id"]
    assert again["status"] == "rejected" and made["output"] not in again["output"]


def test_a_corrected_answer_replaces_the_one_that_was_replayed(as_user):
    body = {"prompt": "What credit score is considered high risk for underwriting?",
            "domain": "underwriting", "metadata": {"case": "late correction"}}
    headers = {"Idempotency-Key": "http-late-correct"}
    olivia, ravi = as_user("olivia"), as_user("ravi")
    made = olivia.post("/ai/complete", json=body, headers=headers).json()
    assert made["status"] == "warned"
    path = f"/review/{made['decision_id']}"
    ravi.post(f"{path}/open")
    assert ravi.post(path, json={"decision": "override",
                                 "corrected_output": "Ask a person."}).status_code == 200
    again = olivia.post("/ai/complete", json=body, headers=headers).json()
    assert (again["status"], again["output"]) == ("allowed", "Ask a person.")
    assert again["output"] == olivia.get(f"/decisions/{made['decision_id']}").json()["output"]


@pytest.mark.parametrize("decision", [
    {"decision": "approve"}, {"decision": "override", "corrected_output": "Zebra text again."}])
def test_nothing_is_released_for_an_erased_decision(as_user, decision):
    """Its citations are erased as well, so nobody can check the evidence."""
    olivia, ravi = as_user("olivia"), as_user("ravi")
    held = olivia.post("/ai/complete", json={
        "prompt": GROUNDED, "domain": "underwriting", "risk_level": "high"}).json()
    path = f"/review/{held['decision_id']}"
    ravi.post(f"{path}/open")
    erase_in_app(held["decision_id"])
    r = ravi.post(path, json=decision)
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "content_redacted")
    assert ravi.post(path, json={"decision": "reject"}).status_code == 200
    outcome = olivia.get(f"/decisions/{held['decision_id']}").json()
    assert outcome["output"] is None and outcome["erased"]
