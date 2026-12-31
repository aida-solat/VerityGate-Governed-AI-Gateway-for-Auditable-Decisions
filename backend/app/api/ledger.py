from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..governance import ledger
from ..schemas import GateStatus, LedgerEntry, LedgerEventView
from .deps import get_db

router = APIRouter(prefix="/ledger", tags=["ledger"])


@router.get("", response_model=list[LedgerEntry])
def list_decisions(
    limit: int = Query(100, ge=1, le=1000),
    status: Optional[GateStatus] = None,
    db: Session = Depends(get_db),
) -> list[LedgerEntry]:
    return ledger.list_entries(db, limit=limit, status=status.value if status else None)


@router.get("/verify")
def verify(
    seq: Optional[int] = Query(None, ge=1, description="Checkpoint: event number"),
    event_hash: Optional[str] = Query(None, description="Checkpoint: hash of that event"),
    db: Session = Depends(get_db),
) -> dict:
    """Recompute both hash chains and cross-check every record against its events.

    Pass a `seq` and `event_hash` saved outside the database (for example a
    completion's ledger receipt) to also detect a truncated or rebuilt log."""
    if (seq is None) != (event_hash is None):
        raise HTTPException(status_code=422, detail="seq and event_hash go together")
    return ledger.verify_chain(db, (seq, event_hash) if seq and event_hash else None)


@router.get("/events", response_model=list[LedgerEventView])
def list_events(
    limit: int = Query(100, ge=1, le=1000),
    event_type: Optional[
        Literal["legacy_anchor", "decision", "review", "provider_failure"]
    ] = None,
    db: Session = Depends(get_db),
) -> list[LedgerEventView]:
    """The append-only event log, newest first."""
    return ledger.list_events(db, limit=limit, event_type=event_type)


@router.get("/{decision_id}/events", response_model=list[LedgerEventView])
def decision_history(decision_id: str, db: Session = Depends(get_db)) -> list[LedgerEventView]:
    """The original decision followed by its review, or a recorded failure.
    Empty for an unreviewed record written before the event log existed."""
    events = ledger.list_events(db, decision_id=decision_id)
    if not events and ledger.get_entry(db, decision_id) is None:
        raise HTTPException(status_code=404, detail="decision not found")
    return events


@router.get("/{decision_id}", response_model=LedgerEntry)
def get_decision(decision_id: str, db: Session = Depends(get_db)) -> LedgerEntry:
    entry = ledger.get_entry(db, decision_id)
    if not entry:
        raise HTTPException(status_code=404, detail="decision not found")
    return entry
