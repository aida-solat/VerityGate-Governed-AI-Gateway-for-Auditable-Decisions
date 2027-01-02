"""Database engine, tables, tenant binding and ledger transactions."""
from contextlib import contextmanager
from datetime import datetime
from typing import Iterator, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Engine,
    Float,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.exc import DataError, DBAPIError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .config import get_settings

settings = get_settings()


class LedgerUnavailable(RuntimeError):
    """The ledger could not be written, so the decision must not be released."""


class MissingTenant(RuntimeError):
    """Tenant data was requested on a session that is not bound to a tenant."""


def make_engine(url: str, lock_timeout: float = 15.0, **options) -> Engine:
    if not url.startswith("sqlite"):
        engine = create_engine(url, pool_pre_ping=True, **options)
        engine.dialect.vg_lock_timeout = lock_timeout  # type: ignore[attr-defined]
        return engine

    engine = create_engine(
        url, connect_args={"check_same_thread": False, "timeout": lock_timeout}, **options
    )

    # Python's sqlite3 delays BEGIN until the first write, which would let two
    # writers read the same chain head. Take over transaction control so
    # writers can lock up front and readers get one consistent snapshot.
    @event.listens_for(engine, "connect")
    def _manual_transactions(dbapi_connection, _record):
        dbapi_connection.isolation_level = None
        dbapi_connection.execute("PRAGMA foreign_keys = ON")

    @event.listens_for(engine, "begin")
    def _begin(conn):
        immediate = conn.get_execution_options().get("vg_ledger_write", False)
        conn.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")

    return engine


class Base(DeclarativeBase):
    pass


# --------------------------------------------------------------------------
# Tenant binding
# --------------------------------------------------------------------------

def bind_identity(db: Session, issuer: str, subject: str) -> None:
    db.rollback()
    db.info.update(issuer=issuer, subject=subject)


def bind_tenant(db: Session, tenant_id: str) -> None:
    """Bind every later transaction of this session to one tenant."""
    db.rollback()
    db.info["tenant_id"] = tenant_id


def tenant_of(db: Session) -> str:
    """The bound tenant, for explicit filters. Every query on tenant data uses
    it, so an unbound session fails instead of reading across tenants."""
    tenant_id = db.info.get("tenant_id")
    if not tenant_id:
        raise MissingTenant("session is not bound to a tenant")
    return tenant_id


@event.listens_for(Session, "after_begin")
def _set_row_security_context(session: Session, _transaction, connection) -> None:
    """Row-level security reads these settings. They are transaction-local, so
    a pooled connection cannot carry them into another request, and they are
    set again for each transaction a session starts (ledger_write and
    ledger_snapshot both start new ones)."""
    if connection.dialect.name != "postgresql":
        return
    connection.execute(
        text("SELECT set_config('app.tenant_id', :tenant, true), "
             "set_config('app.issuer', :issuer, true), "
             "set_config('app.subject', :subject, true)"),
        {"tenant": session.info.get("tenant_id") or "",
         "issuer": session.info.get("issuer") or "",
         "subject": session.info.get("subject") or ""},
    )


# --------------------------------------------------------------------------
# Tenants and members
# --------------------------------------------------------------------------

class Tenant(Base):
    __tablename__ = "tenants"

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String)
    config: Mapped[str] = mapped_column(String)  # TenantConfig as JSON
    active: Mapped[bool] = mapped_column(Boolean)
    version: Mapped[int] = mapped_column(Integer)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"]),
        Index("ix_memberships_identity", "issuer", "subject"),
    )

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    issuer: Mapped[str] = mapped_column(String(255), primary_key=True)
    subject: Mapped[str] = mapped_column(String(255), primary_key=True)
    roles: Mapped[str] = mapped_column(String)   # JSON list
    groups: Mapped[str] = mapped_column(String)  # JSON list
    clearance: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean)
    version: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


# --------------------------------------------------------------------------
# Tenant ledger
# --------------------------------------------------------------------------

class TenantEvent(Base):
    """Append-only, one chain per tenant. `envelope` is the exact canonical
    JSON that was hashed; the other columns repeat parts of it for queries.
    The API's database role has no UPDATE or DELETE on this table."""
    __tablename__ = "tenant_events"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"]),
        UniqueConstraint("tenant_id", "prev_hash", name="uq_tenant_events_prev"),
        UniqueConstraint("tenant_id", "event_hash", name="uq_tenant_events_hash"),
        Index("ix_tenant_events_decision", "tenant_id", "decision_id"),
    )

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    event_type: Mapped[str] = mapped_column(String(40))
    decision_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40))
    envelope: Mapped[str] = mapped_column(String)
    prev_hash: Mapped[str] = mapped_column(String(64))
    event_hash: Mapped[str] = mapped_column(String(64))


