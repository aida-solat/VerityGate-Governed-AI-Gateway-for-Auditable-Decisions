"""Workload protection: circuit breaker, rate limits and admission control."""
from ..config import Settings
from .admission import Admission
from .breaker import Breaker, BreakerConfig, FallbackBreaker, LocalBreaker, RedisBreaker
from .rates import FallbackRateLimiter, LocalRateLimiter, RateLimiter, RedisRateLimiter


def create_limits(settings: Settings) -> tuple[Breaker, RateLimiter, Admission]:
    config = BreakerConfig(settings.breaker_threshold, settings.breaker_window_seconds,
                           settings.breaker_cooldown_seconds,
                           settings.provider_timeout_seconds + 5)
    breaker: Breaker = LocalBreaker(config)
    rates: RateLimiter = LocalRateLimiter()
    if settings.redis_url:
        import redis
        # Short timeouts: these calls sit in front of every completion, and
        # each has a local fallback.
        client = redis.from_url(settings.redis_url, decode_responses=True,
                                socket_timeout=0.5, socket_connect_timeout=0.5)
        breaker = FallbackBreaker(RedisBreaker(client, config, settings.deployment_id), breaker)
        rates = FallbackRateLimiter(RedisRateLimiter(client, settings.deployment_id), rates)
    return breaker, rates, Admission(settings.max_concurrent_completions,
                                     settings.max_queued_completions, settings.max_queue_seconds)
