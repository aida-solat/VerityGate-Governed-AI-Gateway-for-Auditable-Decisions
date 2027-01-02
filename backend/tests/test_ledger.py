"""Tenant ledger: integrity and concurrency, on SQLite and PostgreSQL."""
import json
import multiprocessing
import threading
from datetime import datetime, timedelta

import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db import LedgerUnavailable, TenantDecision, TenantEvent, make_engine
from app.evaluation import pipeline
from app.governance import ledger
from app.schemas import Citation, DomainPolicy, GateStatus, ReviewRequest, RiskLevel
from tests.conftest import ACME, BOREALIS, LedgerDb

NO_PROBLEM = lambda *_: None  # noqa: E731


def record(db, principal, i, status=GateStatus.needs_review, **kw):
    citations = [Citation(doc_id="d", snippet="evidence", score=0.5, source="manual",
                          content_hash="h")]
    return ledger.record_decision(db, principal, ledger.NewDecision(**{
        "decision_id": f"d{i}", "status": status, "requested_risk": RiskLevel.low,
        "risk_level": RiskLevel.high, "domain": "underwriting", "provider": "mock",
        "prompt": f"p{i}", "output": "answer", "citations": citations,
        "evaluation": pipeline.evaluate("answer", "evidence", citations, DomainPolicy()),
        "cost_usd": 0.1, "latency_ms": 1.5, "cached": False,
        "provenance": {"policy": {"version": DomainPolicy().version}}, **kw}))


def verify(ledger_db, tenant=ACME, **kw):
    with ledger_db.session(tenant) as db:
        return ledger.verify_chain(db, **kw)


def review(ledger_db, decision_id="d1", action="approve", who="ravi", **kw):
    with ledger_db.session(subject=who) as db:
        principal = ledger_db.principal(who)
        ledger.open_for_review(db, principal, decision_id, lambda *_: True)
        return ledger.record_review(db, principal, decision_id,
                                    ReviewRequest(decision=action, **kw), NO_PROBLEM)


def add(ledger_db, count=1, **kw):
    with ledger_db.session() as db:
        return [record(db, ledger_db.principal(), i, **kw) for i in range(1, count + 1)]


# --- Concurrency -----------------------------------------------------------

def test_threads_cannot_fork_a_chain(ledger_db):
    # v1.2.1: 24 simultaneous appends left 15+ entries sharing a predecessor.
    people = {ACME: ledger_db.principal(), BOREALIS: ledger_db.principal("omar", BOREALIS)}
    barrier, errors = threading.Barrier(24), []

    def work(i):
        tenant = (ACME, BOREALIS)[i % 2]
        with ledger_db.session(tenant, people[tenant].identity.subject) as db:
            barrier.wait()
            try:
                record(db, people[tenant], i)
            except Exception as exc:
                errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(24)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    for tenant in people:
        result = verify(ledger_db, tenant)
        assert result["valid"] and result["entries"] == 12
        assert result["events"] == result["head"]["seq"] == 13  # gap-free, with genesis


def _append_many(url, start, count, ready):
    made = LedgerDb(url, url)
    principal = made.principal()
    with made.session() as db:
        ready.wait()
        for i in range(start, start + count):
            record(db, principal, i)


def test_processes_cannot_fork_a_chain(ledger_db):
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(4)
    workers = [ctx.Process(target=_append_many, args=(ledger_db.url, w * 100, 15, ready))
               for w in range(4)]
    [w.start() for w in workers]
    [w.join(120) for w in workers]
    assert [w.exitcode for w in workers] == [0] * 4
    result = verify(ledger_db)
    assert result["valid"] and result["entries"] == 60


def test_verification_is_consistent_while_writers_append(ledger_db):
    stop, bad = threading.Event(), []

    def check():
        while not stop.is_set():
            result = verify(ledger_db)
            if not result["valid"]:
                bad.append(result)

    checker = threading.Thread(target=check)
    checker.start()
    add(ledger_db, 30)
    stop.set()
    checker.join()
    assert bad == []


