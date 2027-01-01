"""Ownership of idempotency claims: a worker that outlives its lease is fenced off.

No test waits for a lease. It is expired in the database at the exact point
where the race would happen. Basic retries are covered in test_resilience.py.
"""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import demo_data, migrate
from app.db import DecisionContent, IdempotencyKey, TenantEvent, make_engine
from app.demo_data import ACME
from app.governance import ledger
from app.idempotency import Claim, IdempotencyConflict
from app.rag.store import ReferenceStore
from app.schemas import CompletionRequest
from app.security.demo_issuer import ISSUER
from app.service import CompletionFailed
from tests.conftest import GROUNDED, LedgerDb, ScriptedProvider

ANSWER = ("Applicants with a credit score below 620 are classified as high risk and must be "
          "escalated to a senior underwriter.")
KEY = "one-logical-request"
LEASE = 60


def request(**kw):
    return CompletionRequest(prompt=kw.pop("prompt", GROUNDED), domain="underwriting", **kw)


def expire_lease(ledger_db):
    ledger_db.tamper("UPDATE idempotency_keys SET expires_at = '2000-01-01 00:00:00.000000'")


def claim_row(ledger_db):
    """The stored claim as plain values, or None."""
    with ledger_db.session() as db:
        rows = db.query(IdempotencyKey).all()
        assert len(rows) <= 1
        return {c.name: getattr(rows[0], c.name) for c in IdempotencyKey.__table__.columns} \
            if rows else None


def decisions(ledger_db):
    with ledger_db.session() as db:
        assert ledger.verify_chain(db)["valid"]
        return [e.decision_id for e in ledger.list_entries(db)]


def events(ledger_db, kind):
    with ledger_db.session() as db:
        return [e for e in db.query(TenantEvent).all() if e.event_type == kind]


def complete(gateway, ledger_db, **kw):
    with ledger_db.session() as db:
        return asyncio.run(gateway.complete(request(**kw), ledger_db.principal(), db, KEY))


def overtaken(ledger_db, then, outcome=ANSWER):
    """Worker A's model call. While it runs, A's lease ends and B takes the key."""
    async def step():
        expire_lease(ledger_db)
        await asyncio.to_thread(then)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome
    return step


# --- A worker that finishes late ------------------------------------------

@pytest.mark.parametrize("b_is", ["still running", "finished", "gone"])
def test_stale_worker_cannot_complete(ledger_db, make_gateway, b_is):
    b = {}

    def worker_b():
        if b_is == "finished":
            other = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
            b["decision"] = complete(other, ledger_db)[0].decision_id
        else:
            b["claim"] = Claim(ledger_db.principal(), KEY, request(), LEASE)
            with ledger_db.session() as db:
                assert b["claim"].begin(db) is None
                if b_is == "gone":
                    b["claim"].abandon(db)
        b["row"] = claim_row(ledger_db)

    gateway = make_gateway(ScriptedProvider("openai", overtaken(ledger_db, worker_b)),
                           cache_enabled=False)
    with pytest.raises(ledger.ReleaseBlocked) as stale:
        complete(gateway, ledger_db)
    assert stale.value.reason == "idempotency_claim_lost"

    # B's claim is exactly as B left it, and A left no decision or text behind.
    assert claim_row(ledger_db) == b["row"]
    assert decisions(ledger_db) == ([b["decision"]] if b_is == "finished" else [])
    with ledger_db.session() as db:
        assert db.query(DecisionContent).count() == (b_is == "finished")
    # A's work was paid for, so the ledger says that it was discarded.
    assert len(events(ledger_db, "release_blocked")) == 1

    if b_is == "finished":
        again, replayed = complete(gateway, ledger_db)
        assert (again.decision_id, replayed) == (b["decision"], True)
    elif b_is == "still running":
        with pytest.raises(IdempotencyConflict, match="in_progress"):
            complete(gateway, ledger_db)


