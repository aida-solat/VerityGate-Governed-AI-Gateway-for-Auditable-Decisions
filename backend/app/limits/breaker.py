"""Circuit breaker per provider and model.

closed     calls pass; `threshold` failures in a row open the circuit
open       calls are skipped until `cooldown` has passed
half-open  one probe call at a time is let through; success closes the
           circuit, failure opens it again

Consecutive failures are counted over at most `window` seconds. Only failures
that say something about the provider's health count (see errors.UNHEALTHY): a
refusal or a bad request does not.

State is shared by all tenants, because the provider is: it holds a provider
name, a model name and counters, nothing about any tenant. With Redis it is
shared by all replicas and changed atomically in a script. If Redis is down,
each process uses its own local breaker until Redis is back.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Protocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BreakerConfig:
    threshold: int = 5
    window: float = 60.0
    cooldown: float = 30.0
    # A probe that never reports back stops blocking others after this long.
    probe_timeout: float = 60.0


@dataclass(frozen=True)
class Permit:
    allowed: bool
    state: str              # state after the request: "closed" | "open" | "half_open"
    probe: str | None = None


class Breaker(Protocol):
    def acquire(self, key: str) -> Permit: ...

    def report(self, key: str, permit: Permit, healthy: bool) -> str:
        """Record the outcome. Returns the new state."""

    def release(self, key: str, permit: Permit) -> None:
        """The call ended without saying anything about the provider's health."""


@dataclass
class _Circuit:
    failures: int = 0
    first_failure: float = 0.0
    opened_at: float | None = None
    probe: str | None = None
    probe_at: float = 0.0


class LocalBreaker:
    def __init__(self, config: BreakerConfig,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._circuits: dict[str, _Circuit] = {}

    def acquire(self, key: str) -> Permit:
        with self._lock:
            c, now = self._circuits.setdefault(key, _Circuit()), self._clock()
            if c.opened_at is None:
                return Permit(True, "closed")
            if now - c.opened_at < self.config.cooldown:
                return Permit(False, "open")
            if c.probe and now - c.probe_at < self.config.probe_timeout:
                return Permit(False, "half_open")
            c.probe, c.probe_at = uuid.uuid4().hex, now
            return Permit(True, "half_open", c.probe)

    def report(self, key: str, permit: Permit, healthy: bool) -> str:
        with self._lock:
            c, now = self._circuits.setdefault(key, _Circuit()), self._clock()
            if c.opened_at is not None:
                # Only the current probe decides. A slow call that began before
                # the circuit opened proves nothing about now.
                if permit.probe is None or permit.probe != c.probe:
                    return "open"
                if healthy:
                    self._circuits[key] = _Circuit()
                    return "closed"
                c.opened_at, c.probe = now, None
                return "open"
            if healthy:
                c.failures = 0
                return "closed"
            if c.failures == 0 or now - c.first_failure > self.config.window:
                c.failures, c.first_failure = 0, now
            c.failures += 1
            if c.failures >= self.config.threshold:
                c.opened_at, c.probe = now, None
                return "open"
            return "closed"

    def release(self, key: str, permit: Permit) -> None:
        with self._lock:
            c = self._circuits.get(key)
            if c and permit.probe and c.probe == permit.probe:
                c.probe = None


# Same transitions as LocalBreaker, atomically, with Redis's clock unless a
# test supplies one. Fields: f failures, t first failure, o opened at, p probe, a probe at.
_SCRIPT = """
local now = tonumber(ARGV[2])
if now == nil then
  local t = redis.call('TIME'); now = tonumber(t[1]) + tonumber(t[2]) / 1000000
end
local h = redis.call('HMGET', KEYS[1], 'f', 't', 'o', 'p', 'a')
local f, t, o, p, a = tonumber(h[1]) or 0, tonumber(h[2]) or 0, tonumber(h[3]), h[4], tonumber(h[5]) or 0
local threshold, window, cooldown, probe_timeout =
  tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
local token = ARGV[3]
local function save(...)
  redis.call('HSET', KEYS[1], ...)
  redis.call('EXPIRE', KEYS[1], math.ceil(window + cooldown + probe_timeout) * 2)
end
if ARGV[1] == 'acquire' then
  if not o then return {1, 'closed', ''} end
  if now - o < cooldown then return {0, 'open', ''} end
  if p and p ~= '' and now - a < probe_timeout then return {0, 'half_open', ''} end
  save('p', token, 'a', tostring(now))
  return {1, 'half_open', token}
elseif ARGV[1] == 'release' then
  if p and p ~= '' and p == token then save('p', '') end
  return {1, '', ''}
end
local healthy = ARGV[1] == 'success'
if o then
  if token == '' or p ~= token then return {1, 'open', ''} end
  if healthy then redis.call('DEL', KEYS[1]); return {1, 'closed', ''} end
  save('o', tostring(now), 'p', '')
  return {1, 'open', ''}
end
if healthy then
  if f > 0 then redis.call('DEL', KEYS[1]) end
  return {1, 'closed', ''}
end
if f == 0 or now - t > window then f = 0; t = now end
f = f + 1
if f >= threshold then
  save('f', f, 't', tostring(t), 'o', tostring(now), 'p', '')
  return {1, 'open', ''}
end
save('f', f, 't', tostring(t))
return {1, 'closed', ''}
"""


class RedisBreaker:
    def __init__(self, client, config: BreakerConfig, deployment: str = "local",
                 clock: Callable[[], float] | None = None) -> None:
        self.config = config
        self.prefix = f"vg:{deployment}:breaker:v1:"
        self._script = client.register_script(_SCRIPT)
        self._clock = clock

    def _call(self, action: str, key: str, token: str) -> tuple[bool, str, str]:
        c = self.config
        now = repr(self._clock()) if self._clock else ""
        allowed, state, probe = self._script(
            keys=[self.prefix + key],
            args=[action, now, token, c.threshold, c.window, c.cooldown, c.probe_timeout])
        return bool(allowed), state, probe

    def acquire(self, key: str) -> Permit:
        allowed, state, probe = self._call("acquire", key, uuid.uuid4().hex)
        return Permit(allowed, state, probe or None)

    def report(self, key: str, permit: Permit, healthy: bool) -> str:
        return self._call("success" if healthy else "failure", key, permit.probe or "")[1]

    def release(self, key: str, permit: Permit) -> None:
        self._call("release", key, permit.probe or "")


class FallbackBreaker:
    """Redis when it answers, a local breaker when it does not. Failing open or
    closed for everyone because a helper is down would be worse than either."""

    def __init__(self, primary: Breaker, local: LocalBreaker) -> None:
        self.primary, self.local = primary, local

    def acquire(self, key: str) -> Permit:
        try:
            return self.primary.acquire(key)
        except Exception as exc:
            logger.warning("shared breaker unavailable: %s", type(exc).__name__)
            return self.local.acquire(key)

    def report(self, key: str, permit: Permit, healthy: bool) -> str:
        # The local breaker always learns, so it is useful the moment Redis goes.
        local = self.local.report(key, permit, healthy)
        try:
            return self.primary.report(key, permit, healthy)
        except Exception:
            return local

    def release(self, key: str, permit: Permit) -> None:
        self.local.release(key, permit)
        try:
            self.primary.release(key, permit)
        except Exception:
            pass  # the probe lease expires on its own
