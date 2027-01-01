from __future__ import annotations

from ..config import Settings
from ..schemas import RiskLevel
from .anthropic_provider import AnthropicProvider
from .base import BaseProvider
from .errors import FailureKind, ProviderSelectionError
from .mock import FaultyMockProvider, MockProvider
from .openai_provider import OpenAIProvider


class ProviderRouter:
    """Selects providers per request based on a configurable strategy.

    Strategies:
      - cost     : lowest relative cost
      - latency  : lowest expected latency
      - quality  : highest quality rating
      - risk     : high-risk requests get the highest-quality provider;
                   low-risk requests favor cost. This is the default: route by
                   stakes, not just price.

    Mock and live providers are never registered together, so no strategy or
    failure can route a live request to the mock.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.mode = settings.provider_mode
        self.providers: dict[str, BaseProvider] = {}

        if self.mode == "mock":
            self.providers["mock"] = MockProvider()
            if settings.mock_fault_providers:
                for name, kind in (("mock-unavailable", FailureKind.unavailable),
                                   ("mock-timeout", FailureKind.timeout)):
                    self.providers[name] = FaultyMockProvider(name, kind)
        else:
            if settings.openai_api_key:
                self.providers["openai"] = OpenAIProvider(
                    settings.openai_api_key, settings.openai_model,
                    timeout=settings.provider_timeout_seconds,
                    input_usd_per_mtok=settings.openai_input_usd_per_mtok,
                    output_usd_per_mtok=settings.openai_output_usd_per_mtok,
                )
            if settings.anthropic_api_key:
                self.providers["anthropic"] = AnthropicProvider(
                    settings.anthropic_api_key, settings.anthropic_model,
                    timeout=settings.provider_timeout_seconds,
                    input_usd_per_mtok=settings.anthropic_input_usd_per_mtok,
                    output_usd_per_mtok=settings.anthropic_output_usd_per_mtok,
                )

        if settings.judge_provider and settings.judge_provider not in self.providers:
            raise ValueError(
                f"JUDGE_PROVIDER={settings.judge_provider!r} is not a configured provider "
                f"(configured: {', '.join(self.providers)})"
            )

    def available(self) -> list[BaseProvider]:
        return [p for p in self.providers.values() if p.profile.available]

    def _allowed(self, provider: BaseProvider, approved: list[str] | None) -> bool:
        # `approved_providers` limits which vendors see a domain's data; the
        # mock sends nothing anywhere.
        return self.mode == "mock" or approved is None or provider.profile.name in approved

    def plan(self, risk_level: RiskLevel, forced: str | None = None,
             approved: list[str] | None = None) -> list[BaseProvider]:
        """Providers to try, in order. More than one only if failover is on."""
        if forced is not None:
            provider = self.providers.get(forced)
            if provider is None:
                raise ProviderSelectionError(
                    f"provider {forced!r} is not configured in {self.mode} mode "
                    f"(configured: {', '.join(self.providers)})"
                )
            if not self._allowed(provider, approved):
                raise ProviderSelectionError(
                    f"provider {forced!r} is not approved by this domain's policy"
                )
            return [provider]  # An explicit choice is never substituted.

        ranked = sorted(
            (p for p in self.available() if self._allowed(p, approved)),
            key=lambda p: self._rank(p, risk_level),
        )
        if not ranked:
            raise ProviderSelectionError(
                "no configured provider is approved by this domain's policy"
            )
        return ranked if self.settings.provider_failover else ranked[:1]

    def select(self, risk_level: RiskLevel, forced: str | None = None) -> BaseProvider:
        return self.plan(risk_level, forced)[0]

    def _rank(self, provider: BaseProvider, risk_level: RiskLevel) -> float:
        """Sort key: lower is preferred."""
        profile = provider.profile
        strategy = self.settings.routing_strategy
        if strategy == "cost":
            return profile.relative_cost
        if strategy == "latency":
            return profile.avg_latency_ms
        if strategy == "quality":
            return -profile.quality
        # risk-aware (default)
        if risk_level == RiskLevel.high:
            return -profile.quality
        if risk_level == RiskLevel.medium:
            return profile.relative_cost - profile.quality
        return profile.relative_cost
