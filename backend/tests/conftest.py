"""Test configuration.

Point the ledger at a throwaway SQLite file BEFORE the app is imported, so
tests never touch the dev database. config.get_settings() is cached, so the
env var must be set at collection time (which conftest guarantees).

Tests that use the `ledger_engine` fixture also run on PostgreSQL when
TEST_POSTGRES_URL is set (the `public` schema of that database is dropped), and
the Redis adapter is tested when TEST_REDIS_URL is set. CI sets both.
"""
import os
import tempfile

_test_dir = tempfile.TemporaryDirectory(prefix="veritygate-tests-")
os.environ["DATABASE_URL"] = f"sqlite:///{_test_dir.name}/ledger.db"
os.environ.update(OPENAI_API_KEY="", ANTHROPIC_API_KEY="", REDIS_URL="",
                  OTEL_ENABLED="false", USE_LLM_JUDGE="false", ENVIRONMENT="test",
                  PROVIDER_MODE="mock", MOCK_FAULT_PROVIDERS="true",
                  PROVIDER_BACKOFF_SECONDS="0")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.cache import DecisionCache
from app.config import Settings
from app.db import init_db, make_engine
from app.governance.policy import load_policies
from app.main import app
from app.providers.base import BaseProvider, ProviderProfile, ProviderResult
from app.providers.router import ProviderRouter
from app.rag.retriever import Retriever
from app.rag.store import seed_demo_store
from app.service import Gateway

GROUNDED = "Which applicants must be escalated to a senior underwriter?"


@pytest.fixture(scope="session")
def client():
    init_db()
    with TestClient(app) as c:
        yield c


@pytest.fixture(params=["sqlite", "postgres"])
def ledger_engine(request, tmp_path):
    if request.param == "sqlite":
        engine = make_engine(f"sqlite:///{tmp_path}/ledger.db")
    else:
        url = os.environ.get("TEST_POSTGRES_URL")
        if not url:
            pytest.skip("TEST_POSTGRES_URL not set")
        engine = make_engine(url)
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
    yield engine
    engine.dispose()


@pytest.fixture
def ledger_sessions(ledger_engine):
    init_db(ledger_engine)
    return sessionmaker(bind=ledger_engine, autoflush=False, expire_on_commit=False)


@pytest.fixture
def db(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/gateway.db")
    init_db(engine)
    with sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)() as session:
        yield session
    engine.dispose()


class ScriptedProvider(BaseProvider):
    """Plays back a list of answers and exceptions; repeats the last one."""

    def __init__(self, name, *script, quality=0.9, cost=0.1):
        self.model = f"{name}-model"
        self.script = list(script)
        self.calls = []
        self.profile = ProviderProfile(name=name, relative_cost=cost, avg_latency_ms=1.0,
                                       quality=quality)

    async def complete(self, prompt, context=""):
        self.calls.append((prompt, context))
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step = await step()
        return ProviderResult(text=step, provider=self.profile.name, cost_usd=0.001,
                              latency_ms=1.0, tokens=1)


@pytest.fixture
def make_gateway():
    """A gateway with live-mode rules and scripted providers. No network: the
    real adapters are replaced before any call."""

    def build(*providers, policies=None, **overrides):
        settings = Settings(_env_file=None, **{
            "provider_mode": "live", "openai_api_key": "test-key", "environment": "test",
            "provider_backoff_seconds": 0, "mock_fault_providers": False, **overrides,
        })
        router = ProviderRouter(settings.model_copy(update={"judge_provider": ""}))
        router.settings = settings
        router.providers = {p.profile.name: p for p in providers}
        return Gateway(settings, router, Retriever(seed_demo_store()),
                       DecisionCache(settings.cache_similarity_threshold),
                       policies or load_policies(settings))

    return build
