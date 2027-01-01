"""Alembic environment. Always runs on a connection supplied by app.migrate."""
from alembic import context

from app.db import Base

connection = context.config.attributes["connection"]
context.configure(connection=connection, target_metadata=Base.metadata)
context.run_migrations()