def test_tenants_do_not_wait_for_each_other_on_postgres(ledger_db):
    if ledger_db.engine.dialect.name != "postgresql":
        pytest.skip("SQLite has one writer for the whole database")
    with ledger_db.session(BOREALIS, "omar") as held:
        with ledger.ledger_write(held):
            add(ledger_db)  # completes while the other tenant's lock is held
    assert verify(ledger_db)["valid"]


def test_database_refuses_a_fork_even_without_the_lock(ledger_db):
    add(ledger_db)
    with ledger_db.session() as db:
        db.add(TenantEvent(tenant_id=ACME, seq=99, event_type="decision", decision_id="x",
                           created_at="t", envelope="{}", prev_hash="GENESIS", event_hash="h"))
        with pytest.raises(IntegrityError):
            db.commit()


def test_busy_ledger_fails_closed(ledger_db):
    impatient = LedgerDb(ledger_db.url, ledger_db.url)
    impatient.engine = make_engine(ledger_db.url, lock_timeout=0.1)
    principal = ledger_db.principal()
    with ledger_db.session() as holder, ledger.ledger_write(holder):
        with impatient.session() as db, pytest.raises(LedgerUnavailable):
            record(db, principal, 1)
    add(ledger_db)
    assert verify(ledger_db)["entries"] == 1


def test_clock_going_backwards_keeps_the_chain_valid(ledger_db, monkeypatch):
    class Clock(datetime):
        current = datetime(2030, 1, 1, 12)

        @classmethod
        def utcnow(cls):
            return cls.current

    monkeypatch.setattr(ledger, "datetime", Clock)
    add(ledger_db)
    Clock.current -= timedelta(seconds=5)
    with ledger_db.session() as db:
        record(db, ledger_db.principal(), 2)
        events = ledger.list_events(db, after_seq=0)
    times = [e.created_at for e in events]
    assert times == sorted(times) and len(set(times)) == len(times)
    assert verify(ledger_db)["valid"]


# --- Hash coverage ---------------------------------------------------------

COLUMNS = {
    "seq": 1, "requester_issuer": "x", "requester_subject": "x", "domain": "x",
    "requested_risk": "high", "risk_level": "low", "gate_status": "allowed",
    "status": "allowed", "provider": "x", "faithfulness": 1.0, "citation_coverage": 0.123,
    "policy_score": 0.123, "cost_usd": 9.0, "latency_ms": 9.0, "cached": True,
    "created_at": "2020", "reviewer_subject": "mallory", "review_action": "approve",
    "reviewed_at": "2020",
}


def test_every_decision_column_is_listed_below():
    assert set(COLUMNS) == {c.name for c in TenantDecision.__table__.columns} - {
        "tenant_id", "decision_id"}


@pytest.mark.parametrize("field", COLUMNS)
def test_every_decision_column_is_covered(ledger_db, field):
    add(ledger_db, 2)
    ledger_db.tamper(f"UPDATE tenant_decisions SET {field} = :v WHERE decision_id = 'd2'",
                     v=COLUMNS[field])
    result = verify(ledger_db)
    assert not result["valid"] and result["broken_at"] == "d2"
    assert result["reason"] == f"{field} tampered"


@pytest.mark.parametrize("field", ["prompt", "output", "citations", "review_note",
                                   "corrected_output"])
@pytest.mark.parametrize("value", ['"forged"', None])
def test_all_raw_text_is_covered(ledger_db, field, value):
    add(ledger_db)
    review(ledger_db, action="override", corrected_output="Better answer.", note="why")
    assert verify(ledger_db)["valid"]
    ledger_db.tamper(f"UPDATE decision_content SET {field} = :v", v=value)
    assert verify(ledger_db)["reason"] == f"{field} tampered"


