from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class ProviderProfile:
    """Static characteristics the router uses to pick a provider."""
    name: str
    relative_cost: float  # 0..1 routing weight, not a price
    avg_latency_ms: float
    quality: float  # 0..1 subjective quality rating
    available: bool = True  # False = never routed to, only used when forced


@dataclass
class ProviderResult:
    text: str
    provider: str
    cost_usd: float
    latency_ms: float
    tokens: int
    input_tokens: int | None = None
    output_tokens: int | None = None


def estimate_cost(input_tokens: int, output_tokens: int,
                  input_usd_per_mtok: float, output_usd_per_mtok: float) -> float:
    return round(
        (input_tokens * input_usd_per_mtok + output_tokens * output_usd_per_mtok) / 1_000_000, 8
    )


class BaseProvider(ABC):
    profile: ProviderProfile
    model: str | None = None

    @abstractmethod
    async def complete(self, prompt: str, context: str = "") -> ProviderResult:
        ...
