from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..governance import checkpoints, ledger
from ..schemas import GateStatus, LedgerEntry, LedgerEventView
from ..security.access import Permission
from .deps import RequestContext, authorize, settings

router = APIRouter(prefix="/ledger", tags=["ledger"])
auditor = authorize(Permission.ledger)
MAX_SEQ = 2**31 - 1  # of the integer column

EventType = Literal["genesis", "tenant_configured", "decision", "review", "review_access", "provider_failure",
                    "retrieval_unavailable", "release_blocked", "membership_changed",
                    "evidence_published", "evidence_revoked", "content_redacted"]


@router.get("", response_model=list[LedgerEntry])
def list_decisions(
    limit: int = Query(100, ge=1, le=1000),
    status: Optional[GateStatus] = None,
    ctx: RequestContext = Depends(auditor),
) -> list[LedgerEntry]:
    return ledger.list_entries(ctx.db, limit=limit, status=status.value if status else None)


@router.get("/verify")
def verify(
    seq: Optional[int] = Query(None, ge=1, le=MAX_SEQ, description="Receipt: event number"),
    event_hash: Optional[str] = Query(None, max_length=64, description="Receipt: event hash"),
    ctx: RequestContext = Depends(auditor),
) -> dict:
    """Recompute this tenant's chain and cross-check every record against it.

    Pass the `seq` and `event_hash` of a receipt or checkpoint kept outside the
    database to also detect a truncated or rebuilt chain."""
    if (seq is None) != (event_hash is None):
        raise HTTPException(status_code=422, detail="seq and event_hash go together")
    return ledger.verify_chain(ctx.db, (seq, event_hash) if seq and event_hash else None)


@router.get("/anchoring")
def anchoring(ctx: RequestContext = Depends(auditor)) -> dict:
    """How much of this ledger is covered by a signed external checkpoint.

    Informational: an auditor should run the external verifier, which does not
    rely on this API being honest."""
    state = checkpoints.anchoring(ctx.db, settings.checkpoint_dir)
    return {"status": state.status, "detail": state.detail, "events": state.events,
            "anchored_through": state.anchored_through,
            "unanchored_tail": state.unanchored_tail}


@router.get("/events", response_model=list[LedgerEventView])
def list_events(
    limit: int = Query(100, ge=1, le=1000),
    after_seq: Optional[int] = Query(None, ge=0, le=MAX_SEQ,
                                     description="Oldest first, from here on"),
    event_type: Optional[EventType] = None,
    ctx: RequestContext = Depends(auditor),
) -> list[LedgerEventView]:
    """The append-only event log, with the exact text each hash covers."""
    return ledger.list_events(ctx.db, limit=limit, after_seq=after_seq, event_type=event_type)


@router.get("/{decision_id}", response_model=LedgerEntry)
def get_decision(decision_id: str, ctx: RequestContext = Depends(auditor)) -> LedgerEntry:
    entry = ledger.get_entry(ctx.db, decision_id)
    if not entry:
        raise HTTPException(status_code=404, detail="decision not found")
    return entry


@router.get("/{decision_id}/events", response_model=list[LedgerEventView])
def decision_history(decision_id: str,
                     ctx: RequestContext = Depends(auditor)) -> list[LedgerEventView]:
    """A decision, who opened it and its review, or a recorded failure."""
    events = ledger.list_events(ctx.db, decision_id=decision_id, limit=10_000)
    if not events:
        raise HTTPException(status_code=404, detail="decision not found")
    return events