def test_stale_worker_cannot_abandon(ledger_db, make_gateway):
    """A's model call fails after B took over. A must not free B's key."""
    b = {}

    def worker_b():
        with ledger_db.session() as db:
            assert Claim(ledger_db.principal(), KEY, request(), LEASE).begin(db) is None
        b["row"] = claim_row(ledger_db)

    gateway = make_gateway(ScriptedProvider(
        "openai", overtaken(ledger_db, worker_b, ConnectionError("down"))),
        cache_enabled=False, provider_max_attempts=1)
    with pytest.raises(CompletionFailed):
        complete(gateway, ledger_db)
    assert claim_row(ledger_db) == b["row"]
    with pytest.raises(IdempotencyConflict, match="in_progress"):
        complete(gateway, ledger_db)


def test_a_late_worker_that_nobody_replaced_still_completes(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", overtaken(ledger_db, lambda: None)),
                           cache_enabled=False)
    first, _ = complete(gateway, ledger_db)
    again, replayed = complete(gateway, ledger_db)
    assert replayed and again.decision_id == first.decision_id
    assert decisions(ledger_db) == [first.decision_id]


def test_a_claim_that_was_not_acquired_owns_nothing(ledger_db):
    who = ledger_db.principal()
    with ledger_db.session() as db:
        assert Claim(who, KEY, request(), LEASE).begin(db) is None
        # Like a claim made before owners were recorded.
        ledger_db.tamper("UPDATE idempotency_keys SET owner = NULL")
        before = claim_row(ledger_db)
        refused = Claim(who, KEY, request(), LEASE)
        with pytest.raises(IdempotencyConflict, match="in_progress"):
            refused.begin(db)
        refused.abandon(db)
        with pytest.raises(IdempotencyConflict, match="claim_lost"):
            refused.finish(db, "forged")
        db.rollback()
    assert claim_row(ledger_db) == before


# --- Acquisition -----------------------------------------------------------

@pytest.mark.parametrize("state", ["new", "expired"])
def test_one_of_many_simultaneous_claims_wins(ledger_db, state):
    who, workers = ledger_db.principal(), 8
    if state == "expired":
        with ledger_db.session() as db:
            Claim(who, KEY, request(), LEASE).begin(db)
        expire_lease(ledger_db)
    start = threading.Barrier(workers)

    def acquire(_):
        with ledger_db.session() as db:
            start.wait()
            try:
                return Claim(who, KEY, request(), LEASE).begin(db)
            except IdempotencyConflict as exc:
                return exc.reason

    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(acquire, range(workers)))
    assert results.count(None) == 1 and results.count("in_progress") == workers - 1


def test_every_acquisition_has_its_own_owner(ledger_db):
    owners = set()
    claim = Claim(ledger_db.principal(), KEY, request(), LEASE)
    with ledger_db.session() as db:
        for _ in range(3):
            assert claim.begin(db) is None
            owners.add(claim_row(ledger_db)["owner"])
            expire_lease(ledger_db)
    assert len(owners) == 3 and None not in owners


def test_takeover_during_the_commit_waits_and_then_replays(ledger_db, make_gateway):
    """A's lease ends while A is committing. B has to wait for that commit, and
    then gets A's decision instead of a second one."""
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    who, b = ledger_db.principal(), {}

    def acquire():
        with ledger_db.session() as db:
            b["result"] = Claim(who, KEY, request(), LEASE).begin(db)

    thread = threading.Thread(target=acquire)
    original = Claim.finish

    def finish(self, db, decision_id):
        # Inside A's transaction, which holds the writer lock.
        db.query(IdempotencyKey).one().expires_at = datetime(2000, 1, 1)
        db.flush()
        thread.start()
        thread.join(0.5)
        b["waited"] = thread.is_alive()
        original(self, db, decision_id)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(Claim, "finish", finish)
        made, _ = complete(gateway, ledger_db)
    thread.join(20)
    assert b == {"waited": True, "result": made.decision_id}
    assert decisions(ledger_db) == [made.decision_id]


