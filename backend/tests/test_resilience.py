"""Circuit breaker, limits, idempotency and accounting.

Breaker and rate limiter run the same tests on local memory and, if
TEST_REDIS_URL is set, on real Redis scripts, with a clock the test controls.
"""
import asyncio
import json
import os
import threading
import time
import uuid
from collections import Counter

import pytest

from app.db import LedgerUnavailable
from app.demo_data import ACME, BOREALIS
from app.evaluation import judge
from app.governance import ledger
from app.idempotency import Claim, IdempotencyConflict
from app.limits.admission import Admission, Overloaded
from app.limits.breaker import (
    BreakerConfig,
    FallbackBreaker,
    LocalBreaker,
    Permit,
    RedisBreaker,
)
from app.limits.rates import FallbackRateLimiter, LocalRateLimiter, RedisRateLimiter
from app.providers import runner as runner_module
from app.providers.base import ProviderResult
from app.providers.errors import FailureKind, ProviderCallError, ProviderFailure
from app.providers.runner import Runner
from app.cache_redis import RedisDecisionCache
from app.schemas import CompletionRequest
from app.service import CompletionFailed
from tests.conftest import GROUNDED, ScriptedProvider, run_gateway

DOWN = ConnectionError("down")
CONFIG = BreakerConfig(threshold=3, window=60, cooldown=30, probe_timeout=20)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def redis_client():
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not set")
    redis = pytest.importorskip("redis")
    return redis.from_url(url, decode_responses=True)


def dead_redis():
    redis = pytest.importorskip("redis")
    return redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture(params=["local", "redis"])
def replicas(request, clock):
    """Two breakers that share state, as two replicas would."""
    if request.param == "local":
        one = LocalBreaker(CONFIG, clock)
        return one, one
    client, name = redis_client(), f"test-{uuid.uuid4().hex[:12]}"
    return (RedisBreaker(client, CONFIG, name, clock), RedisBreaker(client, CONFIG, name, clock))


def fail(breaker, times, key="p:m"):
    for _ in range(times):
        state = breaker.report(key, breaker.acquire(key), False)
    return state


# --- Breaker ---------------------------------------------------------------

def test_circuit_opens_probes_and_closes(replicas, clock):
    a, b = replicas
    assert fail(a, 2) == "closed" and b.acquire("p:m").allowed
    assert fail(b, 1) == "open"  # the third failure, seen by another replica
    assert a.acquire("p:m") == Permit(False, "open")
    assert a.acquire("p:other-model").allowed and a.acquire("q:m").allowed
    clock.now += 29
    assert not a.acquire("p:m").allowed
    clock.now += 2
    probe = a.acquire("p:m")
    assert probe.allowed and probe.state == "half_open"
    assert not b.acquire("p:m").allowed  # one probe at a time, everywhere
    assert a.report("p:m", probe, True) == "closed"
    assert b.acquire("p:m") == Permit(True, "closed")
    assert fail(a, 2) == "closed"  # counting starts again


def test_failed_probe_reopens_for_a_full_cooldown(replicas, clock):
    a, b = replicas
    fail(a, 3)
    clock.now += 31
    assert a.report("p:m", a.acquire("p:m"), False) == "open"
    clock.now += 29
    assert not b.acquire("p:m").allowed
    clock.now += 2
    assert b.acquire("p:m").allowed


def test_successes_and_old_failures_reset_the_count(replicas, clock):
    a, _ = replicas
    fail(a, 2)
    a.report("p:m", a.acquire("p:m"), True)
    assert fail(a, 2) == "closed"
    clock.now += 61  # outside the window
    assert fail(a, 2) == "closed"
    assert fail(a, 1) == "open"


def test_lost_and_released_probes_do_not_block_forever(replicas, clock):
    a, b = replicas
    fail(a, 3)
    clock.now += 31
    lost = a.acquire("p:m")
    assert not b.acquire("p:m").allowed
    clock.now += 21  # the probing process died
    second = b.acquire("p:m")
    assert second.allowed
    assert a.report("p:m", lost, True) == "open"  # too late to decide anything
    b.release("p:m", second)
    assert a.acquire("p:m").allowed


def test_late_results_from_before_the_opening_change_nothing(replicas, clock):
    a, _ = replicas
    early = a.acquire("p:m")
    fail(a, 3)
    assert a.report("p:m", early, True) == "open"
    assert not a.acquire("p:m").allowed


