from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response

from ..governance import ledger
from ..schemas import CompletionRequest, CompletionResponse, DecisionOutcome, LedgerEntry
from ..security.access import Permission
from ..service import Gateway
from .deps import RequestContext, authorize, get_gateway

router = APIRouter(tags=["completion"])


@router.post("/ai/complete", response_model=CompletionResponse)
async def complete(
    req: CompletionRequest,
    response: Response,
    idempotency_key: str | None = Header(None, min_length=8, max_length=200),
    ctx: RequestContext = Depends(authorize(Permission.complete)),
    gateway: Gateway = Depends(get_gateway),
) -> CompletionResponse:
    """Governed completion: routes, retrieves, evaluates, gates and records.

    Send the same `Idempotency-Key` when retrying a request, to get its
    decision instead of a second one."""
    result, replayed = await gateway.complete(req, ctx.principal, ctx.db, idempotency_key)
    if replayed:
        response.headers["Idempotency-Replayed"] = "true"
    return gateway.for_caller(ctx.principal, result)


@router.get("/decisions", response_model=list[LedgerEntry])
def my_decisions(
    limit: int = Query(50, ge=1, le=200),
    ctx: RequestContext = Depends(authorize(Permission.own_decisions)),
    gateway: Gateway = Depends(get_gateway),
) -> list[LedgerEntry]:
    """The caller's own requests, without any text."""
    return [gateway.own_entry(ctx.principal, e) for e in ledger.list_entries(
        ctx.db, limit=limit, requester=ctx.principal.identity)]


@router.get("/decisions/{decision_id}", response_model=DecisionOutcome)
def my_decision(
    decision_id: str,
    ctx: RequestContext = Depends(authorize(Permission.own_decisions)),
    gateway: Gateway = Depends(get_gateway),
) -> DecisionOutcome:
    """Current outcome of one of the caller's own requests. This is where an
    answer becomes available after a reviewer approves or corrects it."""
    try:
        return gateway.outcome(ctx.principal, ctx.db, decision_id)
    except ledger.DecisionNotFound:
        raise HTTPException(status_code=404, detail="decision not found") from None
