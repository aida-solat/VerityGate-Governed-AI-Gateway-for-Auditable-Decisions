"""Ledgers written before tenants existed still verify, unchanged, after upgrade.

Two fixtures: one written by the v1.2.1 release, and the same database continued
by the unreleased 1.3.0-dev build at commit 002be83.
"""
import json
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app import migrate
from app.core.hashing import chain_hash, stable_hash
from app.db import Base, DecisionRecord, LedgerEvent, make_engine
from app.governance import legacy_ledger
from sqlalchemy.orm import Session

FIXTURES = Path(__file__).parent / "fixtures"
V121 = json.loads((FIXTURES / "ledger_v1_2_1.json").read_text())
DEV = json.loads((FIXTURES / "ledger_1_3_0_dev.json").read_text())


def dump(engine):
    with engine.connect() as conn:
        return [[tuple(r) for r in conn.execute(select(t).order_by(t.c[key]))]
                for t, key in ((DecisionRecord.__table__, "decision_id"),
                               (LedgerEvent.__table__, "seq"))
                if engine.dialect.has_table(conn, t.name)]


def parsed(rows):
    return [{k: datetime.fromisoformat(v) if v and k in ("created_at", "reviewed_at")
             and "decision_hash" in r else v for k, v in r.items()} for r in rows]


@pytest.fixture(params=["sqlite", "postgres"])
def empty_engine(request, tmp_path):
    url = (f"sqlite:///{tmp_path}/old.db" if request.param == "sqlite"
           else request.getfixturevalue("empty_postgres")[0])
    engine = make_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture(params=["v1.2.1", "1.3.0-dev"])
def old(request, empty_engine):
    """A database as that version left it, with no migration history."""
    version = request.param
    with empty_engine.begin() as conn:
        DecisionRecord.__table__.create(conn)
        rows = V121 if version == "v1.2.1" else DEV["decisions"]
        conn.execute(DecisionRecord.__table__.insert(), parsed(rows))
        if version == "1.3.0-dev":
            LedgerEvent.__table__.create(conn)
            conn.execute(LedgerEvent.__table__.insert(), DEV["ledger_events"])
    return version, empty_engine


def verify(engine, **kw):
    with Session(engine) as db:
        return legacy_ledger.verify_chain(db, **kw)


def verify_like_v1_2_1(engine):
    """The v1.2.1 algorithm, as a rollback check."""
    prev = None
    with Session(engine) as db:
        for r in db.execute(select(DecisionRecord).order_by(DecisionRecord.created_at)).scalars():
            if stable_hash(r.output) != r.output_hash or stable_hash(
                    {"prompt": r.prompt, "risk": r.risk_level, "domain": r.domain}) != r.input_hash:
                return False
            if r.prev_hash != prev or r.decision_hash != chain_hash(
                    prev, r.input_hash, r.evidence_hash, r.output_hash, r.gate_status):
                return False
            prev = r.decision_hash
    return True


def test_upgrade_changes_no_old_record(old):
    version, engine = old
    before = dump(engine)
    migrate.upgrade(engine)
    migrate.upgrade(engine)  # rerunning is safe
    after = dump(engine)
    assert after[0] == before[0]
    assert after[1] == (before[1] if version == "1.3.0-dev" else [])
    assert migrate.schema_is_current(engine)
    result = verify(engine)
    assert result["valid"] and verify_like_v1_2_1(engine)
    assert result["entries"] == (5 if version == "v1.2.1" else 8)
    # The exact head recorded when 002be83 wrote the fixture.
    if version == "1.3.0-dev":
        head = {"seq": 6, "event_hash":
                "41b5db1f84410298f28c5340dd389e946a52d266489bb2cc6f39815728f4cfc7"}
        assert result["head"] == head
        assert verify(engine, checkpoint=tuple(head.values()))["checkpoint_found"]


def test_clean_install_matches_the_models(empty_engine):
    from alembic.autogenerate import compare_metadata
    from alembic.runtime.migration import MigrationContext

    assert not migrate.schema_is_current(empty_engine)
    migrate.upgrade(empty_engine)
    with empty_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    # Evidence tables exist on PostgreSQL only and have no ORM model.
    assert [d for d in diff if not (d[0].startswith("remove_") and "evidence" in str(d[1]))] == []


@pytest.mark.parametrize("field,value", [
    ("output", "forged"), ("prompt", "forged"), ("gate_status", "allowed"),
    ("evidence_hash", "forged"), ("prev_hash", "forged"), ("decision_hash", "forged"),
])
def test_old_chain_tampering_is_still_detected(old, field, value):
    _, engine = old
    migrate.upgrade(engine)
    pending = next(r["decision_id"] for r in V121 if r["status"] == "needs_review")
    with engine.begin() as conn:
        conn.execute(text(f"UPDATE decisions SET {field} = :v WHERE decision_id = :id"),
                     {"v": value, "id": pending})
    result = verify(engine)
    assert not result["valid"] and not result["decision_chain_valid"]


DEV_ONLY = DEV["decisions"][-1]["decision_id"]


@pytest.mark.parametrize("sql,reason", [
    (f"UPDATE decisions SET faithfulness = 0.99 WHERE decision_id = '{DEV_ONLY}'",
     "faithfulness tampered"),
    (f"UPDATE decisions SET reviewer = 'mallory' WHERE decision_id = '{DEV_ONLY}'",
     "review state tampered"),
    ("UPDATE decisions SET faithfulness = 0.99 WHERE decision_id = "
     f"'{V121[0]['decision_id']}'", "legacy records tampered"),
    ("UPDATE ledger_events SET payload = '{}' WHERE seq = 3", "event tampered"),
    ("DELETE FROM ledger_events WHERE seq = 3", "event missing or reordered"),
])
def test_old_event_log_tampering_is_still_detected(old, sql, reason):
    version, engine = old
    if version == "v1.2.1":
        pytest.skip("v1.2.1 had no event log")
    migrate.upgrade(engine)
    with engine.begin() as conn:
        conn.execute(text(sql))
    assert reason in [i["reason"] for i in verify(engine)["issues"]]


def test_archive_digest_fixes_old_state(old):
    _, engine = old
    migrate.upgrade(engine)
    with Session(engine) as db:
        first = legacy_ledger.archive_digest(db)
    with engine.begin() as conn:
        conn.execute(text("UPDATE decisions SET review_note = 'x'"))
    with Session(engine) as db:
        assert legacy_ledger.archive_digest(db)["digest"] != first["digest"]