class TenantDecision(Base):
    """Current state of a decision. Rebuilt from, and checked against, events."""
    __tablename__ = "tenant_decisions"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "seq"],
                             ["tenant_events.tenant_id", "tenant_events.seq"]),
        Index("ix_tenant_decisions_status", "tenant_id", "status"),
        Index("ix_tenant_decisions_requester", "tenant_id", "requester_subject"),
    )

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    decision_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer)
    requester_issuer: Mapped[str] = mapped_column(String(255))
    requester_subject: Mapped[str] = mapped_column(String(255))
    domain: Mapped[str] = mapped_column(String)
    requested_risk: Mapped[str] = mapped_column(String(10))
    risk_level: Mapped[str] = mapped_column(String(10))   # after tenant and policy minimums
    gate_status: Mapped[str] = mapped_column(String(20))  # original outcome, never changes
    status: Mapped[str] = mapped_column(String(20))       # effective, after review
    provider: Mapped[str] = mapped_column(String)
    faithfulness: Mapped[float] = mapped_column(Float)
    citation_coverage: Mapped[float] = mapped_column(Float)
    policy_score: Mapped[float] = mapped_column(Float)
    cost_usd: Mapped[float] = mapped_column(Float)
    latency_ms: Mapped[float] = mapped_column(Float)
    cached: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[str] = mapped_column(String(40))
    reviewer_subject: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    review_action: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    reviewed_at: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)


class DecisionContent(Base):
    """Raw text, apart from the ledger so that it can be redacted. Events hold
    only digests of these columns."""
    __tablename__ = "decision_content"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "decision_id"],
                             ["tenant_decisions.tenant_id", "tenant_decisions.decision_id"]),
    )

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    decision_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    prompt: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    output: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    citations: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # JSON, with text
    review_note: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    corrected_output: Mapped[Optional[str]] = mapped_column(String, nullable=True)


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"]),)

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    decision_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    owner: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)  # see Claim


# --------------------------------------------------------------------------
# Global ledger written before tenants existed. Read-only: see legacy_ledger.
# --------------------------------------------------------------------------

class DecisionRecord(Base):
    """Schema unchanged since v1.0, so existing ledgers open as they are."""
    __tablename__ = "decisions"

    decision_id: Mapped[str] = mapped_column(String, primary_key=True)
    status: Mapped[str] = mapped_column(String, index=True)
    gate_status: Mapped[str] = mapped_column(String, index=True)
    risk_level: Mapped[str] = mapped_column(String, index=True)
    provider: Mapped[str] = mapped_column(String)
    domain: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    prompt: Mapped[str] = mapped_column(String)
    output: Mapped[str] = mapped_column(String)
    evidence: Mapped[str] = mapped_column(String)

    input_hash: Mapped[str] = mapped_column(String)
    evidence_hash: Mapped[str] = mapped_column(String)
    output_hash: Mapped[str] = mapped_column(String)
    decision_hash: Mapped[str] = mapped_column(String)
    prev_hash: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    faithfulness: Mapped[float] = mapped_column(Float)
    citation_coverage: Mapped[float] = mapped_column(Float)
    policy_score: Mapped[float] = mapped_column(Float)

    cost_usd: Mapped[float] = mapped_column(Float)
    latency_ms: Mapped[float] = mapped_column(Float)
    cached: Mapped[bool] = mapped_column(Boolean)

    reviewer: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    review_decision: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    review_note: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class LedgerEvent(Base):
    """Global event log of the unreleased 1.3.0-dev builds."""
    __tablename__ = "ledger_events"

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    event_type: Mapped[str] = mapped_column(String, index=True)
    decision_id: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    created_at: Mapped[str] = mapped_column(String)
    payload: Mapped[str] = mapped_column(String)
    prev_hash: Mapped[str] = mapped_column(String, unique=True)
    event_hash: Mapped[str] = mapped_column(String, unique=True)


# --------------------------------------------------------------------------
# Transactions
# --------------------------------------------------------------------------

@contextmanager
def ledger_write(db: Session) -> Iterator[Session]:
    """Run one transaction as the only ledger writer for the session's tenant,
    across threads, processes and hosts. On SQLite, which is for the demo, the
    lock covers the whole database."""
    tenant_id = tenant_of(db)
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("ledger_write needs a session without pending changes")
    db.rollback()  # end any read transaction; its snapshot may be stale
    dialect = db.get_bind().dialect.name
    try:
        if dialect == "sqlite":
            db.connection(execution_options={"vg_ledger_write": True})
        elif dialect == "postgresql":
            conn = db.connection()
            timeout = int(getattr(conn.dialect, "vg_lock_timeout", 15.0) * 1000)
            conn.execute(text(f"SET LOCAL lock_timeout = {timeout}"))
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                         {"key": f"veritygate-ledger:{tenant_id}"})
        else:
            raise RuntimeError(f"ledger writes are not supported on {dialect}")
        yield db
        db.commit()
    except DataError:  # a value the database cannot store, not an outage
        db.rollback()
        raise
    except DBAPIError as exc:
        db.rollback()
        raise LedgerUnavailable("ledger write failed") from exc
    except BaseException:
        db.rollback()
        raise


@contextmanager
def ledger_snapshot(db: Session) -> Iterator[Session]:
    """Read several tables as of one moment, so an append that commits halfway
    through a verification is not mistaken for tampering."""
    db.rollback()
    if db.get_bind().dialect.name == "postgresql":
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    try:
        yield db
    finally:
        db.rollback()


engine = make_engine(settings.database_url, settings.ledger_lock_timeout_seconds)
# expire_on_commit=False: reading a committed object must not reopen a read
# transaction, which on SQLite would hold up other writers.
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False,
                            expire_on_commit=False)