@pytest.mark.parametrize("field,value", [
    ("envelope", "{}"), ("event_type", "review"), ("decision_id", "x"),
    ("created_at", "2020"), ("event_hash", "h"), ("prev_hash", "h"),
])
def test_every_event_column_is_covered(ledger_db, field, value):
    add(ledger_db, 3)
    ledger_db.tamper(f"UPDATE tenant_events SET {field} = :v WHERE seq = 3 "
                     f"AND tenant_id = '{ACME}'", v=value)
    assert not verify(ledger_db)["valid"]


@pytest.mark.parametrize("path", [
    ("actor", "subject"), ("actor", "roles"), ("body", "policy"), ("body", "evaluation"),
    ("body", "citations"), ("body", "decision"), ("tenant",),
])
def test_editing_inside_an_envelope_is_detected(ledger_db, path):
    add(ledger_db)
    with ledger_db.session() as db:
        envelope = json.loads(ledger.list_events(db, decision_id="d1")[0].envelope)
    target = envelope
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = "forged"
    ledger_db.tamper("UPDATE tenant_events SET envelope = :e WHERE decision_id = 'd1'",
                     e=ledger.canonical_json(envelope))
    assert verify(ledger_db)["reason"] == "event tampered"


@pytest.mark.parametrize("sql,reason", [
    (f"DELETE FROM tenant_events WHERE seq = 3 AND tenant_id = '{ACME}'",
     "event missing or reordered"),
    (f"UPDATE tenant_events SET seq = seq + 10 WHERE seq = 4 AND tenant_id = '{ACME}'",
     "event missing or reordered"),
    ("DELETE FROM tenant_decisions WHERE decision_id = 'd2'", "decision record missing"),
    ("DELETE FROM decision_content WHERE decision_id = 'd2'", "content missing"),
])
def test_deleted_and_reordered_rows_are_detected(ledger_db, sql, reason):
    add(ledger_db, 3)
    ledger_db.tamper(sql)
    assert reason in [i["reason"] for i in verify(ledger_db)["issues"]]


def test_truncation_needs_an_external_receipt(ledger_db):
    # The documented limit: dropping the newest events leaves a valid shorter chain.
    _, newest = add(ledger_db, 2)
    receipt = (newest.seq, newest.event_hash)
    assert verify(ledger_db, checkpoint=receipt)["checkpoint_found"]
    for table in ("decision_content", "tenant_decisions", "tenant_events"):
        ledger_db.tamper(f"DELETE FROM {table} WHERE decision_id = 'd2'")
    assert verify(ledger_db)["valid"]
    assert verify(ledger_db, checkpoint=receipt)["reason"] == "checkpoint not found"


def test_events_hold_no_raw_text(ledger_db):
    with ledger_db.session() as db:
        event = record(db, ledger_db.principal(), 1, prompt="SECRET-PROMPT",
                       output="SECRET-OUTPUT")
        assert "SECRET" not in event.envelope and '"snippet"' not in event.envelope
        body = json.loads(event.envelope)["body"]
    assert body["citations"][0]["source"] == "manual"
    assert body["policy"]["version"] == DomainPolicy().version


# --- Reviews ---------------------------------------------------------------

def test_review_is_a_separate_event(ledger_db):
    original, = add(ledger_db)
    entry = review(ledger_db)
    assert (entry.status, entry.gate_status) == (GateStatus.allowed, GateStatus.needs_review)
    with ledger_db.session() as db:
        events = ledger.list_events(db, decision_id="d1")
    assert [e.event_type for e in events] == ["decision", "review_access", "review"]
    assert events[0].event_hash == original.event_hash
    final = json.loads(events[2].envelope)
    assert final["body"]["decision_event_hash"] == original.event_hash
    assert final["actor"]["subject"] == "ravi" and final["actor"]["roles"] == ["reviewer"]
    assert verify(ledger_db)["valid"]


