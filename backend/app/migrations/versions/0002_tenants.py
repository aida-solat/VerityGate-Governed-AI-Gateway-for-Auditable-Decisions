"""Tenants, memberships, per-tenant ledger, separated content, idempotency keys."""
import sqlalchemy as sa
from alembic import op

from app.migrations import rls

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TENANT = sa.String(64)
TENANT_FK = lambda: sa.ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"])  # noqa: E731


def _text(*names, nullable=False):
    return [sa.Column(n, sa.String(), nullable=nullable) for n in names]


def upgrade() -> None:
    op.create_table(
        "tenants",
        sa.Column("tenant_id", TENANT, primary_key=True),
        *_text("name", "config"),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
    )
    op.create_table(
        "memberships",
        sa.Column("tenant_id", TENANT, primary_key=True),
        sa.Column("issuer", sa.String(255), primary_key=True),
        sa.Column("subject", sa.String(255), primary_key=True),
        *_text("roles", "groups"),
        sa.Column("clearance", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        TENANT_FK(),
    )
    op.create_index("ix_memberships_identity", "memberships", ["issuer", "subject"])
    op.create_table(
        "tenant_events",
        sa.Column("tenant_id", TENANT, primary_key=True),
        sa.Column("seq", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("decision_id", sa.String(64)),
        sa.Column("created_at", sa.String(40), nullable=False),
        *_text("envelope"),
        sa.Column("prev_hash", sa.String(64), nullable=False),
        sa.Column("event_hash", sa.String(64), nullable=False),
        TENANT_FK(),
        sa.UniqueConstraint("tenant_id", "prev_hash", name="uq_tenant_events_prev"),
        sa.UniqueConstraint("tenant_id", "event_hash", name="uq_tenant_events_hash"),
    )
    op.create_index("ix_tenant_events_decision", "tenant_events", ["tenant_id", "decision_id"])
    op.create_table(
        "tenant_decisions",
        sa.Column("tenant_id", TENANT, primary_key=True),
        sa.Column("decision_id", sa.String(64), primary_key=True),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("requester_issuer", sa.String(255), nullable=False),
        sa.Column("requester_subject", sa.String(255), nullable=False),
        *_text("domain", "provider"),
        sa.Column("requested_risk", sa.String(10), nullable=False),
        sa.Column("risk_level", sa.String(10), nullable=False),
        sa.Column("gate_status", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        *(sa.Column(n, sa.Float(), nullable=False)
          for n in ("faithfulness", "citation_coverage", "policy_score", "cost_usd",
                    "latency_ms")),
        sa.Column("cached", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.String(40), nullable=False),
        sa.Column("reviewer_subject", sa.String(255)),
        sa.Column("review_action", sa.String(20)),
        sa.Column("reviewed_at", sa.String(40)),
        sa.ForeignKeyConstraint(["tenant_id", "seq"],
                                ["tenant_events.tenant_id", "tenant_events.seq"]),
    )
    op.create_index("ix_tenant_decisions_status", "tenant_decisions", ["tenant_id", "status"])
    op.create_index("ix_tenant_decisions_requester", "tenant_decisions",
                    ["tenant_id", "requester_subject"])
    op.create_table(
        "decision_content",
        sa.Column("tenant_id", TENANT, primary_key=True),
        sa.Column("decision_id", sa.String(64), primary_key=True),
        *_text("prompt", "output", "citations", "review_note", "corrected_output",
               nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "decision_id"],
            ["tenant_decisions.tenant_id", "tenant_decisions.decision_id"]),
    )
    op.create_table(
        "idempotency_keys",
        sa.Column("tenant_id", TENANT, primary_key=True),
        sa.Column("subject_hash", sa.String(64), primary_key=True),
        sa.Column("key_hash", sa.String(64), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("decision_id", sa.String(64)),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        TENANT_FK(),
    )
    if not rls.is_postgres():
        return

    role = rls.runtime_role()
    schema = op.get_bind().execute(sa.text("SELECT quote_ident(current_schema())")).scalar()
    op.execute(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
    # PostgreSQL only warns when a grant has no effect.
    if not op.get_bind().execute(
        sa.text("SELECT has_schema_privilege(:r, current_schema(), 'USAGE')"), {"r": role}
    ).scalar():
        raise RuntimeError(f"role {role} may not use schema {schema}; as a superuser run: "
                           f"GRANT USAGE ON SCHEMA {schema} TO {role}")
    op.execute(f"GRANT SELECT ON alembic_version TO {role}")
    # Membership is read before a tenant is chosen, so a member may also see
    # their own rows, and the tenants those rows name.
    own = ("issuer = current_setting('app.issuer', true) "
           "AND subject = current_setting('app.subject', true)")
    rls.protect("memberships", "SELECT, INSERT, UPDATE")
    op.execute(f"CREATE POLICY own_membership ON memberships FOR SELECT USING ({own})")
    rls.protect("tenants", "SELECT")
    op.execute("CREATE POLICY own_tenants ON tenants FOR SELECT USING "
               f"(tenant_id IN (SELECT tenant_id FROM memberships WHERE {own}))")
    rls.protect("tenant_events", "SELECT, INSERT")
    rls.protect("tenant_decisions",
                "SELECT, INSERT, UPDATE (status, reviewer_subject, review_action, reviewed_at)")
    rls.protect("decision_content",
                "SELECT, INSERT, UPDATE (review_note, corrected_output)")
    rls.protect("idempotency_keys", "SELECT, INSERT, UPDATE, DELETE")


def downgrade() -> None:
    raise NotImplementedError("restore a backup instead")
