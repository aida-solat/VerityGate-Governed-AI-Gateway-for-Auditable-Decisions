"""Tenant membership: who may act where, read on every request."""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.hashing import canonical_json
from ..db import Membership, Tenant, tenant_of
from .access import Classification, Identity, Principal, Role, TenantConfig


class AccessDenied(Exception):
    """The caller is authenticated but may not do this. `reason` is a stable,
    non-revealing label."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _principal(identity: Identity, member: Membership, tenant: Tenant) -> Principal:
    return Principal(
        identity=identity,
        tenant_id=tenant.tenant_id,
        roles=frozenset(Role(r) for r in json.loads(member.roles)),
        clearance=Classification(member.clearance).value,
        groups=tuple(json.loads(member.groups)),
        membership_version=member.version,
        tenant_version=tenant.version,
        tenant=TenantConfig.model_validate_json(tenant.config),
    )


def principals(db: Session, identity: Identity) -> list[Principal]:
    """Every active membership of this identity."""
    rows = db.execute(
        select(Membership, Tenant)
        .join(Tenant, Tenant.tenant_id == Membership.tenant_id)
        .where(Membership.issuer == identity.issuer, Membership.subject == identity.subject,
               Membership.active, Tenant.active)
        .order_by(Membership.tenant_id)
    ).all()
    return [_principal(identity, m, t) for m, t in rows if json.loads(m.roles)]


def resolve(db: Session, identity: Identity, requested_tenant: str | None) -> Principal:
    """The header selects among memberships the server already holds. A tenant
    that does not exist and one the caller is not in look the same."""
    found = principals(db, identity)
    if requested_tenant is not None:
        for principal in found:
            if principal.tenant_id == requested_tenant:
                return principal
        raise AccessDenied("not_a_member")
    if not found:
        raise AccessDenied("not_a_member")
    if len(found) > 1:
        raise AccessDenied("tenant_required")
    return found[0]


def still_authorized(db: Session, principal: Principal) -> bool:
    """Re-read inside the ledger transaction, just before an answer is released."""
    db.expire_all()
    return any(
        p.tenant_id == principal.tenant_id
        and p.membership_version == principal.membership_version
        and p.tenant_version == principal.tenant_version
        for p in principals(db, principal.identity)
    )


def recheck(db: Session, principal: Principal) -> None:
    """Call first inside `ledger_write`. Waiting for the lock, or slow work
    before it, leaves time for this member's access to be withdrawn."""
    if not still_authorized(db, principal):
        raise AccessDenied("authorization_changed")


def tenant_names(db: Session, tenant_ids: list[str]) -> dict[str, str]:
    return dict(db.execute(select(Tenant.tenant_id, Tenant.name)
                           .where(Tenant.tenant_id.in_(tenant_ids))).tuples().all())


def list_members(db: Session) -> list[Membership]:
    return list(db.execute(
        select(Membership).where(Membership.tenant_id == tenant_of(db))
        .order_by(Membership.subject)
    ).scalars())


def put_member(db: Session, issuer: str, subject: str, *, roles: list[Role],
               clearance: Classification, groups: list[str], active: bool) -> Membership:
    """Create or replace a membership. Call inside `ledger_write`."""
    tenant_id = tenant_of(db)
    member = db.get(Membership, (tenant_id, issuer, subject), populate_existing=True)
    if member is None:
        member = Membership(tenant_id=tenant_id, issuer=issuer, subject=subject, version=0)
        db.add(member)
    member.roles = canonical_json(sorted({r.value for r in roles}))
    member.clearance = clearance.value
    member.groups = canonical_json(sorted(set(groups)))
    member.active = active
    member.version += 1
    member.updated_at = datetime.utcnow()
    return member


def put_tenant(db: Session, name: str, config: TenantConfig) -> Tenant:
    """Create or reconfigure the session's tenant. Operator tooling only: the
    API's database role cannot write this table."""
    tenant = db.get(Tenant, tenant_of(db), populate_existing=True)
    if tenant is None:
        tenant = Tenant(tenant_id=tenant_of(db), active=True, version=0)
        db.add(tenant)
    tenant.name = name
    tenant.config = canonical_json(config.model_dump(mode="json"))
    tenant.version += 1
    return tenant
