from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Score = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]


class Settings(BaseSettings):
    """Central configuration, validated at startup.

    With no configuration at all, VerityGate runs in `mock` provider mode with a
    local SQLite ledger. Ambiguous combinations (keys without an explicit mode,
    live mode without keys, production without live mode) refuse to start.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "VerityGate"
    environment: str = "development"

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

    # Bounds on provider calls. The deadline covers every attempt, backoff and
    # failover of one completion; the judge gets its own equal budget.
    provider_timeout_seconds: float = Field(30.0, gt=0, le=300, allow_inf_nan=False)
    provider_max_retries: int = Field(1, ge=0, le=5)
    provider_backoff_seconds: float = Field(0.25, ge=0, le=10, allow_inf_nan=False)
    provider_deadline_seconds: float = Field(60.0, gt=0, le=900, allow_inf_nan=False)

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

    # OpenTelemetry
    otel_enabled: bool = False
    otel_exporter_endpoint: str = "http://localhost:4317"
    otel_service_name: str = "veritygate-backend"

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
