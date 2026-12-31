from contextlib import contextmanager
from datetime import datetime
from typing import Iterator, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Engine,
    Float,
    Integer,
    String,
    create_engine,
    event,
    text,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .config import get_settings

settings = get_settings()

# Arbitrary constant naming the ledger writer lock among PostgreSQL advisory locks.
_PG_LEDGER_LOCK = 0x56474C44  # "VGLD"


class LedgerUnavailable(RuntimeError):
    """The ledger could not be written, so the decision must not be released."""


def make_engine(url: str, lock_timeout: float = 15.0) -> Engine:
    if not url.startswith("sqlite"):
        engine = create_engine(url, pool_pre_ping=True)
        engine.dialect.vg_lock_timeout = lock_timeout  # type: ignore[attr-defined]
        return engine

    engine = create_engine(
        url, connect_args={"check_same_thread": False, "timeout": lock_timeout}
    )

    # Python's sqlite3 delays BEGIN until the first write, which would let two
    # writers read the same chain head. Take over transaction control so
    # writers can lock up front and readers get one consistent snapshot.
    @event.listens_for(engine, "connect")
    def _manual_transactions(dbapi_connection, _record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine, "begin")
    def _begin(conn):
        immediate = conn.get_execution_options().get("vg_ledger_write", False)
        conn.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")

    return engine


engine = make_engine(settings.database_url, settings.ledger_lock_timeout_seconds)
# expire_on_commit=False: reading a committed object must not reopen a read
# transaction, which on SQLite would hold up other writers.
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False,
                            expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class DecisionRecord(Base):
    """Current state of each decision. Schema unchanged since v1.0 so existing
    ledgers open as they are. The history lives in LedgerEvent."""
    __tablename__ = "decisions"

    decision_id: Mapped[str] = mapped_column(String, primary_key=True)
    # Effective status (may change after human review).
    status: Mapped[str] = mapped_column(String, index=True)
    # Original automated gate outcome at creation time — immutable, hashed.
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

    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    cached: Mapped[bool] = mapped_column(Boolean, default=False)

    reviewer: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    review_decision: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    review_note: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class LedgerEvent(Base):
    """Append-only event log. `payload` is the exact canonical JSON that was
    hashed. The unique constraints make a chain fork impossible to store even
    if a writer bypassed the lock."""
    __tablename__ = "ledger_events"

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    # legacy_anchor | decision | review | provider_failure
    event_type: Mapped[str] = mapped_column(String, index=True)
    decision_id: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    created_at: Mapped[str] = mapped_column(String)
    payload: Mapped[str] = mapped_column(String)
    prev_hash: Mapped[str] = mapped_column(String, unique=True)
    event_hash: Mapped[str] = mapped_column(String, unique=True)


def _lock_postgres(conn) -> None:
    timeout_ms = int(getattr(conn.dialect, "vg_lock_timeout", 15.0) * 1000)
    conn.execute(text(f"SET LOCAL lock_timeout = {timeout_ms}"))
    conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _PG_LEDGER_LOCK})


@contextmanager
def ledger_write(db: Session) -> Iterator[Session]:
    """Run one transaction as the only ledger writer, across threads, processes
    and hosts. The chain head read inside it cannot go stale before commit."""
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("ledger_write needs a session without pending changes")
    db.rollback()  # end any read transaction; its snapshot may be stale
    dialect = db.get_bind().dialect.name
    try:
        if dialect == "sqlite":
            db.connection(execution_options={"vg_ledger_write": True})
        elif dialect == "postgresql":
            _lock_postgres(db.connection())
        else:
            raise RuntimeError(f"ledger writes are not supported on {dialect}")
        yield db
        db.commit()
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


def init_db(target: Engine | None = None) -> None:
    """Create missing tables. Existing tables and rows are not altered. Locked,
    because replicas starting together would otherwise race on CREATE TABLE."""
    target = target or engine
    if target.dialect.name == "sqlite":
        with target.connect().execution_options(vg_ledger_write=True) as conn, conn.begin():
            Base.metadata.create_all(bind=conn)
    else:
        with target.begin() as conn:
            _lock_postgres(conn)
            Base.metadata.create_all(bind=conn)
