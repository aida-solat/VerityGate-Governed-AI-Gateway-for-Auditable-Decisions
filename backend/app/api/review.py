from fastapi import APIRouter, Depends, HTTPException

from ..governance import ledger
from ..observability import GATE_OUTCOMES
from ..schemas import (
    DecidedItem,
    GateStatus,
    LedgerEntry,
    QueueItem,
    ReviewContent,
    ReviewNote,
    ReviewRequest,
)
from ..security.access import Permission
from ..service import Gateway
from .deps import RequestContext, authorize, get_gateway

router = APIRouter(prefix="/review", tags=["review"])

MESSAGES = {
    "not_awaiting_review": "decision is not awaiting review",
    "own_request": "you cannot review your own request",
    "content_not_opened": "open the withheld answer before deciding on it",
    "above_your_clearance": "the answer uses evidence above your clearance",
    "content_redacted": "the text of this decision was redacted",
    "banned_by_current_policy": "the answer contains a phrase the policy bans",
    "evidence_changed": "the cited evidence changed or was withdrawn",
    "domain_not_authorized": "you or your company may not work in this domain",
    "not_reviewed": "this decision has not been reviewed",
}


def _conflict(exc: ledger.ReviewConflict) -> HTTPException:
    return HTTPException(status_code=409, detail={
        "error": exc.reason, "message": MESSAGES.get(exc.reason, exc.reason)})


def _mine(ctx: RequestContext, entries: list[LedgerEntry]) -> list[LedgerEntry]:
    """Those whose every applied domain the caller may work in."""
    return [e for e in entries if ledger.applied_domains(e) <= set(ctx.principal.domains)]


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="decision not found")


@router.get("/queue", response_model=list[QueueItem])
def review_queue(ctx: RequestContext = Depends(authorize(Permission.review))) -> list[QueueItem]:
    """Decisions waiting for a person. Shows why, not what was said."""
    return [
        QueueItem(**e.model_dump(include=set(QueueItem.model_fields)),
                  failed_checks=e.provenance["evaluation"]["failed_checks"],
                  human_review_required=e.provenance["evaluation"]["human_review_required"])
        for e in _mine(ctx, ledger.list_entries(ctx.db, status=GateStatus.needs_review.value))
    ]


@router.get("/decided", response_model=list[DecidedItem])
def decided(ctx: RequestContext = Depends(authorize(Permission.review))) -> list[DecidedItem]:
    """Reviewed decisions, newest first. Without any text."""
    return [DecidedItem(**e.model_dump(include=set(DecidedItem.model_fields)))
            for e in _mine(ctx, ledger.list_entries(ctx.db, reviewed=True))]


@router.post("/{decision_id}/note", response_model=ReviewNote)
def read_note(
    decision_id: str,
    ctx: RequestContext = Depends(authorize(Permission.review_notes)),
    gateway: Gateway = Depends(get_gateway),
) -> ReviewNote:
    """Why the reviewer decided as they did, for reviewers and auditors. The
    access is recorded first. Refused to the requester, and to anyone whose
    clearance does not cover the decision's evidence."""
    try:
        row, note, erased = ledger.read_note(
            ctx.db, ctx.principal, decision_id,
            lambda db, citations: gateway.store.may_read(db, ctx.principal.scope, citations))
    except ledger.DecisionNotFound:
        raise _not_found() from None
    except ledger.ReviewConflict as exc:
        raise _conflict(exc) from None
    return ReviewNote(
        decision_id=decision_id, reviewer_subject=row.reviewer_subject or "",
        review_action=row.review_action or "", reviewed_at=row.reviewed_at or "",
        note=note, erased=erased)


@router.post("/{decision_id}/open", response_model=ReviewContent)
def open_decision(
    decision_id: str,
    ctx: RequestContext = Depends(authorize(Permission.review)),
    gateway: Gateway = Depends(get_gateway),
) -> ReviewContent:
    """Read the withheld answer and its evidence. The access is recorded first.
    Refused if the evidence is above the reviewer's own clearance."""
    try:
        entry, content = ledger.open_for_review(
            ctx.db, ctx.principal, decision_id,
            lambda db, citations: gateway.store.may_read(db, ctx.principal.scope, citations))
    except ledger.DecisionNotFound:
        raise _not_found() from None
    except ledger.ReviewConflict as exc:
        raise _conflict(exc) from None
    evaluation = entry.provenance["evaluation"]
    return ReviewContent(
        decision_id=decision_id, prompt=content.prompt or "", output=content.output or "",
        citations=ledger.stored_citations(content), failed_checks=evaluation["failed_checks"],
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
        citations = ledger.stored_citations(content)
        text = req.corrected_output or content.output
        entry = ledger.get_entry(db, row.decision_id)
        assert entry is not None
        return gateway.approval_problem(ctx.principal, db, entry, text, citations)

    try:
        entry = ledger.record_review(ctx.db, ctx.principal, decision_id, req, approval_check)
    except ledger.DecisionNotFound:
        raise _not_found() from None
    except ledger.ReviewConflict as exc:
        raise _conflict(exc) from None
    GATE_OUTCOMES.labels(status=f"reviewed_{req.decision.value}").inc()
    return entry
