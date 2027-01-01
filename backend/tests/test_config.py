"""Provider mode must be explicit: mock and live are never mixed by accident."""
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.providers.errors import ProviderSelectionError
from app.providers.router import ProviderRouter
from app.schemas import RiskLevel


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("PROVIDER_MODE", "MOCK_FAULT_PROVIDERS", "ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)


def settings(**values):
    return Settings(_env_file=None, **values)


def test_no_configuration_means_mock_mode():
    router = ProviderRouter(settings())
    assert router.mode == "mock" and list(router.providers) == ["mock"]


def test_key_without_explicit_mode_refuses_to_start():
    with pytest.raises(ValidationError, match="PROVIDER_MODE is not"):
        settings(openai_api_key="k")


def test_key_from_environment_without_mode_refuses_to_start(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    with pytest.raises(ValidationError, match="PROVIDER_MODE is not"):
        settings()
    monkeypatch.setenv("PROVIDER_MODE", "live")
    assert settings().provider_mode == "live"


def test_live_mode_without_key_refuses_to_start():
    with pytest.raises(ValidationError, match="requires OPENAI_API_KEY"):
        settings(provider_mode="live")


@pytest.mark.parametrize("environment", ["production", "Production", "prod"])
def test_production_never_runs_on_the_mock(environment):
    with pytest.raises(ValidationError, match="requires PROVIDER_MODE=live"):
        settings(**{**SHARED, "environment": environment})


@pytest.mark.parametrize("strategy", ["risk", "cost", "latency", "quality"])
@pytest.mark.parametrize("risk", list(RiskLevel))
def test_live_routing_never_selects_the_mock(strategy, risk):
    # v1.2.1 sent low-risk live traffic to the mock because it was cheapest.
    router = ProviderRouter(settings(provider_mode="live", openai_api_key="k",
                                     routing_strategy=strategy))
    assert "mock" not in router.providers
    assert router.select(risk).profile.name == "openai"
    with pytest.raises(ProviderSelectionError):
        router.select(risk, forced="mock")


def test_mock_mode_ignores_keys_when_explicit():
    router = ProviderRouter(settings(provider_mode="mock", openai_api_key="k"))
    assert list(router.providers) == ["mock"]


def test_unknown_forced_provider_is_rejected():
    router = ProviderRouter(settings(provider_mode="live", openai_api_key="k"))
    for name in ("antropic", ""):
        with pytest.raises(ProviderSelectionError, match="not configured"):
            router.select(RiskLevel.high, forced=name)


def test_fault_providers_are_never_routed_to():
    router = ProviderRouter(settings(mock_fault_providers=True, provider_failover=True))
    for risk in RiskLevel:
        assert [p.profile.name for p in router.plan(risk)] == ["mock"]
    with pytest.raises(ValidationError, match="MOCK_FAULT_PROVIDERS"):
        settings(provider_mode="live", openai_api_key="k", mock_fault_providers=True)


def test_unknown_judge_provider_refuses_to_start():
    with pytest.raises(ValueError, match="JUDGE_PROVIDER"):
        ProviderRouter(settings(judge_provider="nope"))


@pytest.mark.parametrize("values", [
    {"routing_strategy": "chepaest"},
    {"min_faithfulness": float("nan")},
    {"min_policy_score": 1.5},
    {"cache_similarity_threshold": float("inf")},
    {"cache_ttl_seconds": 0},
    {"provider_timeout_seconds": 0},
    {"provider_max_retries": 50},
])
def test_invalid_settings_refuse_to_start(values):
    with pytest.raises(ValidationError):
        settings(**values)


def test_unknown_forced_provider_over_http(as_user):
    before = len(as_user("ana").get("/ledger/events").json())
    r = as_user("olivia").post("/ai/complete", json={"prompt": "hi", "provider": "gpt5"})
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "provider_selection"
    assert len(as_user("ana").get("/ledger/events").json()) == before


def test_profile_reports_provider_mode(as_user):
    assert as_user("olivia").get("/me").json()["provider_mode"] == "mock"


# --- Deployment profiles ---------------------------------------------------

SHARED = dict(
    deployment_profile="shared", auth_issuer="https://id.example.com",
    auth_jwks_url="https://id.example.com/jwks.json", redis_url="redis://redis:6379/0",
    database_url="postgresql+psycopg://vg_app:n0t-a-default@db/vg", retrieval_backend="postgres",
)


def test_a_complete_shared_configuration_is_accepted():
    assert settings(**SHARED).uses_demo_issuer is False


@pytest.mark.parametrize("change,message", [
    ({"auth_issuer": ""}, "AUTH_ISSUER"),
    ({"auth_issuer": "http://id.example.com"}, "https URL"),
    ({"auth_jwks_url": ""}, "exactly one"),
    ({"auth_jwks_url": "http://id.example.com/jwks"}, "must use https"),
    ({"auth_jwks_file": "/keys.json"}, "exactly one"),
    ({"auth_algorithms": "HS256"}, "asymmetric"),
    ({"auth_algorithms": "RS256,none"}, "asymmetric"),
    ({"auth_algorithms": ""}, "asymmetric"),
    ({"demo_issuer": True}, "demo token issuer"),
    ({"cors_allow_origins": "https://a.example,*"}, "explicit origins"),
    ({"database_url": "sqlite:///x.db"}, "requires PostgreSQL"),
    ({"database_url": "postgresql+psycopg://a:veritygate@db/vg"}, "default password"),
    ({"database_url": "postgresql+psycopg://a@db/vg"}, "default password"),
    ({"retrieval_backend": "reference"}, "RETRIEVAL_BACKEND"),
    ({"redis_url": ""}, "REDIS_URL"),
    ({"mock_fault_providers": True}, "MOCK_FAULT_PROVIDERS"),
    ({"metrics_token": "short"}, "METRICS_TOKEN"),
])
def test_unsafe_shared_configuration_refuses_to_start(change, message):
    with pytest.raises(ValidationError, match=message):
        settings(**{**SHARED, **change})


def test_production_requires_the_shared_profile():
    with pytest.raises(ValidationError, match="DEPLOYMENT_PROFILE=shared"):
        settings(environment="production", provider_mode="live", openai_api_key="k")