def test_only_one_of_many_simultaneous_probes_is_allowed(replicas, clock):
    a, b = replicas
    fail(a, 3)
    clock.now += 31
    barrier, allowed = threading.Barrier(16), []

    def probe(i):
        barrier.wait()
        allowed.append((a, b)[i % 2].acquire("p:m").allowed)

    threads = [threading.Thread(target=probe, args=(i,)) for i in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(allowed) == 1


def test_breaker_survives_a_redis_outage(clock):
    local = LocalBreaker(CONFIG, clock)
    breaker = FallbackBreaker(RedisBreaker(dead_redis(), CONFIG), local)
    assert fail(breaker, 3) == "open" and not breaker.acquire("p:m").allowed
    breaker.release("p:m", Permit(True, "half_open", "x"))


# --- Runner ----------------------------------------------------------------

def settings(**kw):
    from app.config import Settings
    return Settings(_env_file=None, environment="test", mock_fault_providers=False, **{
        "provider_backoff_seconds": 0, "provider_max_retries": 0, **kw})


def call(runner, *providers, seconds=5.0):
    return asyncio.run(runner.run(list(providers), "p", "", time.monotonic() + seconds))


def test_open_circuit_skips_the_provider_and_fails_over(clock):
    breaker = LocalBreaker(CONFIG, clock)
    runner = Runner(settings(), breaker)
    primary, backup = ScriptedProvider("a", DOWN), ScriptedProvider("b", "ok")
    for _ in range(3):
        call(runner, primary, backup)
    assert len(primary.calls) == 3
    result, provider, attempts = call(runner, primary, backup)
    assert len(primary.calls) == 3  # not called again
    assert provider is backup
    assert [(a.provider, a.outcome) for a in attempts] == [("a", "circuit_open"), ("b", "ok")]
    with pytest.raises(ProviderFailure) as exc:
        call(runner, primary)
    assert exc.value.kind == FailureKind.circuit_open and exc.value.http_status == 503
    primary.script = ["recovered"]
    clock.now += 31
    assert call(runner, primary, backup)[1] is primary


@pytest.mark.parametrize("kind", ["refused", "invalid_request", "invalid_response", "unknown"])
def test_content_failures_do_not_open_the_circuit(clock, kind):
    breaker = LocalBreaker(CONFIG, clock)
    provider = ScriptedProvider("a", ProviderCallError(FailureKind(kind)))
    for _ in range(5):
        with pytest.raises(ProviderFailure):
            call(Runner(settings(), breaker), provider)
    assert breaker.acquire("a:a-model") == Permit(True, "closed")


def test_deadline_covers_all_providers_and_retries():
    async def hang():
        await asyncio.sleep(30)

    runner = Runner(settings(provider_max_retries=5, provider_timeout_seconds=0.1))
    started = time.monotonic()
    with pytest.raises(ProviderFailure) as exc:
        call(runner, ScriptedProvider("a", hang), ScriptedProvider("b", hang), seconds=0.25)
    assert time.monotonic() - started < 1.5 and exc.value.kind == FailureKind.timeout
    assert len(exc.value.attempts) <= 3


def test_provider_that_ignores_cancellation_cannot_hold_the_caller(monkeypatch):
    monkeypatch.setattr(runner_module, "CANCEL_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(runner_module, "MAX_ABANDONED", 2)
    finish = []

    async def scenario():
        release = asyncio.Event()

        class Stubborn(ScriptedProvider):
            async def complete(self, prompt, context=""):
                self.calls.append(1)
                while not release.is_set():
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        pass
                finish.append(1)
                return ProviderResult("late", "s", 0, 0, 0)

        provider = Stubborn("s", "x")
        runner = Runner(settings(provider_timeout_seconds=0.05),
                        LocalBreaker(BreakerConfig(threshold=100)))
        kinds = []
        for _ in range(4):
            started = time.monotonic()
            with pytest.raises(ProviderFailure) as exc:
                await runner.run([provider], "p", "", time.monotonic() + 5)
            assert time.monotonic() - started < 0.5
            kinds.append(exc.value.kind.value)
        # After two unfinished calls no new ones start, so they cannot pile up.
        assert kinds == ["timeout", "timeout", "unavailable", "unavailable"]
        assert len(provider.calls) == 2 and len(runner_module._abandoned) == 2
        release.set()
        await asyncio.sleep(0.05)
        assert len(runner_module._abandoned) == 0 and len(finish) == 2

    asyncio.run(scenario())


def test_cancelled_caller_cancels_the_call_and_frees_the_probe(clock):
    breaker = LocalBreaker(CONFIG, clock)
    fail(breaker, 3, "a:a-model")
    clock.now += 31
    cancelled = []

    async def hang():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(1)
            raise

    async def scenario():
        task = asyncio.create_task(Runner(settings(), breaker).run(
            [ScriptedProvider("a", hang)], "p", "", time.monotonic() + 5))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert cancelled == [1] and breaker.acquire("a:a-model").allowed


# --- Rate limits -----------------------------------------------------------

@pytest.fixture(params=["local", "redis"])
def limiter(request, clock):
    if request.param == "local":
        return LocalRateLimiter(clock)
    return RedisRateLimiter(redis_client(), f"test-{uuid.uuid4().hex[:12]}", clock)


def test_token_bucket_refills_and_reports_when_to_retry(limiter, clock):
    def take(n):
        return [limiter.take("t", 6, 1000).allowed for _ in range(n)]

    assert take(8) == [True] * 6 + [False] * 2
    verdict = limiter.take("t", 6, 1000)
    assert (verdict.limit, verdict.retry_after) == ("minute", 10)
    clock.now += 10
    assert take(2) == [True, False]
    clock.now += 3600
    assert sum(take(20)) == 6  # never more than the bucket holds
    assert limiter.take("other", 6, 1000).allowed


def test_daily_quota(limiter, clock):
    clock.now = 86400 * 100 + 86000.0
    assert [limiter.take("t", 100, 3).allowed for _ in range(4)] == [True, True, True, False]
    verdict = limiter.take("t", 100, 3)
    assert (verdict.limit, verdict.retry_after) == ("day", 400)
    clock.now += 401
    assert limiter.take("t", 100, 3).allowed


def test_simultaneous_requests_cannot_overspend(limiter):
    barrier, allowed = threading.Barrier(20), []

    def take():
        barrier.wait()
        allowed.append(limiter.take("t", 5, 1000).allowed)

    threads = [threading.Thread(target=take) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(allowed) == 5


def test_rate_limit_survives_a_redis_outage(clock):
    limiter = FallbackRateLimiter(RedisRateLimiter(dead_redis()), LocalRateLimiter(clock))
    assert [limiter.take("t", 2, 100).allowed for _ in range(3)] == [True, True, False]


def test_local_limiter_memory_is_bounded(clock):
    limiter = LocalRateLimiter(clock, max_tenants=10)
    for i in range(100):
        limiter.take(f"t{i}", 5, 5)
    assert len(limiter._state) == 10


def test_redis_keys_expire():
    client, name = redis_client(), f"test-{uuid.uuid4().hex[:12]}"
    RedisRateLimiter(client, name).take("t", 5, 5)
    breaker = RedisBreaker(client, CONFIG, name)
    fail(breaker, 1)
    keys = list(client.scan_iter(f"vg:{name}:*"))
    assert len(keys) == 2 and all(client.ttl(k) > 0 for k in keys)


# --- Admission -------------------------------------------------------------

def test_a_busy_tenant_cannot_take_every_slot():
    async def scenario():
        admission = Admission(max_concurrent=4, max_queued=50, max_wait=5)
        running, peak, done = Counter(), Counter(), []

        async def work(tenant):
            async with admission.slot(tenant, 3):
                running[tenant] += 1
                peak[tenant] = max(peak[tenant], running[tenant])
                assert sum(running.values()) <= 4
                await asyncio.sleep(0.02)
                running[tenant] -= 1
                done.append(tenant)

        noisy = [asyncio.create_task(work("noisy")) for _ in range(6)]
        await asyncio.sleep(0.005)
        await work("quiet")  # gets the fourth slot at once
        assert done[-1] == "quiet" or "quiet" in done[:4]
        await asyncio.gather(*noisy)
        assert peak["noisy"] == 3 and admission._running == 0 and not admission._by_tenant

    asyncio.run(scenario())


def test_queue_is_bounded_in_length_and_time():
    async def scenario():
        admission = Admission(max_concurrent=1, max_queued=2, max_wait=0.05)
        async with admission.slot("a", 5):
            waiting = [asyncio.create_task(admission.slot("a", 5).__aenter__())
                       for _ in range(2)]
            await asyncio.sleep(0.01)
            with pytest.raises(Overloaded, match="queue_full"):
                await admission.slot("b", 5).__aenter__()
            results = await asyncio.gather(*waiting, return_exceptions=True)
            assert [r.reason for r in results] == ["queue_timeout"] * 2
        async with admission.slot("a", 5):
            pass
        assert admission._running == 0 and admission._queue == []

    asyncio.run(scenario())


def test_cancelled_waiters_leave_no_trace():
    async def scenario():
        admission = Admission(max_concurrent=1, max_queued=5, max_wait=5)
        async with admission.slot("a", 5):
            waiter = asyncio.create_task(admission.slot("b", 5).__aenter__())
            await asyncio.sleep(0.01)
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        assert admission._running == 0 and admission._queue == []

    asyncio.run(scenario())


# --- Through the gateway ---------------------------------------------------

ANSWER = ("Applicants with a credit score below 620 are classified as high risk and must be "
          "escalated to a senior underwriter.")


def request(**kw):
    return CompletionRequest(**{"prompt": GROUNDED, "domain": "underwriting", **kw})


def test_tenant_limits_refuse_before_any_work(ledger_db, make_gateway):
    from dataclasses import replace
    provider = ScriptedProvider("openai", ANSWER)
    gateway = make_gateway(provider, cache_enabled=False)

    def ask(subject, tenant):
        who = ledger_db.principal(subject, tenant)
        who = replace(who, tenant=who.tenant.model_copy(update={"requests_per_minute": 2}))
        with ledger_db.session(tenant, subject) as db:
            return run_gateway(gateway.complete(request(), who, db))

    ask("olivia", ACME), ask("olivia", ACME)
    with pytest.raises(Overloaded) as exc:
        ask("olivia", ACME)
    assert (exc.value.status, exc.value.reason) == (429, "rate_limit_minute")
    assert exc.value.retry_after >= 1 and len(provider.calls) == 2
    ask("omar", BOREALIS)  # unaffected
    with ledger_db.session() as db:
        assert ledger.verify_chain(db)["entries"] == 2


def test_overload_is_reported_over_http(as_user, monkeypatch):
    from app.api.deps import gateway

    class Full:
        def take(self, *a):
            from app.limits.rates import Verdict
            return Verdict(False, 7, "minute")

    monkeypatch.setattr(gateway, "rates", Full())
    r = as_user("olivia").post("/ai/complete", json={"prompt": "x"})
    assert (r.status_code, r.headers["retry-after"]) == (429, "7")
    # Authorization still comes first.
    assert as_user("ana").post("/ai/complete", json={"prompt": "x"}).status_code == 403


def test_redis_outage_degrades_each_part_on_its_own(ledger_db, make_gateway, clock):
    """Cache, rate limit and breaker all lose Redis; answers, gate and audit stay."""
    gateway = make_gateway(ScriptedProvider("openai", ANSWER),
                           cache=RedisDecisionCache(0.92, 60, dead_redis()))
    gateway.rates = FallbackRateLimiter(RedisRateLimiter(dead_redis()), LocalRateLimiter())
    gateway.runner.breaker = FallbackBreaker(RedisBreaker(dead_redis(), CONFIG),
                                             LocalBreaker(CONFIG))
    with ledger_db.session() as db:
        for _ in range(2):
            r = run_gateway(gateway.complete(request(), ledger_db.principal(), db))
            assert r.status.value == "allowed" and not r.cached
        assert ledger.verify_chain(db)["entries"] == 2


# --- Idempotency -----------------------------------------------------------

def test_retries_get_the_same_decision(ledger_db, make_gateway):
    provider = ScriptedProvider("openai", ANSWER)
    gateway = make_gateway(provider, cache_enabled=False)
    who = ledger_db.principal()

    def ask(key, who=who, **kw):
        with ledger_db.session() as db:
            return asyncio.run(gateway.complete(request(**kw), who, db, key))

    first, replayed = ask("key-00000001")
    again, replayed_again = ask("key-00000001")
    assert (replayed, replayed_again) == (False, True)
    ignore = {"timings"}
    assert again.model_dump(exclude=ignore) == first.model_dump(exclude=ignore)
    assert len(provider.calls) == 1
    assert ask("key-00000002")[0].decision_id != first.decision_id
    for change in ({"prompt": "Another question"}, {"risk_level": "high"},
                   {"metadata": {"a": 1}}):
        with pytest.raises(IdempotencyConflict, match="key_reused"):
            ask("key-00000001", **change)
    with ledger_db.session() as db:
        assert ledger.verify_chain(db)["entries"] == 2


def test_replay_of_a_withheld_answer_stays_withheld(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER))
    with ledger_db.session() as db:
        for _ in range(2):
            r, _ = asyncio.run(gateway.complete(
                request(risk_level="high"), ledger_db.principal(), db, "key-held"))
            assert r.status.value == "needs_review" and "620" not in r.output


def test_keys_belong_to_one_member(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    seen = set()
    for who, tenant in (("olivia", ACME), ("omar", BOREALIS)):
        with ledger_db.session(tenant, who) as db:
            r, replayed = asyncio.run(gateway.complete(
                request(), ledger_db.principal(who, tenant), db, "same-key"))
            seen.add(r.decision_id)
            assert not replayed
    assert len(seen) == 2


def test_simultaneous_requests_with_one_key_make_one_decision(ledger_db, make_gateway):
    async def slow():
        await asyncio.sleep(0.2)
        return ANSWER

    provider = ScriptedProvider("openai", slow)
    gateway = make_gateway(provider, cache_enabled=False)
    who = ledger_db.principal()

    async def scenario():
        sessions = [ledger_db.session() for _ in range(5)]
        try:
            return await asyncio.gather(*[
                gateway.complete(request(), who, db, "one-key-only") for db in sessions],
                return_exceptions=True)
        finally:
            [db.close() for db in sessions]

    results = asyncio.run(scenario())
    assert sum(isinstance(r, tuple) for r in results) == 1
    assert sum(getattr(r, "reason", "") == "in_progress" for r in results) == 4
    assert len(provider.calls) == 1


def test_failures_free_the_key_and_crashes_free_it_later(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", DOWN, DOWN, ANSWER))
    who = ledger_db.principal()
    with ledger_db.session() as db:
        with pytest.raises(CompletionFailed):
            asyncio.run(gateway.complete(request(), who, db, "key-retry"))
        r, replayed = asyncio.run(gateway.complete(request(), who, db, "key-retry"))
        assert r.status.value == "allowed" and not replayed
        # A process that died while holding a key:
        assert Claim(who, "key-crash", request(), lease_seconds=60).begin(db) is None
        with pytest.raises(IdempotencyConflict, match="in_progress"):
            Claim(who, "key-crash", request(), 60).begin(db)
        assert Claim(who, "key-crash2", request(), lease_seconds=0).begin(db) is None
        assert Claim(who, "key-crash2", request(), 60).begin(db) is None


def test_failed_commit_finishes_neither_decision_nor_key(ledger_db, make_gateway, monkeypatch):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    who = ledger_db.principal()

    def lost(self, db, decision_id):
        raise LedgerUnavailable("connection lost before commit")

    with ledger_db.session() as db:
        with monkeypatch.context() as m:
            m.setattr(Claim, "finish", lost)
            with pytest.raises(LedgerUnavailable):
                asyncio.run(gateway.complete(request(), who, db, "key-commit"))
        assert ledger.list_entries(db) == []
        _, replayed = asyncio.run(gateway.complete(request(), who, db, "key-commit"))
        assert not replayed and ledger.verify_chain(db)["entries"] == 1


def test_idempotency_over_http(as_user):
    olivia = as_user("olivia")
    headers = {"Idempotency-Key": f"http-{uuid.uuid4()}"}
    body = {"prompt": "Idempotent over HTTP"}
    a = olivia.post("/ai/complete", json=body, headers=headers)
    b = olivia.post("/ai/complete", json=body, headers=headers)
    assert "idempotency-replayed" not in a.headers and b.headers["idempotency-replayed"] == "true"
    assert a.json()["receipt"] == b.json()["receipt"]
    c = olivia.post("/ai/complete", json={"prompt": "Other"}, headers=headers)
    assert (c.status_code, c.json()["detail"]["error"]) == (409, "idempotency_key_reused")
    assert olivia.post("/ai/complete", json=body,
                       headers={"Idempotency-Key": "short"}).status_code == 422


# --- Accounting ------------------------------------------------------------

def test_usage_separates_generation_judge_and_unknown_costs(ledger_db, make_gateway):
    class Priced(ScriptedProvider):
        async def complete(self, prompt, context=""):
            r = await super().complete(prompt, context)
            r.input_tokens, r.output_tokens, r.cost_usd = 100, 10, 0.002
            return r

    async def hang():
        await asyncio.sleep(5)

    generator = Priced("openai", hang, ANSWER)
    judging = Priced("anthropic", '{"faithfulness": NaN, "policy_score": 1}', quality=0)
    gateway = make_gateway(generator, judging, use_llm_judge=True, judge_provider="anthropic",
                           provider_timeout_seconds=0.05)
    with ledger_db.session() as db:
        r = run_gateway(gateway.complete(request(), ledger_db.principal(), db))
        u = r.usage
        # The timed-out call may have been billed; the unusable verdict was.
        assert (u.generation_usd, u.judge_usd, u.unknown_cost_calls) == (0.002, 0.002, 1)
        assert r.cost_usd == 0.004 and (u.input_tokens, u.output_tokens) == (200, 20)
        provenance = ledger.get_entry(db, r.decision_id).provenance
        assert [a["cost_usd"] for a in provenance["provider"]["attempts"]] == [None, 0.002]
        assert provenance["usage"] == u.model_dump()
        hit = run_gateway(gateway.complete(request(), ledger_db.principal(), db))
        assert hit.cached and hit.cost_usd == 0 and hit.usage.input_tokens == 0


def test_timings_cover_every_stage_including_the_commit(ledger_db, make_gateway):
    async def slow():
        await asyncio.sleep(0.05)
        return ANSWER

    gateway = make_gateway(ScriptedProvider("openai", slow))
    with ledger_db.session() as db:
        t = run_gateway(gateway.complete(request(), ledger_db.principal(), db)).timings
    assert set(t) == {"queue", "cache", "retrieval", "generation", "evaluation", "ledger", "total"}
    assert t["generation"] >= 50 and t["total"] >= t["generation"] + t["ledger"]


def test_judge_failures_still_carry_their_calls():
    provider = ScriptedProvider("j", "no json")
    from app.schemas import DomainPolicy
    with pytest.raises(judge.JudgeError) as exc:
        asyncio.run(judge.llm_evaluate(provider, "a", "e", [], DomainPolicy(),
                                       Runner(settings()), time.monotonic() + 5))
    assert [a.outcome for a in exc.value.attempts] == ["ok"]


def test_metrics_and_logs_contain_no_content_or_tenant(as_user, client, caplog):
    caplog.set_level("DEBUG")
    secret = "SENSITIVE-PROMPT-7f3a"
    olivia = as_user("olivia")
    olivia.post("/ai/complete", json={"prompt": secret, "domain": "underwriting"})
    olivia.post("/ai/complete", json={"prompt": secret, "provider": "mock-unavailable"})
    olivia.post("/ai/complete", json={"prompt": secret, "domain": "not-mine"})
    metrics = client.get("/metrics", headers={
        "Authorization": "Bearer test-metrics-token-0123456789"}).text
    token = olivia.headers["Authorization"].split()[1]
    for hidden in (secret, token, ACME, "olivia"):
        assert hidden not in metrics
    for hidden in (secret, token):
        assert hidden not in caplog.text


# --- Body size -------------------------------------------------------------

def test_oversized_bodies_are_refused_while_reading(client, as_user):
    big = b'{"prompt": "' + b"x" * 70_000 + b'"}'
    assert client.post("/ai/complete", content=big).status_code == 413

    def chunks():  # no Content-Length to believe
        for _ in range(100):
            yield b"x" * 10_000

    assert client.post("/ai/complete", content=chunks()).status_code == 413
    adam = as_user("adam")
    document = {"title": "t", "source": "s", "domain": "logistics", "classification": 1,
                "text": "word " * 30_000}
    assert adam.put("/evidence/large", json=document).status_code == 200
    assert adam.delete("/evidence/large").status_code == 204
    assert adam.put("/evidence/large", json={**document, "text": "x" * 1_100_000}) \
        .status_code == 413


def test_lying_content_length_does_not_help():
    from app.body_limit import BodyLimit
    sent, reached = [], []

    async def app(scope, receive, send):
        reached.append(await receive())

    async def scenario():
        parts = iter([b"x" * 60, b"x" * 60])

        async def receive():
            return {"type": "http.request", "body": next(parts), "more_body": True}

        async def send(message):
            sent.append(message)

        await BodyLimit(app, 100, {})(
            {"type": "http", "path": "/", "headers": [(b"content-length", b"5")]}, receive, send)

    asyncio.run(scenario())
    assert sent[0]["status"] == 413 and reached == []


def test_recorded_envelopes_are_valid_json(as_user):
    for e in as_user("ana").get("/ledger/events", params={"limit": 1000}).json():
        assert json.loads(e["envelope"])["tenant"] == ACME
