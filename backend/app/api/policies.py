from fastapi import APIRouter, Depends, HTTPException

from ..schemas import DomainPolicy
from ..security.access import Permission
from ..service import Gateway
from .deps import RequestContext, authorize, get_gateway

router = APIRouter(prefix="/policies", tags=["policies"])
reader = authorize(Permission.policies)


@router.get("", response_model=list[DomainPolicy])
def list_policies(ctx: RequestContext = Depends(reader),
                  gateway: Gateway = Depends(get_gateway)) -> list[DomainPolicy]:
    """Policies of the domains this tenant has."""
    return [p for p in gateway.policies.all() if p.domain in ctx.principal.tenant.domains]


@router.get("/{domain}", response_model=DomainPolicy)
def get_policy(domain: str, ctx: RequestContext = Depends(reader),
               gateway: Gateway = Depends(get_gateway)) -> DomainPolicy:
    policy = gateway.policies.find(domain)
    if policy is None or domain not in ctx.principal.tenant.domains:
        raise HTTPException(status_code=404, detail="no such domain")
    return policy
