"""Test configuration.

The app is configured through the environment BEFORE it is imported, so tests
never touch a real database. Tests that use `pg_urls` or the `postgres` variant
of `ledger_db` run only when TEST_POSTGRES_URL is set: it must be a superuser
URL of an EMPTY, disposable database with pgvector available, because its
`public` schema is dropped. Redis tests need TEST_REDIS_URL. CI sets both.
"""
import asyncio
import os
import shutil
import sqlite3
import tempfile

_test_dir = tempfile.TemporaryDirectory(prefix="veritygate-tests-")
for _name in list(os.environ):
    if _name.startswith(("AUTH_", "OPENAI_", "ANTHROPIC_", "PROVIDER_", "CACHE_", "RETRIEVAL_")):
        del os.environ[_name]
os.environ.update(
    DATABASE_URL=f"sqlite:///{_test_dir.name}/app.db", REDIS_URL="", OTEL_ENABLED="false",
    USE_LLM_JUDGE="false", ENVIRONMENT="test", DEPLOYMENT_PROFILE="demo", PROVIDER_MODE="mock",
    MOCK_FAULT_PROVIDERS="true", PROVIDER_BACKOFF_SECONDS="0", METRICS_TOKEN="test-metrics-token-0123456789",
    DB_RUNTIME_ROLE="vg_test_app",
)

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import make_url, text
from sqlalchemy.orm import Session

from app import demo_data, migrate
from app.cache import DecisionCache
from app.config import Settings
from app.db import bind_identity, bind_tenant, make_engine
from app.demo_data import ACME, BOREALIS
from app.governance.policy import load_policies
from app.main import app
from app.providers.base import BaseProvider, ProviderProfile, ProviderResult
from app.providers.router import ProviderRouter
from app.rag.store import ReferenceStore
from app.security import directory
from app.security.access import Identity
from app.security.demo_issuer import ISSUER
from app.service import Gateway

GROUNDED = "Which applicants must be escalated to a senior underwriter?"
APP_PASSWORD = "test-only-password"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class As:
    """HTTP client acting as one synthetic user."""

    def __init__(self, client, subject, tenant=None):
        from app.api.deps import demo_issuer
        self._client = client
        self.headers = {"Authorization": f"Bearer {demo_issuer.token(subject)}"}
        if tenant:
            self.headers["X-VerityGate-Tenant"] = tenant

    def request(self, method, url, **kw):
        return self._client.request(method, url, headers=self.headers, **kw)

    def __getattr__(self, method):
        call = getattr(self._client, method)
        return lambda url, headers=None, **kw: call(
            url, headers={**self.headers, **(headers or {})}, **kw)


@pytest.fixture(scope="session")
def client():
    """Unauthenticated client. Use `as_user` for everything that needs a caller."""
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def as_user(client):
    return lambda subject, tenant=None: As(client, subject, tenant)


# --------------------------------------------------------------------------
# Databases
# --------------------------------------------------------------------------

@pytest.fixture(scope="session")
def sqlite_template():
    path = f"{_test_dir.name}/template.db"
    engine = make_engine(f"sqlite:///{path}")
    migrate.upgrade(engine)
    with Session(engine, autoflush=False) as db:
        demo_data.seed(db, ReferenceStore(), ISSUER)
    engine.dispose()
    return path


@pytest.fixture
def sqlite_url(sqlite_template, tmp_path):
    shutil.copy(sqlite_template, tmp_path / "test.db")
    return f"sqlite:///{tmp_path}/test.db"


def reset_postgres(url):
    """Empty schema plus the runtime role. Returns the URL the API would use."""
    engine = make_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        # Roles are shared by the whole server, and test shards run in parallel.
        conn.execute(text("SELECT pg_advisory_xact_lock(778)"))
        if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname='vg_test_app'")).scalar():
            conn.execute(text(f"CREATE ROLE vg_test_app LOGIN PASSWORD '{APP_PASSWORD}' "
                              "NOSUPERUSER NOBYPASSRLS"))
    engine.dispose()
    return make_url(url).set(username="vg_test_app", password=APP_PASSWORD) \
        .render_as_string(hide_password=False)


@pytest.fixture
def empty_postgres():
    url = os.environ.get("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL not set")
    return url, reset_postgres(url)


@pytest.fixture
def pg_urls(empty_postgres):
    """(owner URL, runtime URL) of a migrated database with the demo tenants."""
    engine = make_engine(empty_postgres[0])
    migrate.upgrade(engine)
    with Session(engine, autoflush=False) as db:
        demo_data.seed(db, ReferenceStore(), ISSUER)
    engine.dispose()
    return empty_postgres


class LedgerDb:
    """A seeded database, seen through the connection the API would use."""

    def __init__(self, url, owner_url):
        self.url, self.owner_url = url, owner_url
        self.engine = make_engine(url)
        self.owner = make_engine(owner_url)

    def session(self, tenant=ACME, subject="olivia"):
        db = Session(self.engine, autoflush=False, expire_on_commit=False)
        bind_identity(db, ISSUER, subject)
        if tenant:
            bind_tenant(db, tenant)
        return db

    def principal(self, subject="olivia", tenant=ACME):
        with self.session(None, subject) as db:
            return directory.resolve(db, Identity(ISSUER, subject), tenant)

    def tamper(self, sql, **params):
        """Edit as the database owner, outside the application and its keys."""
        if self.owner.dialect.name == "sqlite":
            con = sqlite3.connect(make_url(self.url).database)
            con.execute(sql, params)
            con.commit()
            con.close()
            return
        with self.owner.begin() as conn:
            conn.execute(text("SET LOCAL session_replication_role = replica"))
            conn.execute(text(sql), params)


@pytest.fixture(params=["sqlite", "postgres"])
def ledger_db(request):
    if request.param == "sqlite":
        url = request.getfixturevalue("sqlite_url")
        made = LedgerDb(url, url)
    else:
        owner_url, url = request.getfixturevalue("pg_urls")
        made = LedgerDb(url, owner_url)
    yield made
    made.engine.dispose()
    made.owner.dispose()


# --------------------------------------------------------------------------
# Gateway without HTTP
# --------------------------------------------------------------------------

@pytest.fixture
def db(sqlite_url):
    """Session of the demo operator of the Acme tenant."""
    made = LedgerDb(sqlite_url, sqlite_url)
    with made.session() as session:
        yield session
    made.engine.dispose()


@pytest.fixture
def operator(db):
    return directory.resolve(db, Identity(ISSUER, "olivia"), ACME)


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


def run_gateway(call):
    """Run Gateway.complete and return the response without the replay flag."""
    response, _ = asyncio.run(call)
    return response


def seeded_store():
    store = ReferenceStore()
    for tenant in (ACME, BOREALIS):
        for doc_id, document in demo_data.EVIDENCE[tenant].items():
            store.publish(None, tenant, doc_id, store.prepare(document))
    return store


@pytest.fixture
def make_gateway():
    """A gateway with live-mode rules and scripted providers. No network: the
    real adapters are replaced before any call."""

    def build(*providers, policies=None, store=None, cache=None, **overrides):
        settings = Settings(_env_file=None, **{
            "provider_mode": "live", "openai_api_key": "test-key", "environment": "test",
            "provider_backoff_seconds": 0, "mock_fault_providers": False, **overrides,
        })
        router = ProviderRouter(settings.model_copy(update={"judge_provider": ""}))
        router.settings = settings
        router.providers = {p.profile.name: p for p in providers}
        return Gateway(settings, router, store or seeded_store(),
                       cache or DecisionCache(settings.cache_similarity_threshold),
                       policies or load_policies(settings))

    return build
