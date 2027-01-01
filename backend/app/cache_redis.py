"""Redis adapter for the decision cache, shared by all replicas.

Each entry is one key, `vg:<deployment>:cache:v3:<tenant>:<scope>:<digest>`,
written with a Redis expiry. Exact lookups are a single GET. The opt-in semantic path scans the
keys of one scope. Redis errors behave as misses: a request is then generated,
evaluated and gated as usual. Entries of earlier versions are never read.
"""
from __future__ import annotations

import json
import logging

import numpy as np

from .cache import CacheHit, DecisionCache, best_match, request_key
from .config import Settings
from .core.embeddings import embed

logger = logging.getLogger(__name__)


class RedisDecisionCache:
    def __init__(self, threshold: float, ttl_seconds: int, client,
                 deployment: str = "local") -> None:
        self.prefix = f"vg:{deployment}:cache:v3:"
        self.threshold = threshold
        self.ttl_seconds = ttl_seconds
        self._redis = client

    def _key(self, tenant: str, scope: str, prompt: str) -> str:
        return f"{self.prefix}{tenant}:{scope}:{request_key(tenant, scope, prompt)}"

    def get(self, prompt: str, scope: str = "", tenant: str = "", *,
            semantic: bool = False) -> CacheHit | None:
        try:
            raw = self._redis.get(self._key(tenant, scope, prompt))
            if raw:
                return CacheHit(json.loads(raw)["payload"], "exact", 1.0)
            if not semantic:
                return None
            keys = list(self._redis.scan_iter(match=f"{self.prefix}{tenant}:{scope}:*"))
            entries = [json.loads(v) for v in self._redis.mget(keys) if v] if keys else []
            return best_match(
                prompt,
                [(np.array(e["vec"], dtype=np.float32), e["payload"]) for e in entries],
                self.threshold,
            )
        except Exception:
            logger.warning("Redis cache read failed, treating as a miss", exc_info=True)
            return None

    def put(self, prompt: str, payload: dict, scope: str = "", tenant: str = "") -> None:
        try:
            self._redis.set(
                self._key(tenant, scope, prompt),
                json.dumps({"vec": embed(prompt).tolist(), "payload": payload}),
                ex=self.ttl_seconds,
            )
        except Exception:
            logger.warning("Redis cache write failed", exc_info=True)

    def clear(self) -> int:
        """Drop every entry of this deployment. Errors propagate: an operator
        who asked for invalidation must know if it did not happen."""
        keys = list(self._redis.scan_iter(match=f"{self.prefix}*"))
        return self._redis.delete(*keys) if keys else 0


def create_cache(settings: Settings) -> DecisionCache | RedisDecisionCache:
    if settings.redis_url:
        import redis
        logger.info("Using the Redis decision cache")
        client = redis.from_url(settings.redis_url, decode_responses=True,
                                socket_timeout=2, socket_connect_timeout=2)
        return RedisDecisionCache(
            settings.cache_similarity_threshold, settings.cache_ttl_seconds, client,
            settings.deployment_id
        )
    logger.info("Using the in-memory decision cache (no REDIS_URL configured)")
    return DecisionCache(settings.cache_similarity_threshold, settings.cache_ttl_seconds,
                         settings.cache_max_entries)
