from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Score = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
ASYMMETRIC_ALGORITHMS = frozenset({"RS256", "PS256", "ES256", "ES384", "EdDSA"})
_DEFAULT_PASSWORDS = {"", "veritygate", "postgres", "password", "changeme", "admin"}


class Settings(BaseSettings):
    """Central configuration, validated at startup.

    With no configuration at all, VerityGate runs as an offline demo: mock
    provider, local SQLite, synthetic tenants and an in-memory token issuer.
    Combinations that would be ambiguous or unsafe refuse to start.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "VerityGate"
    environment: str = "development"

    # demo         offline, synthetic tenants, demo token issuer, SQLite allowed
    # integration  the real PostgreSQL stack on one machine, demo issuer allowed
    # shared       anything other people can reach: no demo features at all
    deployment_profile: Literal["demo", "integration", "shared"] = "demo"
    # Separates Redis keys of deployments that share a server.
    deployment_id: str = Field("local", pattern=r"^[a-z0-9-]{1,40}$")

    # --- Identity --- every application route needs a token in every profile
    auth_issuer: str = ""
    auth_audience: str = "veritygate-api"
    auth_algorithms: str = "RS256,ES256"
    auth_jwks_url: str = ""
    auth_jwks_file: str = ""
    # Mints tokens for the synthetic users. None = on in the demo profile only.
    demo_issuer: bool | None = None
    # Browsers reach the API through the dashboard's own origin, so no other
    # origin needs access by default.
    cors_allow_origins: str = ""
    # Bearer token for /metrics. Empty = the endpoint does not exist.
    metrics_token: str = ""

    database_url: str = "sqlite:///./veritygate.db"

    # --- Providers ---
    # mock: only the offline mock provider exists. live: only providers with a
    # configured key exist. The two are never mixed.
    provider_mode: Literal["mock", "live"] = "mock"
    routing_strategy: Literal["cost", "latency", "quality", "risk"] = "risk"

    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5-6"

    # List prices in USD per million tokens, used only for the recorded cost
    # estimate. Update them together with the model names.
    openai_input_usd_per_mtok: float = Field(0.15, ge=0, allow_inf_nan=False)
    openai_output_usd_per_mtok: float = Field(0.60, ge=0, allow_inf_nan=False)
    anthropic_input_usd_per_mtok: float = Field(2.00, ge=0, allow_inf_nan=False)
    anthropic_output_usd_per_mtok: float = Field(10.00, ge=0, allow_inf_nan=False)

    # Bounds on provider calls. The provider deadline covers every attempt,
    # backoff and failover of one stage (generation, or the judge).
    provider_timeout_seconds: float = Field(30.0, gt=0, le=300, allow_inf_nan=False)
    provider_max_retries: int = Field(1, ge=0, le=5)
    provider_backoff_seconds: float = Field(0.25, ge=0, le=10, allow_inf_nan=False)
    provider_deadline_seconds: float = Field(60.0, gt=0, le=900, allow_inf_nan=False)

    # The whole completion: queue, retrieval, generation and judge together.
    request_deadline_seconds: float = Field(90.0, gt=0, le=900, allow_inf_nan=False)

    # Circuit breaker per provider and model: open after this many failures in
    # a row within the window, and probe again after the cooldown.
    breaker_threshold: int = Field(5, ge=1, le=1000)
    breaker_window_seconds: float = Field(60.0, gt=0, allow_inf_nan=False)
    breaker_cooldown_seconds: float = Field(30.0, gt=0, allow_inf_nan=False)

    # Concurrent completions in this process. Tenants have their own share and
    # request rates in their configuration.
    max_concurrent_completions: int = Field(16, ge=1, le=1000)
    max_queued_completions: int = Field(32, ge=0, le=10_000)
    max_queue_seconds: float = Field(5.0, gt=0, le=60, allow_inf_nan=False)

    # Failover sends the prompt and evidence to a second vendor, so it is
    # opt-in and further limited by each policy's `approved_providers`.
    provider_failover: bool = False

    # Registers `mock-unavailable` and `mock-timeout` for demonstrations.
    mock_fault_providers: bool = False

    # Evaluation thresholds (0..1): baseline used only if no default.yaml exists.
    min_faithfulness: Score = 0.6
    min_citation_coverage: Score = 0.5
    min_policy_score: Score = 0.7

    # LLM-as-judge. Unusable verdicts fall back to the heuristic evaluator, and
    # the reason is recorded on the evaluation. An empty judge provider means
    # the generating provider also judges its own answer.
    use_llm_judge: bool = False
    judge_provider: str = ""

    # --- Decision cache --- (Redis when REDIS_URL is set, else process memory)
    cache_enabled: bool = True
    cache_ttl_seconds: int = Field(3600, gt=0)
    cache_max_entries: int = Field(1000, gt=0)  # in-memory adapter only
    # Applies only where a policy opts in to semantic matching (low risk only).
    cache_similarity_threshold: float = Field(0.92, gt=0.0, le=1.0, allow_inf_nan=False)
    redis_url: str = ""

    # How long an append waits for the ledger writer lock before failing closed.
    ledger_lock_timeout_seconds: float = Field(15.0, gt=0, le=120, allow_inf_nan=False)

    # Directory where the external signer publishes checkpoints and trust.json.
    # The API needs read access only, and must never hold the signing key.
    checkpoint_dir: str = ""
    # Above 0: refuse completions once an event has waited this long for a
    # checkpoint, or if the newest checkpoint does not match the ledger.
    checkpoint_max_age_seconds: int = Field(0, ge=0)

    # OpenTelemetry
    otel_enabled: bool = False
    otel_exporter_endpoint: str = "http://localhost:4317"
    otel_service_name: str = "veritygate-backend"

    # --- Evidence ---
    # reference: small in-memory keyword store for the demo and tests.
    # postgres: persistent lexical + dense retrieval (pgvector).
    retrieval_backend: Literal["reference", "postgres"] = "reference"
    models_dir: str = "../.models"
    reranker_enabled: bool = True
    retrieval_top_k: int = Field(3, ge=1, le=20)
    # Chosen on the dev split of evaluation/retrieval. See docs/RETRIEVAL.md.
    retrieval_min_similarity: float = Field(0.52, ge=0, le=1, allow_inf_nan=False)
    # Evidence sent to a provider. Chunks that do not fit are not cited either.
    context_max_chars: int = Field(12_000, ge=500, le=200_000)

    @property
    def algorithms(self) -> list[str]:
        return [a.strip() for a in self.auth_algorithms.split(",") if a.strip()]

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]

    @property
    def uses_demo_issuer(self) -> bool:
        return self.deployment_profile == "demo" if self.demo_issuer is None else self.demo_issuer

    @model_validator(mode="after")
    def _profile_is_safe(self) -> "Settings":
        problems: list[str] = []
        profile = self.deployment_profile
        if set(self.algorithms) - ASYMMETRIC_ALGORITHMS or not self.algorithms:
            problems.append("AUTH_ALGORITHMS may only list asymmetric algorithms")
        if not self.uses_demo_issuer:
            if not self.auth_issuer or not self.auth_audience:
                problems.append("AUTH_ISSUER and AUTH_AUDIENCE are required")
            if bool(self.auth_jwks_url) == bool(self.auth_jwks_file):
                problems.append("set exactly one of AUTH_JWKS_URL and AUTH_JWKS_FILE")
        if self.auth_jwks_url and urlsplit(self.auth_jwks_url).scheme != "https":
            problems.append("AUTH_JWKS_URL must use https")
        if self.environment.lower() in {"production", "prod"} and profile != "shared":
            problems.append("ENVIRONMENT=production requires DEPLOYMENT_PROFILE=shared")
        if profile != "demo":
            if not self.database_url.startswith("postgresql"):
                problems.append(f"the {profile} profile requires PostgreSQL")
            if self.retrieval_backend != "postgres":
                problems.append(f"the {profile} profile requires RETRIEVAL_BACKEND=postgres")
        if profile == "shared":
            if self.uses_demo_issuer:
                problems.append("the demo token issuer is not allowed in the shared profile")
            if self.mock_fault_providers:
                problems.append("MOCK_FAULT_PROVIDERS is not allowed in the shared profile")
            if urlsplit(self.auth_issuer).scheme != "https":
                problems.append("AUTH_ISSUER must be an https URL")
            if "*" in self.cors_origins:
                problems.append("CORS_ALLOW_ORIGINS must list explicit origins")
            if (urlsplit(self.database_url).password or "") in _DEFAULT_PASSWORDS:
                problems.append("DATABASE_URL uses an empty or default password")
            if not self.redis_url:
                problems.append("REDIS_URL is required for limits shared by all replicas")
            if self.metrics_token and len(self.metrics_token) < 24:
                problems.append("METRICS_TOKEN must have at least 24 characters")
        if self.checkpoint_max_age_seconds and not self.checkpoint_dir:
            problems.append("CHECKPOINT_MAX_AGE_SECONDS requires CHECKPOINT_DIR")
        if problems:
            raise ValueError("unsafe or incomplete configuration: " + "; ".join(problems))
        return self

    @model_validator(mode="after")
    def _provider_mode_is_unambiguous(self) -> "Settings":
        has_key = bool(self.openai_api_key or self.anthropic_api_key)
        if self.provider_mode == "live":
            if not has_key:
                raise ValueError(
                    "PROVIDER_MODE=live requires OPENAI_API_KEY or ANTHROPIC_API_KEY"
                )
            if self.mock_fault_providers:
                raise ValueError("MOCK_FAULT_PROVIDERS is only valid with PROVIDER_MODE=mock")
        else:
            if has_key and "provider_mode" not in self.model_fields_set:
                raise ValueError(
                    "A provider API key is set but PROVIDER_MODE is not. "
                    "Set PROVIDER_MODE=live to use it, or PROVIDER_MODE=mock to ignore it"
                )
            if self.environment.lower() in {"production", "prod"}:
                raise ValueError("ENVIRONMENT=production requires PROVIDER_MODE=live")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
