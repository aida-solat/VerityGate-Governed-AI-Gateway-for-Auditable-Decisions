"""Idempotency claims record which acquisition holds them.

Existing rows stay as they are, without an owner. Completed ones still replay.
Open ones cannot be finished by anyone and free their key when the lease ends.
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The API's role already has table-wide rights and the row policy applies.
    op.add_column("idempotency_keys", sa.Column("owner", sa.String(32), nullable=True))


def downgrade() -> None:
    raise NotImplementedError("restore a backup instead")
