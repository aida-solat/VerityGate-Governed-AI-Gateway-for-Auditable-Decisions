from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..governance import ledger
from ..observability import GATE_OUTCOMES
from ..schemas import GateStatus, LedgerEntry, ReviewRequest
from .deps import get_db

router = APIRouter(prefix="/review", tags=["review"])


@router.get("/queue", response_model=list[LedgerEntry])
def review_queue(db: Session = Depends(get_db)) -> list[LedgerEntry]:
    return ledger.list_entries(db, status=GateStatus.needs_review.value)


@router.post("/{decision_id}", response_model=LedgerEntry)
def submit_review(
    decision_id: str,
    req: ReviewRequest,
    db: Session = Depends(get_db),
) -> LedgerEntry:
    """Human-in-the-loop resolution of a withheld or warned decision.

    Recorded as a separate ledger event. The first review wins; a second one,
    even a simultaneous one, gets 409."""
    try:
        entry = ledger.record_review(db, decision_id, req)
    except ledger.DecisionNotFound:
        raise HTTPException(status_code=404, detail="decision not found") from None
    except ledger.ReviewConflict:
        raise HTTPException(status_code=409, detail="decision is not awaiting review") from None
    GATE_OUTCOMES.labels(status=f"reviewed_{req.decision.value}").inc()
    return entry
