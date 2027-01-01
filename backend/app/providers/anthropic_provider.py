import time

from .base import BaseProvider, ProviderProfile, ProviderResult, estimate_cost
from .errors import FailureKind, ProviderCallError
from .prompts import SYSTEM_PROMPT, user_message

# Current Claude models think before answering and that counts as output.
MAX_TOKENS = 8000


class AnthropicProvider(BaseProvider):
    """Adapter for Anthropic Claude. Only instantiated in live mode with an API key."""

    def __init__(self, api_key: str, model: str, *, timeout: float = 30.0,
                 input_usd_per_mtok: float = 0.0, output_usd_per_mtok: float = 0.0,
                 http_client=None) -> None:
        self.model = model
        self._prices = (input_usd_per_mtok, output_usd_per_mtok)
        # Retries belong to providers.runner; the SDK default would add two more.
        self._options = dict(api_key=api_key, timeout=timeout, max_retries=0,
                             http_client=http_client)
        self._client = None
        self.profile = ProviderProfile(
            name="anthropic", relative_cost=0.30, avg_latency_ms=1100.0, quality=0.9,
        )

    async def complete(self, prompt: str, context: str = "") -> ProviderResult:
        if self._client is None:
            from anthropic import AsyncAnthropic  # lazy: not needed in mock mode
            self._client = AsyncAnthropic(**self._options)

        start = time.perf_counter()
        resp = await self._client.messages.create(
            model=self.model,
            max_tokens=MAX_TOKENS,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_message(prompt, context)}],
        )
        latency = (time.perf_counter() - start) * 1000
        if resp.stop_reason == "refusal":
            raise ProviderCallError(FailureKind.refused, "model declined")
        if resp.stop_reason == "max_tokens":
            raise ProviderCallError(FailureKind.invalid_response, "truncated answer")
        text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
        used_in = resp.usage.input_tokens if resp.usage else 0
        used_out = resp.usage.output_tokens if resp.usage else 0
        return ProviderResult(
            text=text,
            provider=self.profile.name,
            cost_usd=estimate_cost(used_in, used_out, *self._prices),
            latency_ms=latency,
            tokens=used_in + used_out,
            input_tokens=used_in,
            output_tokens=used_out,
        )
