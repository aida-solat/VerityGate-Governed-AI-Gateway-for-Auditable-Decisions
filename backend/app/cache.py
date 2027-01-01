"""Decision cache: in-memory adapter and shared key rules.

Matching is exact by default and never crosses tenants. `scope` is a digest of
everything that shaped the answer except the prompt (the member's access,
request settings, policy, evidence corpus and configuration versions; see
service.Gateway). A change to any of them changes
the scope, so older entries can never match again and age out by TTL.

Semantic matching is a per-policy opt-in for low-risk requests. The bundled
bag-of-words embedding ignores word order: "approve A, reject B" and "approve
B, reject A" are identical to it. It is unsuitable for anything consequential.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

import numpy as np

from .core.embeddings import cosine, embed
from .core.hashing import stable_hash


@dataclass(frozen=True)
class CacheHit:
    payload: dict
    match: str         # "exact" | "semantic"
    similarity: float


def request_key(tenant: str, scope: str, prompt: str) -> str:
    return stable_hash([tenant, scope, prompt])


class DecisionCache:
    def __init__(self, threshold: float, ttl_seconds: int = 3600, max_entries: int = 1000,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.threshold = threshold
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        # key -> (expires_at, (tenant, scope), vector, payload), oldest first
        self._entries: OrderedDict[
            str, tuple[float, tuple[str, str], np.ndarray, dict]] = OrderedDict()

    def get(self, prompt: str, scope: str = "", tenant: str = "", *,
            semantic: bool = False) -> CacheHit | None:
        with self._lock:
            now = self._clock()
            entry = self._entries.get(request_key(tenant, scope, prompt))
            if entry and entry[0] > now:
                return CacheHit(entry[3], "exact", 1.0)
            if not semantic:
                return None
            candidates = [(vec, payload) for expires, entry_scope, vec, payload
                          in self._entries.values()
                          if entry_scope == (tenant, scope) and expires > now]
        return best_match(prompt, candidates, self.threshold)

    def put(self, prompt: str, payload: dict, scope: str = "", tenant: str = "") -> None:
        with self._lock:
            now = self._clock()
            for key in [k for k, entry in self._entries.items() if entry[0] <= now]:
                del self._entries[key]
            key = request_key(tenant, scope, prompt)
            self._entries.pop(key, None)
            self._entries[key] = (now + self.ttl_seconds, (tenant, scope), embed(prompt),
                                  payload)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> int:
        """Drop every entry. Returns how many were removed."""
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            return count

    def __len__(self) -> int:
        return len(self._entries)


def best_match(prompt: str, candidates: list[tuple[np.ndarray, dict]],
               threshold: float) -> CacheHit | None:
    vector = embed(prompt)
    best, best_score = None, 0.0
    for candidate, payload in candidates:
        score = cosine(vector, candidate)
        if score > best_score:
            best, best_score = payload, score
    if best is None or best_score < threshold:
        return None
    return CacheHit(best, "semantic", round(min(1.0, best_score), 4))
