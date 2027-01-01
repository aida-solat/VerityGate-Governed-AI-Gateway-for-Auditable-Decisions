"""Bounded execution of provider calls: deadline, timeout, retry, backoff,
circuit breaker and failover.

This is the only retry layer (SDK retries are disabled in the adapters), so the
worst case is the caller's deadline, regardless of how many attempts or
providers are allowed.
"""
from __future__ import annotations

import asyncio
import random
import time

from starlette.concurrency import run_in_threadpool

from ..config import Settings
from ..limits.breaker import Breaker, BreakerConfig, LocalBreaker
from ..observability import (
    ABANDONED_CALLS,
    CIRCUIT_SKIPS,
    CIRCUIT_TRANSITIONS,
    PROVIDER_FAILOVERS,
    PROVIDER_FAILURES,
    UNKNOWN_COST_CALLS,
)
from .base import BaseProvider, ProviderResult
from .errors import (
    FAILOVER_ELIGIBLE,
    MAYBE_BILLED,
    RETRYABLE,
    UNHEALTHY,
    Attempt,
    FailureKind,
    ProviderCallError,
    ProviderFailure,
    classify,
)

# Calls that ignored cancellation. They cannot be killed, only counted: once
# there are too many, no new ones start until some finish.
_abandoned: set[asyncio.Task] = set()
MAX_ABANDONED = 20
CANCEL_GRACE_SECONDS = 0.5


class Runner:
    def __init__(self, settings: Settings, breaker: Breaker | None = None) -> None:
        self.settings = settings
        self.breaker = breaker or LocalBreaker(BreakerConfig())

    async def run(self, providers: list[BaseProvider], prompt: str, context: str,
                  deadline: float) -> tuple[ProviderResult, BaseProvider, list[Attempt]]:
        """Try `providers` in order until `deadline` (time.monotonic()). The
        caller has already restricted the list to providers approved for the
        request."""
        deadline = min(deadline,
                       time.monotonic() + self.settings.provider_deadline_seconds)
        attempts: list[Attempt] = []
        last = FailureKind.timeout

        for position, provider in enumerate(providers):
            outcome = await self._try_provider(provider, prompt, context, deadline, attempts)
            if isinstance(outcome, ProviderResult):
                return outcome, provider, attempts
            last = outcome
            if last not in FAILOVER_ELIGIBLE or time.monotonic() >= deadline:
                break
            if position + 1 < len(providers):
                PROVIDER_FAILOVERS.labels(
                    source=provider.profile.name,
                    target=providers[position + 1].profile.name).inc()
        raise ProviderFailure(last, attempts)

    async def _try_provider(self, provider: BaseProvider, prompt: str, context: str,
                            deadline: float, attempts: list[Attempt]
                            ) -> ProviderResult | FailureKind:
        name, retries = provider.profile.name, self.settings.provider_max_retries
        circuit = f"{name}:{provider.model}"
        kind = FailureKind.timeout
        for number in range(1, retries + 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return FailureKind.timeout
            permit = await run_in_threadpool(self.breaker.acquire, circuit)
            if not permit.allowed:
                CIRCUIT_SKIPS.labels(provider=name).inc()
                attempts.append(Attempt(name, number, FailureKind.circuit_open.value, 0.0,
                                        permit.state))
                # Keep an earlier real failure as the reason, if there was one.
                return FailureKind.circuit_open if number == 1 else kind
            started = time.monotonic()
            try:
                result = await _call(provider, prompt, context,
                                     min(self.settings.provider_timeout_seconds, remaining))
                if not (result.text or "").strip():
                    raise ProviderCallError(FailureKind.invalid_response, "empty answer")
            except Exception as exc:
                failure = classify(exc)
                kind = failure.kind
                billed = kind in MAYBE_BILLED
                attempts.append(Attempt(name, number, kind.value, _elapsed(started),
                                        failure.detail, cost_usd=None if billed else 0.0))
                PROVIDER_FAILURES.labels(provider=name, kind=kind.value).inc()
                if billed:
                    UNKNOWN_COST_CALLS.labels(provider=name).inc()
                await self._report(name, circuit, permit,
                                   False if kind in UNHEALTHY else None)
                if kind not in RETRYABLE or number > retries:
                    return kind
                backoff = self.settings.provider_backoff_seconds * 2 ** (number - 1)
                backoff *= random.uniform(0.5, 1.0)
                await asyncio.sleep(max(0.0, min(backoff, deadline - time.monotonic())))
            except BaseException:  # the caller went away
                await asyncio.shield(self._report(name, circuit, permit, None))
                raise
            else:
                attempts.append(Attempt(
                    name, number, "ok", _elapsed(started), input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens, cost_usd=result.cost_usd))
                await self._report(name, circuit, permit, True)
                return result
        return kind

    async def _report(self, name: str, circuit: str, permit, healthy: bool | None) -> None:
        if healthy is None:
            await run_in_threadpool(self.breaker.release, circuit, permit)
            return
        state = await run_in_threadpool(self.breaker.report, circuit, permit, healthy)
        CIRCUIT_TRANSITIONS.labels(provider=name, state=state).inc()


async def _call(provider: BaseProvider, prompt: str, context: str,
                timeout: float) -> ProviderResult:
    """Call with a timeout that holds even if the provider ignores
    cancellation. asyncio.wait_for alone would wait for it forever."""
    if len(_abandoned) >= MAX_ABANDONED:
        raise ProviderCallError(FailureKind.unavailable, "too many unfinished calls")
    task = asyncio.ensure_future(provider.complete(prompt, context=context))
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except BaseException:
        _cancel(task)
        raise
    if done:
        return task.result()
    task.cancel()
    await asyncio.wait({task}, timeout=CANCEL_GRACE_SECONDS)
    if not task.done():
        _cancel(task)
    elif not task.cancelled():
        task.exception()  # retrieved, so asyncio does not log it
    raise ProviderCallError(FailureKind.timeout)


def _cancel(task: asyncio.Task) -> None:
    task.cancel()
    if task.done():
        return
    _abandoned.add(task)
    ABANDONED_CALLS.set(len(_abandoned))

    def finished(t: asyncio.Task) -> None:
        _abandoned.discard(t)
        ABANDONED_CALLS.set(len(_abandoned))
        if not t.cancelled():
            t.exception()

    task.add_done_callback(finished)


def _elapsed(started: float) -> float:
    return round((time.monotonic() - started) * 1000, 2)
