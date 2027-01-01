"""Explicit provider failure semantics.

Every failure is reduced to a `FailureKind`. The kind alone decides whether a
call is retried, whether another approved provider may be tried, and which HTTP
status the caller sees. Vendor messages are not propagated: they can echo prompt
text or key fragments.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from enum import Enum


class FailureKind(str, Enum):
    timeout = "timeout"
    rate_limited = "rate_limited"
    unavailable = "unavailable"            # connection failure or 5xx
    invalid_response = "invalid_response"  # empty or truncated answer
    auth = "auth"
    misconfigured = "misconfigured"        # e.g. unknown or retired model
    invalid_request = "invalid_request"
    refused = "refused"                    # vendor safety refusal
    circuit_open = "circuit_open"          # skipped, the provider was not called
    unknown = "unknown"


RETRYABLE = {FailureKind.timeout, FailureKind.rate_limited,
             FailureKind.unavailable, FailureKind.invalid_response}

# Failures that count against a provider's health in the circuit breaker.
UNHEALTHY = {FailureKind.timeout, FailureKind.rate_limited, FailureKind.unavailable,
             FailureKind.auth, FailureKind.misconfigured}

# Failures after which the vendor may have done, and billed, the work anyway.
MAYBE_BILLED = {FailureKind.timeout, FailureKind.invalid_response, FailureKind.refused,
                FailureKind.unavailable, FailureKind.unknown}

# A refusal or rejected request is about the content, so asking a second vendor
# would be shopping for a different answer. Unknown errors are not guessed at.
FAILOVER_ELIGIBLE = RETRYABLE | {FailureKind.auth, FailureKind.misconfigured,
                                 FailureKind.circuit_open}

HTTP_STATUS = {
    FailureKind.timeout: 504,
    FailureKind.rate_limited: 503,
    FailureKind.unavailable: 503,
    FailureKind.circuit_open: 503,
}  # everything else: 502


class ProviderCallError(Exception):
    """A single provider call failed."""

    def __init__(self, kind: FailureKind, detail: str = "") -> None:
        super().__init__(f"{kind.value}: {detail}" if detail else kind.value)
        self.kind = kind
        self.detail = detail


class ProviderSelectionError(ValueError):
    """The request names a provider that is unknown, not configured or not approved."""


@dataclass
class Attempt:
    provider: str
    attempt: int
    outcome: str  # "ok" or a FailureKind value
    latency_ms: float
    detail: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    # None = unknown: the call failed but the vendor may still bill it.
    cost_usd: float | None = 0.0

    def as_dict(self) -> dict:
        return asdict(self)


class ProviderFailure(Exception):
    """Every permitted attempt failed. No answer exists, so none is released."""

    def __init__(self, kind: FailureKind, attempts: list[Attempt]) -> None:
        super().__init__(f"provider failure: {kind.value}")
        self.kind = kind
        self.attempts = attempts

    @property
    def http_status(self) -> int:
        return HTTP_STATUS.get(self.kind, 502)


def classify(exc: BaseException) -> ProviderCallError:
    """Map an exception to a failure kind.

    The OpenAI and Anthropic SDKs share exception names and `status_code`, so
    this needs neither package installed.
    """
    if isinstance(exc, ProviderCallError):
        return exc
    names = {c.__name__ for c in type(exc).__mro__}
    detail = type(exc).__name__
    status = getattr(exc, "status_code", None)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "APITimeoutError" in names:
        kind = FailureKind.timeout
    elif isinstance(exc, ConnectionError) or "APIConnectionError" in names:
        kind = FailureKind.unavailable
    elif isinstance(status, int):
        detail = f"HTTP {status}"
        kind = (
            FailureKind.timeout if status == 408
            else FailureKind.rate_limited if status == 429
            else FailureKind.auth if status in (401, 403)
            else FailureKind.misconfigured if status == 404
            else FailureKind.unavailable if status >= 500 or status == 409
            else FailureKind.invalid_request
        )
    else:
        kind = FailureKind.unknown
    return ProviderCallError(kind, detail)
