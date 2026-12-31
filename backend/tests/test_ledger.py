"""Ledger integrity, concurrency and compatibility, on SQLite and PostgreSQL."""
import json
import multiprocessing
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.hashing import chain_hash, stable_hash
from app.db import DecisionRecord, LedgerEvent, LedgerUnavailable, init_db, make_engine
from app.evaluation import pipeline
from app.governance import ledger
from app.schemas import Citation, DomainPolicy, GateStatus, ReviewRequest, RiskLevel

FIXTURE = Path(__file__).parent / "fixtures" / "ledger_v1_2_1.json"


def record(db, i, status=GateStatus.needs_review, **kw):
    citations = [Citation(doc_id="d", snippet="evidence", score=0.5, source="manual")]
    return ledger.record_decision(db, **{
        "decision_id": f"d{i}", "status": status, "risk_level": RiskLevel.high,
        "provider": "mock", "domain": None, "prompt": f"p{i}", "output": "answer",
        "evidence": "[d] evidence", "citations": citations,
        "evaluation": pipeline.evaluate("answer", "evidence", citations, DomainPolicy()),
        "cost_usd": 0.1, "latency_ms": 1.5, "cached": False,
        "provenance": {"policy": {"version": DomainPolicy().version}}, **kw})


def verify(sessions, **kw):
    with sessions() as db:
        return ledger.verify_chain(db, **kw)


def approve(who="alice"):
    return ReviewRequest(decision="approve", reviewer=who, note="ok")


# --- Concurrency -----------------------------------------------------------

def test_threads_cannot_fork_the_chain(ledger_sessions):
    # v1.2.1: 24 simultaneous appends left 15+ entries sharing a predecessor.
    n, barrier, errors = 24, threading.Barrier(24), []

    def work(i):
        with ledger_sessions() as db:
            barrier.wait()
            try:
                record(db, i)
            except Exception as exc:
                errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    result = verify(ledger_sessions)
    assert errors == []
    assert result["valid"] and result["entries"] == result["events"] == n


def _append_many(url, start, count, ready):
    engine = make_engine(url, 60)
    with Session(engine, autoflush=False, expire_on_commit=False) as db:
        ready.wait()
        for i in range(start, start + count):
            record(db, i)
    engine.dispose()


def test_processes_cannot_fork_the_chain(ledger_engine, ledger_sessions):
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(4)
    url = ledger_engine.url.render_as_string(hide_password=False)
    workers = [ctx.Process(target=_append_many, args=(url, w * 100, 15, ready)) for w in range(4)]
    [w.start() for w in workers]
    [w.join(120) for w in workers]
    assert [w.exitcode for w in workers] == [0] * 4
    result = verify(ledger_sessions)
    assert result["valid"] and result["events"] == 60


def test_verification_is_consistent_while_writers_append(ledger_sessions):
    stop, bad = threading.Event(), []

    def check():
        while not stop.is_set():
            result = verify(ledger_sessions)
            if not result["valid"]:
                bad.append(result)

    checker = threading.Thread(target=check)
    checker.start()
    with ledger_sessions() as db:
        for i in range(40):
            record(db, i)
    stop.set()
    checker.join()
    assert bad == []


def test_replicas_can_initialise_together(ledger_engine):
    errors, barrier = [], threading.Barrier(6)

    def work():
        barrier.wait()
        try:
            init_db(ledger_engine)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []


def test_database_refuses_a_fork_even_without_the_lock(ledger_sessions):
    with ledger_sessions() as db:
        record(db, 1)
        db.add(LedgerEvent(seq=99, event_type="decision", decision_id="x", created_at="t",
                           payload="{}", prev_hash="GENESIS", event_hash="h"))
        with pytest.raises(IntegrityError):
            db.commit()


