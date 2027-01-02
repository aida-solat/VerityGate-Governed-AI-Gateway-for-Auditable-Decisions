"""Tenant administration: members and evidence. Every change is a ledger event."""
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field

from ..db import Membership, ledger_write
from ..governance import ledger
from ..rag.base import DocumentInfo, DocumentInput, EvidenceRejected, ProtectionReduced
from ..security import directory
from ..security.access import Classification, Permission, Role
from ..service import Gateway
from .deps import RequestContext, authorize, get_gateway

router = APIRouter(tags=["administration"])
DocId = Path(..., pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class MemberInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    roles: list[Role]
    clearance: Classification = Classification.internal
    groups: list[str] = Field(default_factory=list, max_length=20)
    active: bool = True


class MemberView(MemberInput):
    subject: str
    version: int


def _recheck(ctx: RequestContext) -> None:
    """Call inside `ledger_write`. Waiting for the lock, or embedding a long
    document, leaves time for this member's access to be withdrawn."""
    if not directory.still_authorized(ctx.db, ctx.principal):
        raise directory.AccessDenied("authorization_changed")


def _view(m: Membership) -> MemberView:
    import json
    return MemberView(subject=m.subject, roles=json.loads(m.roles), active=m.active,
                      clearance=Classification(m.clearance), groups=json.loads(m.groups),
                      version=m.version)


@router.get("/members", response_model=list[MemberView])
def list_members(
    ctx: RequestContext = Depends(authorize(Permission.members_manage)),
) -> list[MemberView]:
    return [_view(m) for m in directory.list_members(ctx.db)]


@router.put("/members/{subject}", response_model=MemberView)
def put_member(
    member: MemberInput,
    subject: str = Path(..., min_length=1, max_length=255),
    ctx: RequestContext = Depends(authorize(Permission.members_manage)),
) -> MemberView:
    """Create or change a member of this tenant. Takes effect on their next
    request, and blocks answers already being produced for them."""
    if subject == ctx.principal.identity.subject:
        raise HTTPException(status_code=409, detail="you cannot change your own membership")
    with ledger_write(ctx.db):
        _recheck(ctx)
        row = directory.put_member(
            ctx.db, ctx.principal.identity.issuer, subject, roles=member.roles,
            clearance=member.clearance, groups=member.groups, active=member.active)
        view = _view(row)
        ledger.append(ctx.db, "membership_changed", view.model_dump(mode="json"),
                      principal=ctx.principal)
    return view


@router.get("/evidence", response_model=list[DocumentInfo])
def list_evidence(
    ctx: RequestContext = Depends(authorize(Permission.evidence_read)),
    gateway: Gateway = Depends(get_gateway),
) -> list[DocumentInfo]:
    return gateway.store.documents(ctx.db, ctx.principal.tenant_id)


@router.put("/evidence/{doc_id}", response_model=DocumentInfo)
def publish_evidence(
    document: DocumentInput,
    doc_id: str = DocId,
    ctx: RequestContext = Depends(authorize(Permission.evidence_manage)),
    gateway: Gateway = Depends(get_gateway),
) -> DocumentInfo:
    """Import a document or a new revision of it. The new revision replaces the
    old one in a single step, or not at all. Identical content is a no-op.

    A new document states its domain and classification. A revision keeps the
    domain, classification and groups it does not mention, also after the
    document was withdrawn. It can narrow access, and is refused if it would
    widen it."""
    if document.domain is not None and document.domain not in ctx.principal.tenant.domains:
        raise directory.AccessDenied("domain_not_authorized")
    try:
        prepared = gateway.store.prepare(document)
        with ledger_write(ctx.db):
            _recheck(ctx)
            result = gateway.store.publish(ctx.db, ctx.principal.tenant_id, doc_id, prepared)
            if result.changed:
                ledger.append(ctx.db, "evidence_published", {
                    "doc_id": doc_id,
                    **result.info.model_dump(mode="json", exclude={"doc_id", "title"}),
                }, principal=ctx.principal)
    except EvidenceRejected as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except ProtectionReduced as exc:
        raise HTTPException(status_code=409, detail={
            "error": "protection_reduced", "fields": exc.fields,
            "message": "A revision cannot let more people see a document. "
                       f"This one would change its {' and '.join(exc.fields)}. "
                       "Nothing was published."}) from None
    return result.info


@router.delete("/evidence/{doc_id}", status_code=204)
def revoke_evidence(
    doc_id: str = DocId,
    ctx: RequestContext = Depends(authorize(Permission.evidence_manage)),
    gateway: Gateway = Depends(get_gateway),
) -> None:
    """Withdraw a document from retrieval at once. Past citations keep their
    content digest in the ledger."""
    with ledger_write(ctx.db):
        _recheck(ctx)
        changed = gateway.store.revoke(ctx.db, ctx.principal.tenant_id, doc_id)
        if changed:
            ledger.append(ctx.db, "evidence_revoked", {"doc_id": doc_id},
                          principal=ctx.principal)
    if not changed:
        raise HTTPException(status_code=404, detail="document not found")
