"""PostgreSQL row-level security helpers for migrations."""
import os
import re

import sqlalchemy as sa
from alembic import op

TENANT_MATCH = "tenant_id = current_setting('app.tenant_id', true)"


def is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def runtime_role() -> str:
    """The role the API connects as. It must exist already: creating logins is
    the operator's job (see infra/postgres/init-roles.sh)."""
    role = os.environ.get("DB_RUNTIME_ROLE", "veritygate_app")
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", role):
        raise ValueError("DB_RUNTIME_ROLE must be a plain lowercase identifier")
    if not op.get_bind().execute(
        sa.text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}
    ).scalar():
        raise RuntimeError(f"role {role} does not exist; create it before migrating")
    return role


def protect(table: str, grants: str) -> None:
    """Only rows of the bound tenant exist, even for the table's owner. With no
    tenant bound the setting is null or empty, so nothing matches."""
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON {table} "
               f"USING ({TENANT_MATCH}) WITH CHECK ({TENANT_MATCH})")
    op.execute(f"GRANT {grants} ON {table} TO {runtime_role()}")