def test_busy_ledger_fails_closed(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/busy.db", lock_timeout=0.1)
    init_db(engine)
    with engine.connect().execution_options(vg_ledger_write=True) as holder, holder.begin():
        with Session(engine, autoflush=False) as db, pytest.raises(LedgerUnavailable):
            record(db, 1)
    with Session(engine, autoflush=False) as db:
        record(db, 1)
        assert ledger.verify_chain(db)["entries"] == 1


def test_clock_going_backwards_keeps_the_chain_valid(ledger_sessions, monkeypatch):
    class Clock(datetime):
        current = datetime(2027, 1, 1, 12)

        @classmethod
        def utcnow(cls):
            return cls.current

    monkeypatch.setattr(ledger, "datetime", Clock)
    with ledger_sessions() as db:
        record(db, 1)
        Clock.current -= timedelta(seconds=5)
        record(db, 2)
        record(db, 3)
        assert [e.decision_id for e in ledger.list_entries(db)] == ["d3", "d2", "d1"]
    assert verify(ledger_sessions)["valid"]


# --- Hash coverage ---------------------------------------------------------

@pytest.mark.parametrize("field,value", [
    ("output", "forged"), ("prompt", "forged"), ("evidence", "forged"),
    ("provider", "forged"), ("domain", "forged"), ("risk_level", "low"),
    ("gate_status", "allowed"), ("status", "allowed"), ("prev_hash", "forged"),
    ("faithfulness", 1.0), ("citation_coverage", 0.123), ("policy_score", 0.123),
    ("cost_usd", 9.0), ("latency_ms", 9.0), ("cached", True),
    ("evidence_hash", "forged"), ("decision_hash", "forged"),
    ("reviewer", "mallory"), ("review_decision", "approve"), ("review_note", "forged"),
    ("created_at", datetime(2020, 1, 1)), ("reviewed_at", datetime(2020, 1, 1)),
])
def test_every_decision_column_is_covered(ledger_sessions, field, value):
    with ledger_sessions() as db:
        record(db, 1)
        record(db, 2)
        db.execute(update(DecisionRecord).where(DecisionRecord.decision_id == "d2")
                   .values({field: value}))
        db.commit()
    result = verify(ledger_sessions)
    assert not result["valid"] and result["broken_at"] == "d2", result


def test_parametrization_covers_every_column():
    marks = test_every_decision_column_is_covered.pytestmark[0].args[1]
    columns = {c.name for c in DecisionRecord.__table__.columns}
    assert columns - {m[0] for m in marks} == {"decision_id", "input_hash", "output_hash"}


@pytest.mark.parametrize("field,value", [
    ("payload", "{}"), ("event_type", "review"), ("decision_id", "x"),
    ("created_at", "2020"), ("event_hash", "h"), ("prev_hash", "h"),
])
def test_every_event_column_is_covered(ledger_sessions, field, value):
    with ledger_sessions() as db:
        [record(db, i) for i in range(3)]
        db.execute(update(LedgerEvent).where(LedgerEvent.seq == 2).values({field: value}))
        db.commit()
    result = verify(ledger_sessions)
    assert not result["valid"] and not result["event_log_valid"]


@pytest.mark.parametrize("table,column,value,reason", [
    ("ledger_events", "seq", 2, "event missing or reordered"),
    ("decisions", "decision_id", "'d1'", "chain broken"),
    ("decisions", "decision_id", "'d2'", "decision record missing"),
])
def test_deleted_rows_are_detected(ledger_sessions, table, column, value, reason):
    with ledger_sessions() as db:
        [record(db, i) for i in range(3)]
        db.execute(text(f"DELETE FROM {table} WHERE {column} = {value}"))
        db.commit()
    result = verify(ledger_sessions)
    assert reason in [i["reason"] for i in result["issues"]]


def test_truncation_needs_an_external_checkpoint(ledger_sessions):
    # The documented limit: dropping the newest events leaves a valid shorter log.
    with ledger_sessions() as db:
        record(db, 1)
        _, newest = record(db, 2)
        receipt = (newest.seq, newest.event_hash)
        assert ledger.verify_chain(db, checkpoint=receipt)["checkpoint_found"]
        db.execute(text("DELETE FROM ledger_events WHERE seq = 2"))
        db.execute(text("DELETE FROM decisions WHERE decision_id = 'd2'"))
        db.commit()
    assert verify(ledger_sessions)["valid"]
    result = verify(ledger_sessions, checkpoint=receipt)
    assert not result["valid"] and result["reason"] == "checkpoint not found"


def test_provenance_is_preserved(ledger_sessions):
    with ledger_sessions() as db:
        record(db, 1)
        p = ledger.get_entry(db, "d1").provenance
    assert p["citations"][0]["source"] == "manual"
    assert p["policy"]["version"] == DomainPolicy().version
    assert p["evaluation"]["failed_checks"] and p["evaluation"]["judge"] == "heuristic"
    assert p["decision"]["gate_status"] == "needs_review"


# --- Reviews ---------------------------------------------------------------

def test_review_is_a_separate_event(ledger_sessions):
    with ledger_sessions() as db:
        _, original = record(db, 1)
        entry = ledger.record_review(db, "d1", approve())
        assert (entry.status, entry.gate_status) == (GateStatus.allowed, GateStatus.needs_review)
        first, second = ledger.list_events(db, decision_id="d1")
    assert (first.event_type, second.event_type) == ("decision", "review")
    assert first.event_hash == original.event_hash  # untouched by the review
    assert second.payload["decision_event_hash"] == original.event_hash
    assert second.payload["reviewer_identity"] == "self-reported"
    assert verify(ledger_sessions)["valid"]


def test_simultaneous_reviews_have_one_winner(ledger_sessions):
    # v1.2.1: both reviewers got 200 and the first outcome vanished.
    with ledger_sessions() as db:
        record(db, 1)
    barrier, results = threading.Barrier(8), []

    def work(i):
        with ledger_sessions() as db:
            db.get(DecisionRecord, "d1")  # everyone has seen it as pending
            barrier.wait()
            decision = "approve" if i % 2 else "reject"
            try:
                ledger.record_review(db, "d1", ReviewRequest(decision=decision, reviewer=f"r{i}"))
                results.append(f"r{i}")
            except ledger.ReviewConflict:
                results.append(None)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    winner, = [r for r in results if r]
    with ledger_sessions() as db:
        assert len(results) == 8 and ledger.get_entry(db, "d1").reviewer == winner
        assert len(ledger.list_events(db, event_type="review")) == 1
    assert verify(ledger_sessions)["valid"]


def test_tampering_with_a_recorded_review_is_detected(ledger_sessions):
    with ledger_sessions() as db:
        record(db, 1)
        ledger.record_review(db, "d1", approve())
        db.execute(text("UPDATE decisions SET reviewer = 'mallory'"))
        db.commit()
    assert verify(ledger_sessions)["reason"] == "review state tampered"


# --- Compatibility with ledgers written by v1.2.1 --------------------------

def verify_like_v1_2_1(db):
    """The v1.2.1 algorithm, kept verbatim in substance as a rollback check."""
    prev = None
    for r in db.execute(select(DecisionRecord).order_by(DecisionRecord.created_at)).scalars():
        if stable_hash(r.output) != r.output_hash:
            return False
        if stable_hash({"prompt": r.prompt, "risk": r.risk_level,
                        "domain": r.domain}) != r.input_hash:
            return False
        if r.prev_hash != prev or r.decision_hash != chain_hash(
                prev, r.input_hash, r.evidence_hash, r.output_hash, r.gate_status):
            return False
        prev = r.decision_hash
    return True


def dump(engine):
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(
            select(DecisionRecord.__table__).order_by(DecisionRecord.created_at))]


