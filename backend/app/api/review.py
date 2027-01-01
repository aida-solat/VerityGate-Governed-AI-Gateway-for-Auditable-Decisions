import json

from fastapi import APIRouter, Depends, HTTPException

from ..governance import ledger
from ..observability import GATE_OUTCOMES
from ..schemas import Citation, GateStatus, LedgerEntry, QueueItem, ReviewContent, ReviewRequest
from ..security.access import Permission
from ..service import Gateway
from .deps import RequestContext, authorize, get_gateway

router = APIRouter(prefix="/review", tags=["review"])

MESSAGES = {
    "not_awaiting_review": "decision is not awaiting review",
    "own_request": "you cannot review your own request",
    "content_not_opened": "open the withheld answer before deciding on it",
    "content_redacted": "the text of this decision was redacted",
    "banned_by_current_policy": "the answer contains a phrase the policy bans",
    "evidence_changed": "the cited evidence changed, was withdrawn or is not available to you",
    "domain_not_authorized": "the tenant no longer has this domain",
}


def _conflict(exc: ledger.ReviewConflict) -> HTTPException:
    return HTTPException(status_code=409, detail={
        "error": exc.reason, "message": MESSAGES.get(exc.reason, exc.reason)})


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="decision not found")


@router.get("/queue", response_model=list[QueueItem])
def review_queue(ctx: RequestContext = Depends(authorize(Permission.review))) -> list[QueueItem]:
    """Decisions waiting for a person. Shows why, not what was said."""
    return [
        QueueItem(**e.model_dump(include=set(QueueItem.model_fields)),
                  failed_checks=e.provenance["evaluation"]["failed_checks"],
                  human_review_required=e.provenance["evaluation"]["human_review_required"])
        for e in ledger.list_entries(ctx.db, status=GateStatus.needs_review.value)
    ]


@router.post("/{decision_id}/open", response_model=ReviewContent)
def open_decision(
    decision_id: str,
    ctx: RequestContext = Depends(authorize(Permission.review)),
    gateway: Gateway = Depends(get_gateway),
) -> ReviewContent:
    """Read the withheld answer and its evidence. The access is recorded first.

    Evidence above the reviewer's own clearance is listed without its text."""
    try:
        entry, content = ledger.open_for_review(ctx.db, ctx.principal, decision_id)
    except ledger.DecisionNotFound:
        raise _not_found() from None
    except ledger.ReviewConflict as exc:
        raise _conflict(exc) from None
    citations = [Citation(**c) for c in json.loads(content.citations or "[]")]
    for c in citations:
        if not gateway.store.still_citable(ctx.db, ctx.principal.scope, [c]):
            c.snippet = "[not available to you, changed or withdrawn]"
    evaluation = entry.provenance["evaluation"]
    return ReviewContent(
        decision_id=decision_id, prompt=content.prompt or "", output=content.output or "",
        citations=citations, failed_checks=evaluation["failed_checks"],
        human_review_required=evaluation["human_review_required"])


@router.post("/{decision_id}", response_model=LedgerEntry)
def submit_review(
    decision_id: str,
    req: ReviewRequest,
    ctx: RequestContext = Depends(authorize(Permission.review)),
    gateway: Gateway = Depends(get_gateway),
) -> LedgerEntry:
    """Decide on a withheld or warned answer, once. The first review wins; any
    other, even a simultaneous one, gets 409."""

    def approval_check(db, row, content) -> str | None:
        citations = [Citation(**c) for c in json.loads(content.citations or "[]")]
        text = req.corrected_output or content.output
        return gateway.approval_problem(ctx.principal, db, row.domain, text, citations)

    try:
        entry = ledger.record_review(ctx.db, ctx.principal, decision_id, req, approval_check)
    except ledger.DecisionNotFound:
        raise _not_found() from None
    except ledger.ReviewConflict as exc:
        raise _conflict(exc) from None
    GATE_OUTCOMES.labels(status=f"reviewed_{req.decision.value}").inc()
    return entry
