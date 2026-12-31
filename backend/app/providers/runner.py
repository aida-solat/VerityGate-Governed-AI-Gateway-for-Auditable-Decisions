"""Bounded execution of provider calls: timeout, retry, backoff, failover.

This is the only retry layer (SDK retries are disabled in the adapters), so the
worst case is `PROVIDER_DEADLINE_SECONDS` regardless of how many attempts or
providers are allowed.
"""
from __future__ import annotations

import asyncio
import random
import time

from ..config import Settings
from ..observability import PROVIDER_FAILOVERS, PROVIDER_FAILURES
from .base import BaseProvider, ProviderResult
from .errors import (
    FAILOVER_ELIGIBLE,
    RETRYABLE,
    Attempt,
    FailureKind,
    ProviderCallError,
    ProviderFailure,
    classify,
)


async def run(
    providers: list[BaseProvider], prompt: str, context: str, settings: Settings
) -> tuple[ProviderResult, BaseProvider, list[Attempt]]:
    """Try `providers` in order. The caller has already restricted the list to
    providers approved for the request."""
    deadline = time.monotonic() + settings.provider_deadline_seconds
    attempts: list[Attempt] = []
    last = ProviderCallError(FailureKind.unknown, "no provider attempted")

    for position, provider in enumerate(providers):
        name = provider.profile.name
        for number in range(1, settings.provider_max_retries + 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderFailure(FailureKind.timeout, attempts)
            started = time.monotonic()
            try:
                result = await asyncio.wait_for(
                    provider.complete(prompt, context=context),
                    timeout=min(settings.provider_timeout_seconds, remaining),
                )
                if not (result.text or "").strip():
                    raise ProviderCallError(FailureKind.invalid_response, "empty answer")
            except Exception as exc:
                last = classify(exc)
                attempts.append(Attempt(name, number, last.kind.value,
                                        _elapsed(started), last.detail))
                PROVIDER_FAILURES.labels(provider=name, kind=last.kind.value).inc()
                if last.kind not in RETRYABLE or number > settings.provider_max_retries:
                    break
                backoff = settings.provider_backoff_seconds * 2 ** (number - 1)
                backoff *= random.uniform(0.5, 1.0)
                await asyncio.sleep(max(0.0, min(backoff, deadline - time.monotonic())))
            else:
                attempts.append(Attempt(name, number, "ok", _elapsed(started)))
                return result, provider, attempts

        if last.kind not in FAILOVER_ELIGIBLE:
            break
        if position + 1 < len(providers):
            PROVIDER_FAILOVERS.labels(
                source=name, target=providers[position + 1].profile.name
            ).inc()

    raise ProviderFailure(last.kind, attempts)


def _elapsed(started: float) -> float:
    return round((time.monotonic() - started) * 1000, 2)