@pytest.fixture
def legacy(ledger_engine, ledger_sessions):
    """A database as v1.2.1 left it: one table, no events."""
    with ledger_engine.begin() as conn:
        LedgerEvent.__table__.drop(conn)
        rows = json.loads(FIXTURE.read_text())
        for r in rows:
            for k in ("created_at", "reviewed_at"):
                r[k] = datetime.fromisoformat(r[k]) if r[k] else None
        conn.execute(DecisionRecord.__table__.insert(), rows)
    before = dump(ledger_engine)
    init_db(ledger_engine)
    assert inspect(ledger_engine).has_table("ledger_events")
    assert dump(ledger_engine) == before
    return ledger_sessions


def pending_id(rows=None):
    rows = rows or json.loads(FIXTURE.read_text())
    return next(r["decision_id"] for r in rows if r["status"] == "needs_review")


def test_legacy_ledger_verifies_without_being_changed(legacy, ledger_engine):
    before = dump(ledger_engine)
    result = verify(legacy)
    assert result["valid"] and result["entries"] == result["legacy_entries"] == 5
    assert result["events"] == 0 and not result["legacy_anchored"]  # reading writes nothing
    with legacy() as db:
        assert ledger.list_entries(db)[0].provenance is None
    assert dump(ledger_engine) == before