def test_constant_takeovers_still_make_one_decision(ledger_db, make_gateway):
    """Leases that end at once, so that every worker steals the key from the
    others. Whoever acquired it last decides; everyone else is turned away."""
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False,
                           max_concurrent_completions=8)
    who, workers = ledger_db.principal(), 6
    start = threading.Barrier(workers)

    def work(_):
        with ledger_db.session() as db:
            start.wait()
            try:
                return asyncio.run(gateway.complete(request(), who, db, KEY))[0].decision_id
            except ledger.ReleaseBlocked as exc:
                assert exc.reason == "idempotency_claim_lost"
                return None

    original = Claim.__init__
    with pytest.MonkeyPatch.context() as m:
        m.setattr(Claim, "__init__", lambda self, p, k, r, lease: original(self, p, k, r, 0))
        with ThreadPoolExecutor(workers) as pool:
            results = list(pool.map(work, range(workers)))
    made = decisions(ledger_db)
    assert len(made) == 1 and set(results) - {None} == set(made)


# --- Crashes and rollbacks -------------------------------------------------

def test_key_of_a_dead_worker_is_recovered(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    dead = Claim(ledger_db.principal(), KEY, request(), LEASE)
    with ledger_db.session() as db:
        dead.begin(db)
    with pytest.raises(IdempotencyConflict, match="in_progress"):
        complete(gateway, ledger_db)
    expire_lease(ledger_db)
    made, replayed = complete(gateway, ledger_db)
    assert not replayed and decisions(ledger_db) == [made.decision_id]
    # Not so dead after all, it changes nothing.
    with ledger_db.session() as db:
        dead.abandon(db)
        with pytest.raises(IdempotencyConflict, match="claim_lost"):
            dead.finish(db, "forged")
        db.rollback()
    assert complete(gateway, ledger_db)[0].decision_id == made.decision_id


def test_failed_ownership_check_rolls_the_decision_back(ledger_db, make_gateway):
    """`finish` guards the transaction by itself, even without the check that
    records the discarded answer."""
    def worker_b():
        with ledger_db.session() as db:
            Claim(ledger_db.principal(), KEY, request(), LEASE).begin(db)

    gateway = make_gateway(ScriptedProvider("openai", overtaken(ledger_db, worker_b)),
                           cache_enabled=False)
    def stored():
        with ledger_db.session() as db:
            return db.query(TenantEvent).count(), db.query(DecisionContent).count()

    before = stored()
    with pytest.MonkeyPatch.context() as m:
        m.setattr(Claim, "is_held", lambda self, db: True)
        with pytest.raises(IdempotencyConflict, match="claim_lost"):
            complete(gateway, ledger_db)
    assert decisions(ledger_db) == [] and stored() == before
    row = claim_row(ledger_db)
    assert row["decision_id"] is None and row["owner"]


def test_rollback_after_finish_leaves_the_key_open(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    original = Claim.finish

    def finish_then_fail(self, db, decision_id):
        original(self, db, decision_id)
        db.flush()
        raise RuntimeError("crash between finish and commit")

    with pytest.MonkeyPatch.context() as m:
        m.setattr(Claim, "finish", finish_then_fail)
        with pytest.raises(RuntimeError):
            complete(gateway, ledger_db)
    assert decisions(ledger_db) == [] and claim_row(ledger_db) is None
    assert complete(gateway, ledger_db)[1] is False


def test_stale_worker_over_http_gets_a_conflict(as_user, monkeypatch):
    monkeypatch.setattr(Claim, "is_held", lambda self, db: False)
    r = as_user("olivia").post("/ai/complete", json={"prompt": "Overtaken over HTTP"},
                               headers={"Idempotency-Key": "http-overtaken"})
    detail = r.json()["detail"]
    assert (r.status_code, detail["error"]) == (409, "idempotency_claim_lost")
    assert "same key" in detail["message"] and "output" not in r.text


# --- Same key, other request -----------------------------------------------

def test_other_payload_is_refused_while_held_and_after(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    with ledger_db.session() as db:
        claim = Claim(ledger_db.principal(), KEY, request(), LEASE)
        claim.begin(db)
        before = claim_row(ledger_db)
        with pytest.raises(IdempotencyConflict, match="key_reused"):
            complete(gateway, ledger_db, prompt="Another question")
        assert claim_row(ledger_db) == before
        claim.abandon(db)
    made, _ = complete(gateway, ledger_db)
    with pytest.raises(IdempotencyConflict, match="key_reused"):
        complete(gateway, ledger_db, prompt="Another question")
    assert claim_row(ledger_db)["decision_id"] == made.decision_id


# --- Migration -------------------------------------------------------------

@pytest.fixture(params=["sqlite", "postgres"])
def at_0003(request, tmp_path, monkeypatch):
    """A seeded database as it was before owners were recorded."""
    if request.param == "sqlite":
        owner_url = url = f"sqlite:///{tmp_path}/old.db"
    else:
        owner_url, url = request.getfixturevalue("empty_postgres")
    engine = make_engine(owner_url)
    latest = migrate.command.upgrade
    with monkeypatch.context() as m:
        m.setattr(migrate.command, "upgrade", lambda config, _: latest(config, "0003"))
        migrate.upgrade(engine)
    with Session(engine, autoflush=False) as db:
        demo_data.seed(db, ReferenceStore(), ISSUER)
    engine.dispose()
    made = LedgerDb(url, owner_url)
    yield made
    made.engine.dispose()
    made.owner.dispose()


def test_migration_keeps_ledgers_and_keys(at_0003, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    with at_0003.session() as db:
        made, _ = asyncio.run(gateway.complete(request(), at_0003.principal(), db))
    claim = Claim(at_0003.principal(), KEY, request(), LEASE)
    at_0003.tamper(
        "INSERT INTO idempotency_keys (tenant_id, subject_hash, key_hash, fingerprint, "
        "decision_id, expires_at) VALUES (:t, :s, :k, :f, :d, '2999-01-01 00:00:00.000000')",
        t=ACME, s=claim._identity[1], k=claim._identity[2], f=claim._fingerprint,
        d=made.decision_id)
    assert not migrate.schema_is_current(at_0003.owner)

    def dump():
        with at_0003.owner.connect() as conn:
            return [[tuple(r) for r in conn.execute(text(f"SELECT {columns} FROM {table}"))]
                    for table, columns in (
                        ("tenant_events", "*"), ("tenant_decisions", "*"),
                        ("decision_content", "*"),
                        ("idempotency_keys", "tenant_id, subject_hash, key_hash, fingerprint, "
                                             "decision_id, expires_at"))]

    before = dump()
    migrate.upgrade(at_0003.owner)
    migrate.upgrade(at_0003.owner)  # rerunning is safe
    assert dump() == before and all(before)
    assert migrate.schema_is_current(at_0003.owner)
    assert decisions(at_0003) == [made.decision_id]
    # A key completed before the upgrade still replays.
    again, replayed = complete(gateway, at_0003)
    assert replayed and again.receipt == made.receipt


def test_claims_open_during_the_upgrade_expire_and_are_recovered(at_0003, make_gateway):
    """They have no owner, so nobody can finish them. The lease frees the key."""
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    claim = Claim(at_0003.principal(), KEY, request(), LEASE)
    at_0003.tamper(
        "INSERT INTO idempotency_keys (tenant_id, subject_hash, key_hash, fingerprint, "
        "expires_at) VALUES (:t, :s, :k, :f, '2999-01-01 00:00:00.000000')",
        t=ACME, s=claim._identity[1], k=claim._identity[2], f=claim._fingerprint)
    migrate.upgrade(at_0003.owner)
    with pytest.raises(IdempotencyConflict, match="in_progress"):
        complete(gateway, at_0003)
    expire_lease(at_0003)
    assert complete(gateway, at_0003)[1] is False
