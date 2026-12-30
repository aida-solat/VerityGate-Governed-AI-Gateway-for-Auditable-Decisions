"""Test configuration.

Point the ledger at a throwaway SQLite file BEFORE the app is imported, so
tests never touch the dev database. config.get_settings() is cached, so the
env var must be set at collection time (which conftest guarantees).
"""
import os
import tempfile

_test_dir = tempfile.TemporaryDirectory(prefix="veritygate-tests-")
os.environ["DATABASE_URL"] = f"sqlite:///{_test_dir.name}/ledger.db"
os.environ.update(OPENAI_API_KEY="", ANTHROPIC_API_KEY="", REDIS_URL="",
                  OTEL_ENABLED="false", USE_LLM_JUDGE="false")

import pytest
from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app


@pytest.fixture(scope="session")
def client():
    init_db()
    with TestClient(app) as c:
        yield c