def test_simultaneous_reviews_have_one_winner(ledger_db):
    # v1.2.1: both reviewers got 200 and the first outcome vanished.
    add(ledger_db)
    ravi = ledger_db.principal("ravi")
    with ledger_db.session(subject="ravi") as db:
        ledger.open_for_review(db, ravi, "d1", lambda *_: True)
    barrier, results = threading.Barrier(8), []

    def work(i):
        with ledger_db.session(subject="ravi") as db:
            db.get(TenantDecision, (ACME, "d1"))  # everyone has seen it as pending
            barrier.wait()
            action = "approve" if i % 2 else "reject"
            try:
                ledger.record_review(db, ravi, "d1", ReviewRequest(decision=action), NO_PROBLEM)
                results.append(action)
            except ledger.ReviewConflict as exc:
                results.append(exc.reason)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results).count("not_awaiting_review") == 7
    winner, = set(results) - {"not_awaiting_review"}
    with ledger_db.session() as db:
        assert ledger.get_entry(db, "d1").review_action == winner
        assert len(ledger.list_events(db, event_type="review")) == 1
    assert verify(ledger_db)["valid"]


def test_a_second_review_event_is_illegal_even_with_valid_hashes(ledger_db):
    add(ledger_db)
    review(ledger_db, action="reject")
    with ledger_db.session() as db:
        event = ledger.list_events(db, event_type="review")[0]
        ledger.record_event(db, ledger_db.principal("ravi"), "review",
                            json.loads(event.envelope)["body"], "d1")
    assert "illegal review" in [i["reason"] for i in verify(ledger_db)["issues"]]


# --- Redaction -------------------------------------------------------------

def test_redaction_erases_text_and_keeps_the_chain_valid(ledger_db):
    add(ledger_db)
    owner = LedgerDb(ledger_db.owner_url, ledger_db.owner_url)
    with owner.session() as db:
        ledger.redact_content(db, "d1", "erasure request")
        content = ledger.get_content(db, "d1")
        assert (content.prompt, content.output, content.citations) == (None, None, None)
    assert verify(ledger_db)["valid"]
    with pytest.raises(ledger.ReviewConflict, match="content_redacted"):
        review(ledger_db)


@pytest.mark.parametrize("note", [None, "Nothing left to approve."])
def test_a_review_after_an_erasure_is_no_tampering(ledger_db, note):
    """The reviewer opened the text, then it was erased, then they rejected it.
    Their note was reported as tampering until 1.3.0-dev."""
    add(ledger_db)
    ravi = ledger_db.principal("ravi")
    with ledger_db.session(subject="ravi") as db:
        ledger.open_for_review(db, ravi, "d1", lambda *_: True)
        db.rollback()
        with LedgerDb(ledger_db.owner_url, ledger_db.owner_url).session() as owner:
            ledger.redact_content(owner, "d1", "erasure request")
        ledger.record_review(db, ravi, "d1", ReviewRequest(decision="reject", note=note),
                             lambda *_: None)
    assert verify(ledger_db)["valid"]
    ledger_db.tamper("UPDATE decision_content SET review_note = 'forged'")
    assert verify(ledger_db)["reason"] == "review_note tampered"
    ledger_db.tamper("UPDATE decision_content SET review_note = NULL, output = 'back again'")
    assert not verify(ledger_db)["valid"]


def test_the_api_role_cannot_rewrite_history(ledger_db):
    if ledger_db.engine.dialect.name != "postgresql":
        pytest.skip("SQLite has no roles")
    from sqlalchemy import text
    add(ledger_db)
    for sql in ("UPDATE tenant_events SET envelope = '{}'", "DELETE FROM tenant_events",
                "UPDATE tenant_decisions SET gate_status = 'allowed'",
                "DELETE FROM tenant_decisions", "UPDATE decision_content SET output = 'x'",
                "DELETE FROM decision_content", "TRUNCATE tenant_events CASCADE",
                "UPDATE tenants SET config = '{}'", "SELECT * FROM decisions",
                "SELECT * FROM ledger_events"):
        with ledger_db.session() as db, pytest.raises(DBAPIError, match="permission denied"):
            db.execute(text(sql))
