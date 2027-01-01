"""Schema migrations and the checks the API makes before serving.

    python -m app.migrate            upgrade the database in MIGRATION_DATABASE_URL
                                     (or DATABASE_URL) to the current schema

On PostgreSQL run it as the schema owner, never as the API's own role. Back up
first: migrations only add tables and columns, but there is no downgrade.
"""
from __future__ import annotations

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text

from .db import Base, make_engine

LEGACY_TABLES = {"decisions", "ledger_events"}
_MIGRATION_LOCK = 0x56474D47  # "VGMG"


class UnsafeDatabase(RuntimeError):
    """The database would not enforce what the configuration promises."""


def _config() -> Config:
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).parent / "migrations").replace("%", "%%"))
    return config


def upgrade(engine: Engine) -> None:
    """Idempotent. Replicas starting together wait for each other."""
    options = {"vg_ledger_write": True} if engine.dialect.name == "sqlite" else {}
    with engine.connect().execution_options(**options) as conn, conn.begin():
        if engine.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _MIGRATION_LOCK})
        config = _config()
        config.attributes["connection"] = conn
        command.upgrade(config, "head")


def schema_is_current(engine: Engine) -> bool:
    with engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    return current == ScriptDirectory.from_config(_config()).get_current_head()


def tenant_tables(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        # The catalog, not information_schema, which hides tables this role has
        # no rights on.
        return set(conn.execute(text(
            "SELECT t.relname FROM pg_attribute a JOIN pg_class t ON t.oid = a.attrelid "
            "WHERE a.attname = 'tenant_id' AND NOT a.attisdropped AND t.relkind = 'r' "
            "AND t.relnamespace = current_schema()::regnamespace")).scalars())


def check_runtime_security(engine: Engine) -> None:
    """Refuse to serve if this connection could bypass row-level security."""
    with engine.connect() as conn:
        role = conn.execute(text(
            "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )).one()
        if role.rolsuper or role.rolbypassrls:
            raise UnsafeDatabase(f"database role {role.rolname} bypasses row-level security")
        expected = {t.name for t in Base.metadata.sorted_tables} - LEGACY_TABLES
        rows = {r.relname: r for r in conn.execute(text(
            "SELECT relname, relrowsecurity, relforcerowsecurity, "
            "pg_has_role(current_user, relowner, 'MEMBER') AS owned "
            "FROM pg_class WHERE relkind = 'r' AND relnamespace = current_schema()::regnamespace"
        ))}
    for name in sorted(expected | (tenant_tables(engine) - LEGACY_TABLES)):
        row = rows.get(name)
        if row is None:
            raise UnsafeDatabase(f"table {name} is missing")
        if row.owned:
            raise UnsafeDatabase(f"database role {role.rolname} owns {name}")
        if not (row.relrowsecurity and row.relforcerowsecurity):
            raise UnsafeDatabase(f"row-level security is not forced on {name}")


if __name__ == "__main__":
    from .config import get_settings

    target = make_engine(os.environ.get("MIGRATION_DATABASE_URL") or get_settings().database_url)
    upgrade(target)
    print(f"schema is current: {schema_is_current(target)}")
