import time

from .base import BaseProvider, ProviderProfile, ProviderResult, estimate_cost
from .errors import FailureKind, ProviderCallError
from .prompts import SYSTEM_PROMPT, user_message


class OpenAIProvider(BaseProvider):
    """Adapter for OpenAI. Only instantiated in live mode with an API key."""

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
            name="openai", relative_cost=0.15, avg_latency_ms=900.0, quality=0.85,
        )

    async def complete(self, prompt: str, context: str = "") -> ProviderResult:
        if self._client is None:
            from openai import AsyncOpenAI  # lazy: not needed in mock mode
            self._client = AsyncOpenAI(**self._options)

        start = time.perf_counter()
        resp = await self._client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_message(prompt, context)},
            ],
        )
        latency = (time.perf_counter() - start) * 1000
        choice = resp.choices[0]
        if choice.finish_reason == "content_filter" or getattr(choice.message, "refusal", None):
            raise ProviderCallError(FailureKind.refused, "model declined")
        if choice.finish_reason == "length":
            raise ProviderCallError(FailureKind.invalid_response, "truncated answer")
        text = choice.message.content or ""
        used_in = resp.usage.prompt_tokens if resp.usage else 0
        used_out = resp.usage.completion_tokens if resp.usage else 0
        return ProviderResult(
            text=text,
            provider=self.profile.name,
            cost_usd=estimate_cost(used_in, used_out, *self._prices),
            latency_ms=latency,
            tokens=used_in + used_out,
            input_tokens=used_in,
            output_tokens=used_out,
        )
