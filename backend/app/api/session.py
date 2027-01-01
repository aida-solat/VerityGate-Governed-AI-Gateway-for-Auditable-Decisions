"""Who the caller is, and the token endpoint of the offline demo."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..db import bind_identity
from ..demo_data import PEOPLE, TENANTS
from ..security import directory
from ..security.access import Identity
from ..security.demo_issuer import TOKEN_SECONDS
from ..service import Gateway
from .deps import demo_issuer, get_gateway, get_identity, get_session, settings

router = APIRouter(tags=["session"])


class TenantView(BaseModel):
    tenant_id: str
    name: str
    roles: list[str]
    permissions: list[str]
    domains: list[str]


class Me(BaseModel):
    subject: str
    tenants: list[TenantView]
    deployment_profile: str
    provider_mode: str
    retrieval: str


@router.get("/me", response_model=Me)
def me(identity: Identity = Depends(get_identity), db: Session = Depends(get_session),
       gateway: Gateway = Depends(get_gateway)) -> Me:
    """The caller's own active memberships. The dashboard uses this to decide
    what to show; every other route checks permissions itself."""
    bind_identity(db, identity.issuer, identity.subject)
    found = directory.principals(db, identity)
    names = directory.tenant_names(db, [p.tenant_id for p in found])
    return Me(
        subject=identity.subject,
        tenants=[TenantView(
            tenant_id=p.tenant_id, name=names[p.tenant_id],
            roles=sorted(r.value for r in p.roles),
            permissions=sorted(x.value for x in p.permissions),
            domains=sorted(p.tenant.domains),
        ) for p in found],
        deployment_profile=settings.deployment_profile,
        provider_mode=gateway.router.mode,
        retrieval=gateway.store.name,
    )


demo_router = APIRouter(prefix="/demo", tags=["demo"])


class DemoTokenRequest(BaseModel):
    subject: str


@demo_router.get("/people")
def demo_people() -> list[dict]:
    return [{"subject": subject,
             "memberships": [{"tenant": TENANTS[t][0], "roles": [r.value for r in roles]}
                             for t, roles, _, _ in memberships]}
            for subject, memberships in PEOPLE.items()]


@demo_router.post("/token")
def demo_token(req: DemoTokenRequest) -> dict:
    """A short-lived token for a synthetic user. Mounted only when the demo
    issuer is enabled, which the shared profile refuses."""
    if demo_issuer is None or req.subject not in PEOPLE:
        raise HTTPException(status_code=404, detail="no such demo user")
    return {"access_token": demo_issuer.token(req.subject), "token_type": "Bearer",
            "expires_in": TOKEN_SECONDS}
