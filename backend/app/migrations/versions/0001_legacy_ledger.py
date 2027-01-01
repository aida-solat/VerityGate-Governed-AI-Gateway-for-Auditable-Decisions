"""Global ledger tables of v0.1.0 to 1.3.0-dev.

Databases created by those versions already have them. Nothing in an existing
table is altered: these are kept as a read-only archive.
"""
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "decisions" not in existing:
        op.create_table(
            "decisions",
            sa.Column("decision_id", sa.String(), primary_key=True),
            *(sa.Column(n, sa.String(), nullable=False, index=True)
              for n in ("status", "gate_status", "risk_level")),
            sa.Column("provider", sa.String(), nullable=False),
            sa.Column("domain", sa.String()),
            *(sa.Column(n, sa.String(), nullable=False)
              for n in ("prompt", "output", "evidence", "input_hash", "evidence_hash",
                        "output_hash", "decision_hash")),
            sa.Column("prev_hash", sa.String()),
            *(sa.Column(n, sa.Float(), nullable=False)
              for n in ("faithfulness", "citation_coverage", "policy_score", "cost_usd",
                        "latency_ms")),
            sa.Column("cached", sa.Boolean(), nullable=False),
            *(sa.Column(n, sa.String()) for n in ("reviewer", "review_decision", "review_note")),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("reviewed_at", sa.DateTime()),
        )
    if "ledger_events" not in existing:
        op.create_table(
            "ledger_events",
            sa.Column("seq", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("event_type", sa.String(), nullable=False, index=True),
            sa.Column("decision_id", sa.String(), index=True),
            sa.Column("created_at", sa.String(), nullable=False),
            sa.Column("payload", sa.String(), nullable=False),
            sa.Column("prev_hash", sa.String(), nullable=False, unique=True),
            sa.Column("event_hash", sa.String(), nullable=False, unique=True),
        )


def downgrade() -> None:
    raise NotImplementedError("restore a backup instead")
