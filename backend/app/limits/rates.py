"""Request limits per tenant: a token bucket per minute and a daily count.

Shared by all replicas through Redis and updated atomically. If Redis is down
each process enforces the limits alone, so a fleet of N replicas may then let
through up to N times as much, but never an unlimited amount.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Protocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    retry_after: int = 0       # seconds, at least 1 when refused
    limit: str = ""            # "minute" | "day"


class RateLimiter(Protocol):
    def take(self, tenant: str, per_minute: int, per_day: int) -> Verdict: ...


# The day counter is only spent if the minute bucket also allows the request.
_SCRIPT = """
local now = tonumber(ARGV[3])
if now == nil then
  local t = redis.call('TIME'); now = tonumber(t[1]) + tonumber(t[2]) / 1000000
end
local per_minute, per_day = tonumber(ARGV[1]), tonumber(ARGV[2])
local rate = per_minute / 60
local b = redis.call('HMGET', KEYS[1], 'tokens', 'at', 'day', 'used')
local tokens = tonumber(b[1]) or per_minute
tokens = math.min(per_minute, tokens + math.max(0, now - (tonumber(b[2]) or now)) * rate)
local day = math.floor(now / 86400)
local used = (tonumber(b[3]) == day) and tonumber(b[4]) or 0
if used >= per_day then return {0, math.ceil((day + 1) * 86400 - now), 'day'} end
if tokens < 1 then return {0, math.ceil((1 - tokens) / rate), 'minute'} end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens - 1), 'at', tostring(now),
           'day', day, 'used', used + 1)
redis.call('EXPIRE', KEYS[1], 172800)
return {1, 0, ''}
"""


class RedisRateLimiter:
    def __init__(self, client, deployment: str = "local",
                 clock: Callable[[], float] | None = None) -> None:
        self.prefix = f"vg:{deployment}:rate:v1:"
        self._script = client.register_script(_SCRIPT)
        self._clock = clock

    def take(self, tenant: str, per_minute: int, per_day: int) -> Verdict:
        now = repr(self._clock()) if self._clock else ""
        allowed, wait, limit = self._script(keys=[self.prefix + tenant],
                                            args=[per_minute, per_day, now])
        return Verdict(bool(allowed), max(1, int(wait)) if not allowed else 0, limit)


class LocalRateLimiter:
    def __init__(self, clock: Callable[[], float] = time.time, max_tenants: int = 10_000) -> None:
        self._clock = clock
        self._max = max_tenants
        self._lock = threading.Lock()
        # tenant -> (tokens, at, day, used), least recently used first
        self._state: OrderedDict[str, tuple[float, float, int, int]] = OrderedDict()

    def take(self, tenant: str, per_minute: int, per_day: int) -> Verdict:
        with self._lock:
            now, rate = self._clock(), per_minute / 60
            today = int(now // 86400)
            tokens, at, day, used = self._state.pop(tenant, (float(per_minute), now, today, 0))
            tokens = min(per_minute, tokens + max(0.0, now - at) * rate)
            used = used if day == today else 0
            if used >= per_day:
                verdict = Verdict(False, max(1, math.ceil((today + 1) * 86400 - now)), "day")
            elif tokens < 1:
                verdict = Verdict(False, max(1, math.ceil((1 - tokens) / rate)), "minute")
            else:
                verdict, tokens, used = Verdict(True), tokens - 1, used + 1
            self._state[tenant] = (tokens, now, today, used)
            while len(self._state) > self._max:
                self._state.popitem(last=False)
            return verdict


class FallbackRateLimiter:
    def __init__(self, primary: RateLimiter, local: LocalRateLimiter) -> None:
        self.primary, self.local = primary, local

    def take(self, tenant: str, per_minute: int, per_day: int) -> Verdict:
        try:
            return self.primary.take(tenant, per_minute, per_day)
        except Exception as exc:
            logger.warning("shared rate limiter unavailable: %s", type(exc).__name__)
            return self.local.take(tenant, per_minute, per_day)
