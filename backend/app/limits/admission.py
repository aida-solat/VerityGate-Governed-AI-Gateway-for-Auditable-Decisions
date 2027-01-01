"""Bounded concurrent work in one process.

A request needs a slot of its tenant and a slot of the process. It waits in a
bounded queue for a bounded time, then is refused with 503. A tenant cannot
hold more than its own share, so a busy tenant cannot take every slot. Limits
are per process: with N replicas a tenant may have up to N times as many.
"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

from ..observability import IN_FLIGHT, REFUSED


class Overloaded(Exception):
    def __init__(self, reason: str, retry_after: int = 1, status: int = 503) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after
        self.status = status


class Admission:
    def __init__(self, max_concurrent: int, max_queued: int, max_wait: float) -> None:
        self.max_concurrent = max_concurrent
        self.max_queued = max_queued
        self.max_wait = max_wait
        self._running = 0
        self._by_tenant: dict[str, int] = {}
        # (tenant, its limit, future), first come first served among tenants
        # that are below their own limit.
        self._queue: list[tuple[str, int, asyncio.Future]] = []

    def _fits(self, tenant: str, limit: int) -> bool:
        return (self._running < self.max_concurrent
                and self._by_tenant.get(tenant, 0) < limit)

    def _take(self, tenant: str) -> None:
        self._running += 1
        self._by_tenant[tenant] = self._by_tenant.get(tenant, 0) + 1
        IN_FLIGHT.set(self._running)

    def _give_back(self, tenant: str) -> None:
        self._running -= 1
        self._by_tenant[tenant] -= 1
        if not self._by_tenant[tenant]:
            del self._by_tenant[tenant]
        IN_FLIGHT.set(self._running)
        for entry in list(self._queue):
            waiting, limit, future = entry
            if not future.done() and self._fits(waiting, limit):
                self._queue.remove(entry)
                self._take(waiting)
                future.set_result(None)

    @asynccontextmanager
    async def slot(self, tenant: str, tenant_limit: int) -> AsyncIterator[float]:
        """Yields the seconds spent waiting."""
        started = time.monotonic()
        if self._fits(tenant, tenant_limit):
            self._take(tenant)
        else:
            queued = sum(t == tenant for t, _, _ in self._queue)
            # A tenant may queue as much as it may run, so that it cannot fill
            # the queue either.
            if len(self._queue) >= self.max_queued or queued >= tenant_limit:
                self._refuse("queue_full")
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            entry = (tenant, tenant_limit, future)
            self._queue.append(entry)
            try:
                await asyncio.wait_for(asyncio.shield(future), self.max_wait)
            except BaseException as exc:
                if future.done() and not future.cancelled():
                    self._give_back(tenant)  # the slot arrived as we gave up
                else:
                    self._queue.remove(entry)
                if isinstance(exc, asyncio.TimeoutError):
                    self._refuse("queue_timeout")
                raise
        try:
            yield time.monotonic() - started
        finally:
            self._give_back(tenant)

    @staticmethod
    def _refuse(reason: str) -> None:
        REFUSED.labels(reason=reason).inc()
        raise Overloaded(reason)
