"""Roles, permissions and the request principal.

A token proves who the caller is. What they may do comes from the `memberships`
table. Nothing a client sends can add a tenant, role, clearance or group.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

from ..core.hashing import stable_hash
from ..schemas.enums import RiskLevel


class Role(str, Enum):
    operator = "operator"  # asks questions, reads the outcome of their own
    reviewer = "reviewer"  # opens withheld answers and decides on them
    auditor = "auditor"    # reads and verifies the tenant's ledger
    admin = "admin"        # manages members and evidence


class Permission(str, Enum):
    complete = "completion:create"
    own_decisions = "decision:read_own"
    review = "review:decide"
    review_notes = "review:read_note"
    ledger = "ledger:read"
    policies = "policy:read"
    evidence_read = "evidence:read"
    evidence_manage = "evidence:manage"
    members_manage = "member:manage"
    profile = "profile:read"


_EVERYONE = {Permission.policies, Permission.profile}
ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.operator: frozenset(_EVERYONE | {Permission.complete, Permission.own_decisions}),
    Role.reviewer: frozenset(_EVERYONE | {Permission.review, Permission.review_notes}),
    Role.auditor: frozenset(_EVERYONE | {Permission.ledger, Permission.review_notes}),
    Role.admin: frozenset(_EVERYONE | {Permission.members_manage, Permission.evidence_manage,
                                       Permission.evidence_read}),
}


class Classification(int, Enum):
    """Document sensitivity. A member sees documents up to their clearance."""
    public = 0
    internal = 1
    restricted = 2


class DomainRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    # Requests below this level are raised to it. Set `high` for a workflow in
    # which every request is a decision.
    min_risk: RiskLevel = RiskLevel.low
    # Only members in one of these groups may work in the domain. Empty = all.
    # This binds a person or service account to its workflow.
    groups: list[str] = Field(default_factory=list, max_length=20)


class TenantConfig(BaseModel):
    """Operator-managed tenant settings, stored with the tenant."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    domains: dict[str, DomainRule]            # anything else is refused
    default_domain: str | None = None         # used when a request names none
    approved_providers: list[str] | None = None  # narrows each policy's own list
    requests_per_minute: int = Field(120, ge=1)
    requests_per_day: int = Field(10_000, ge=1)
    max_concurrent: int = Field(8, ge=1)


@dataclass(frozen=True)
class Identity:
    """A verified token. Says nothing about tenants or roles."""
    issuer: str
    subject: str


@dataclass(frozen=True)
class AccessScope:
    """What retrieval may look at."""
    tenant_id: str
    domains: tuple[str, ...]
    clearance: int
    groups: tuple[str, ...]


@dataclass(frozen=True)
class Principal:
    identity: Identity
    tenant_id: str
    roles: frozenset[Role]
    clearance: int
    groups: tuple[str, ...]
    membership_version: int
    tenant_version: int
    tenant: TenantConfig

    @property
    def permissions(self) -> frozenset[Permission]:
        return frozenset().union(*(ROLE_PERMISSIONS[r] for r in self.roles))

    @property
    def domains(self) -> tuple[str, ...]:
        """The tenant's domains that this member may work in."""
        return tuple(sorted(
            name for name, rule in self.tenant.domains.items()
            if not rule.groups or set(rule.groups) & set(self.groups)))

    @property
    def scope(self) -> AccessScope:
        return AccessScope(self.tenant_id, self.domains, self.clearance, self.groups)

    @property
    def authz_version(self) -> str:
        """Changes with any change to this member's or tenant's access. Part of
        the cache scope, so results from before the change stop matching."""
        return stable_hash([
            self.tenant_id, sorted(r.value for r in self.roles), self.clearance,
            sorted(self.groups), self.tenant_version,
        ])[:16]

    def actor(self) -> dict:
        """Snapshot for ledger events."""
        return {"issuer": self.identity.issuer, "subject": self.identity.subject,
                "roles": sorted(r.value for r in self.roles),
                "membership_version": self.membership_version}


RISK_ORDER = (RiskLevel.low, RiskLevel.medium, RiskLevel.high)


def highest_risk(*levels: RiskLevel) -> RiskLevel:
    return max(levels, key=RISK_ORDER.index)
