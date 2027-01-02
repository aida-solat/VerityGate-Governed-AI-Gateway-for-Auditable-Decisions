"""Synthetic tenants, people and evidence for the demo and integration profiles.

Everything here is invented. Both tenants have a `policy-002` for the same
domain with different rules, so a leak between them would be visible.
"""
from sqlalchemy.orm import Session

from .db import Tenant, bind_tenant, ledger_write
from .governance import ledger
from .rag.base import DocumentInput, EvidenceStore
from .schemas import RiskLevel
from .security.access import Classification, DomainRule, Role, TenantConfig
from .security.directory import put_member, put_tenant

ACME, BOREALIS = "acme-lending", "borealis-credit"

TENANTS = {
    ACME: ("Acme Lending (synthetic)", TenantConfig(
        domains={"default": DomainRule(), "underwriting": DomainRule(),
                 "logistics": DomainRule()},
        default_domain="default")),
    BOREALIS: ("Borealis Credit (synthetic)", TenantConfig(
        domains={"underwriting": DomainRule(min_risk=RiskLevel.medium)},
        default_domain="underwriting")),
}

R, C = Role, Classification
# subject -> [(tenant, roles, clearance, groups)]
PEOPLE: dict[str, list[tuple[str, list[Role], Classification, list[str]]]] = {
    "olivia": [(ACME, [R.operator], C.internal, [])],
    "ravi": [(ACME, [R.reviewer], C.restricted, ["credit-risk"])],
    "ana": [(ACME, [R.auditor], C.internal, [])],
    "adam": [(ACME, [R.admin], C.restricted, [])],
    "omar": [(BOREALIS, [R.operator], C.internal, [])],
    "rita": [(BOREALIS, [R.reviewer, R.operator], C.restricted, [])],
    "casey": [(ACME, [R.auditor], C.internal, []), (BOREALIS, [R.auditor], C.internal, [])],
}


def _doc(title, source, domain, text, classification=C.internal, groups=()):
    return DocumentInput(title=title, source=source, domain=domain, text=text,
                         classification=classification, groups=list(groups))


EVIDENCE: dict[str, dict[str, DocumentInput]] = {
    ACME: {
        "policy-001": _doc(
            "Debt-to-income limit", "credit_policy_v3", "underwriting",
            "Loan applications with a debt-to-income ratio above 0.43 require manual "
            "underwriter review before approval."),
        "policy-002": _doc(
            "Escalation of low scores", "credit_policy_v3", "underwriting",
            "Applicants with a credit score below 620 are classified as high risk and "
            "must be escalated to a senior underwriter."),
        "policy-090": _doc(
            "Exception committee", "credit_committee_minutes", "underwriting",
            "The exception committee may waive the escalation rule for applicants with "
            "verified collateral above 200 percent of the loan.",
            C.restricted, ["credit-risk"]),
        "med-001": _doc(
            "Cold chain range", "gdp_guidelines", "logistics",
            "Cold-chain medical shipments must remain between 2C and 8C; any excursion "
            "beyond 30 minutes requires quality hold and investigation."),
        "med-002": _doc(
            "Excursions above range", "gdp_guidelines", "logistics",
            "A temperature excursion above 8C invalidates the shipment unless a stability "
            "budget review confirms product integrity."),
    },
    BOREALIS: {
        "policy-002": _doc(
            "Escalation of low scores", "borealis_handbook", "underwriting",
            "Applicants with a credit score below 580 must be escalated to a senior "
            "underwriter at Borealis within two working days."),
    },
}


def seed(db: Session, store: EvidenceStore, issuer: str) -> None:
    """Idempotent. Needs a database role that may write `tenants`."""
    for tenant_id, (name, config) in TENANTS.items():
        bind_tenant(db, tenant_id)
        if db.get(Tenant, tenant_id) is None:
            with ledger_write(db):
                put_tenant(db, name, config)
                db.flush()
                for subject, memberships in PEOPLE.items():
                    for tenant, roles, clearance, groups in memberships:
                        if tenant == tenant_id:
                            put_member(db, issuer, subject, roles=roles, clearance=clearance,
                                       groups=groups, active=True)
                ledger.append(db, "genesis", {"note": "synthetic demo tenant"}, principal=None)
        elif (tenant_id, issuer) not in _issuers(db, tenant_id):
            raise RuntimeError("demo tenants were seeded for a different issuer")
        # Only what is missing, so PostgreSQL keeps later changes. The in-memory
        # store of the offline demo starts empty and loses them at a restart.
        known = {d.doc_id for d in store.documents(db, tenant_id)}
        for doc_id, document in EVIDENCE[tenant_id].items():
            if doc_id in known:
                continue
            prepared = store.prepare(document)
            with ledger_write(db):
                store.publish(db, tenant_id, doc_id, prepared)
    db.rollback()
    db.info.pop("tenant_id", None)


def _issuers(db: Session, tenant_id: str) -> set[tuple[str, str]]:
    from .security.directory import list_members
    return {(tenant_id, m.issuer) for m in list_members(db)}