def test_first_append_anchors_legacy_rows_and_rewrites_none(legacy, ledger_engine):
    before = dump(ledger_engine)
    with legacy() as db:
        rec, event = record(db, "new")
        assert rec.prev_hash == before[-1][DecisionRecord.__table__.columns.keys()
                                           .index("decision_hash")]
        anchor = ledger.list_events(db, event_type="legacy_anchor")[0]
        assert (anchor.seq, event.seq) == (1, 2)
        assert anchor.payload["entries"] == 5 and anchor.payload["chain_valid_when_anchored"]
        assert verify_like_v1_2_1(db)
    assert dump(ledger_engine)[:-1] == before
    result = verify(legacy)
    assert result["valid"] and result["legacy_entries"] == 5 and result["legacy_anchored"]


@pytest.mark.parametrize("change", [
    "UPDATE decisions SET faithfulness = 0.99 WHERE decision_id = :id",
    "UPDATE decisions SET evidence = 'forged' WHERE decision_id = :id",
    "UPDATE decisions SET reviewer = 'mallory' WHERE reviewer IS NOT NULL AND :id = :id",
])
def test_anchor_covers_legacy_fields_the_old_chain_did_not(legacy, change):
    with legacy() as db:
        record(db, "new")
        db.execute(text(change), {"id": pending_id()})
        db.commit()
    assert verify(legacy)["reason"] == "legacy records tampered"


def test_legacy_decision_can_still_be_reviewed(legacy):
    with legacy() as db:
        entry = ledger.record_review(db, pending_id(), approve())
        assert entry.status == GateStatus.allowed
        with pytest.raises(ledger.ReviewConflict):
            ledger.record_review(db, pending_id(), approve("bob"))
        assert verify_like_v1_2_1(db)
    assert verify(legacy)["valid"]


def test_damaged_legacy_ledger_stays_reported_and_is_not_repaired(legacy, ledger_engine):
    with legacy() as db:
        db.execute(text("UPDATE decisions SET output = 'forged' WHERE decision_id = :id"),
                   {"id": pending_id()})
        db.commit()
        record(db, "new")
        anchor = ledger.list_events(db, event_type="legacy_anchor")[0]
    assert anchor.payload["chain_valid_when_anchored"] is False
    result = verify(legacy)
    assert result["reason"] == "output tampered" and result["broken_at"] == pending_id()
    assert not result["decision_chain_valid"] and result["event_log_valid"]


def test_row_added_behind_the_event_log_is_reported(legacy):
    # For example a v1.2.1 process still writing to an upgraded database.
    with legacy() as db:
        rec, _ = record(db, "new")
        values = {c.name: getattr(rec, c.name) for c in DecisionRecord.__table__.columns}
        values.update(decision_id="stray", prev_hash=rec.decision_hash,
                      created_at=rec.created_at + timedelta(seconds=1))
        values["decision_hash"] = chain_hash(rec.decision_hash, rec.input_hash,
                                             rec.evidence_hash, rec.output_hash, rec.gate_status)
        db.execute(DecisionRecord.__table__.insert(), values)
        db.commit()
    result = verify(legacy)
    assert (result["reason"], result["broken_at"]) == ("decision has no ledger event", "stray")
