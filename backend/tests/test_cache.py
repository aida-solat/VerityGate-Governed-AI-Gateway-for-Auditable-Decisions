"""Decision cache: exact by default, scoped, bounded, expiring, verifiable."""
import asyncio
import os
import uuid

import pytest

from app.cache import DecisionCache
from app.cache_redis import RedisDecisionCache
from app.governance import ledger
from app.governance.policy import PolicyRegistry
from app.rag.base import DocumentInput
from app.schemas import CompletionRequest, DomainPolicy
from tests.conftest import ACME, GROUNDED, ScriptedProvider, run_gateway

# Pairs that v1.2.1 served from one another's cache entries (cosine >= 0.92).
COLLISIONS = [
    ("Should we approve Alice and reject Bob?", "Should we approve Bob and reject Alice?"),
    ("Applicant A has income 90000 and debt 20000. Is A eligible?",
     "Applicant A has income 20000 and debt 90000. Is A eligible?"),
    ("Can this shipment be released after the 8C excursion if the stability review was not "
     "completed and the quality team signed off?",
     "Can this shipment be released after the 8C excursion if the stability review was "
     "completed and the quality team signed off?"),
]
ANSWER = ("Applicants with a credit score below 620 are classified as high risk and must be "
          "escalated to a senior underwriter.")


@pytest.fixture(params=["memory", "redis"])
def cache(request):
    if request.param == "memory":
        yield DecisionCache(threshold=0.92)
        return
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not set")
    redis = pytest.importorskip("redis")
    adapter = RedisDecisionCache(0.92, 60, redis.from_url(url, decode_responses=True),
                                 deployment=f"test-{uuid.uuid4().hex[:12]}")
    yield adapter
    adapter.clear()


@pytest.mark.parametrize("first,second", COLLISIONS)
def test_different_meanings_do_not_collide(cache, first, second):
    cache.put(first, {"v": 1}, scope="s")
    assert cache.get(second, scope="s") is None
    hit = cache.get(first, scope="s")
    assert hit.payload == {"v": 1} and hit.match == "exact"


def test_semantic_matching_still_collides_which_is_why_it_is_opt_in(cache):
    first, second = COLLISIONS[0]
    cache.put(first, {"v": 1}, scope="s")
    hit = cache.get(second, scope="s", semantic=True)
    assert hit.match == "semantic" and hit.similarity == 1.0
    assert cache.get("something else entirely", scope="s", semantic=True) is None


def test_scopes_are_isolated(cache):
    cache.put("approve the loan", {"v": 1}, scope="a")
    for semantic in (False, True):
        assert cache.get("approve the loan", scope="b", semantic=semantic) is None


def test_tenants_are_isolated(cache):
    cache.put("approve the loan", {"v": 1}, "s", "tenant-a")
    for semantic in (False, True):
        assert cache.get("approve the loan", "s", "tenant-b", semantic=semantic) is None
    assert cache.get("approve the loan", "s", "tenant-a") is not None


def test_clear_removes_everything(cache):
    cache.put("a", {}, scope="s")
    cache.put("b", {}, scope="t")
    assert cache.clear() == 2
    assert cache.get("a", scope="s") is None and cache.clear() == 0


def test_entries_expire():
    now = [0.0]
    cache = DecisionCache(0.92, ttl_seconds=10, clock=lambda: now[0])
    cache.put("p", {"v": 1})
    now[0] = 9.9
    assert cache.get("p") is not None  # a hit does not extend the lifetime
    now[0] = 10.0
    assert cache.get("p") is None and cache.get("p", semantic=True) is None


def test_memory_cache_is_bounded():
    cache = DecisionCache(0.92, max_entries=3)
    for i in range(10):
        cache.put(f"p{i}", {"v": i})
    assert len(cache) == 3
    assert cache.get("p6") is None and cache.get("p9").payload == {"v": 9}


def test_redis_entries_carry_an_expiry():
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not set")
    redis = pytest.importorskip("redis")
    client = redis.from_url(url, decode_responses=True)
    cache = RedisDecisionCache(0.92, 60, client)
    scope = uuid.uuid4().hex
    cache.put("p", {}, scope, "t")
    assert 0 < client.ttl(cache._key("t", scope, "p")) <= 60
    client.delete(cache._key("t", scope, "p"))


def test_unreachable_redis_is_a_miss_but_a_failed_clear_is_loud():
    redis = pytest.importorskip("redis")
    client = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    cache = RedisDecisionCache(0.92, 60, client)
    cache.put("p", {})
    assert cache.get("p") is None
    with pytest.raises(redis.ConnectionError):
        cache.clear()


# --- Through the gateway ---------------------------------------------------

@pytest.fixture
def run(db, operator):
    def call(gateway, _db=None, prompt=GROUNDED, **kw):
        req = CompletionRequest(prompt=prompt, **{"domain": "underwriting", **kw})
        return run_gateway(gateway.complete(req, operator, db))
    return call


@pytest.fixture
def provider():
    return ScriptedProvider("openai", ANSWER)


def test_cache_hit_has_its_own_event_and_names_its_source(make_gateway, provider, db, run):
    gateway = make_gateway(provider)
    first, second = run(gateway, db), run(gateway, db)
    assert first.status.value == "allowed" and not first.cached
    assert second.cached and second.decision_id != first.decision_id
    assert second.receipt.seq == first.receipt.seq + 1
    assert second.cache.match == "exact"
    assert second.cache.source_decision_id == first.decision_id
    assert second.cache.source_event_hash == first.receipt.event_hash
    recorded = ledger.get_entry(db, second.decision_id).provenance["cache"]
    assert recorded["source_decision_id"] == first.decision_id
    # A third request still names the original, not the replay.
    assert run(gateway, db).cache.source_decision_id == first.decision_id
    assert len(provider.calls) == 1
    assert ledger.verify_chain(db)["valid"]


@pytest.mark.parametrize("change", [
    {"prompt": GROUNDED + " "}, {"risk_level": "high"}, {"risk_level": "medium"},
    {"metadata": {"applicant": 2}}, {"provider": "openai"}, {"domain": None},
])
def test_any_request_difference_is_a_miss(make_gateway, provider, db, run, change):
    gateway = make_gateway(provider)
    run(gateway, db)
    assert not run(gateway, db, **change).cached


def test_corpus_policy_and_config_changes_invalidate(make_gateway, provider, db, run):
    gateway = make_gateway(provider)
    run(gateway, db)

    store = gateway.store
    document = DocumentInput(title="t", source="s", domain="underwriting", text="New rule.",
                             classification=1)
    store.publish(db, ACME, "policy-003", store.prepare(document))
    assert not run(gateway, db).cached
    assert run(gateway, db).cached
    edited = document.model_copy(update={"text": "New rule, edited."})
    store.publish(db, ACME, "policy-003", store.prepare(edited))
    assert not run(gateway, db).cached
    store.revoke(db, ACME, "policy-003")
    assert not run(gateway, db).cached
    assert run(gateway, db).cached

    policy = gateway.policies.find("underwriting")
    changed = policy.model_copy(update={"min_faithfulness": 0.71})
    gateway.policies = PolicyRegistry({"default": policy, "underwriting": changed})
    assert not run(gateway, db).cached
    assert run(gateway, db).cached

    provider.model = "another-model"
    assert not run(gateway, db).cached


def test_semantic_matching_needs_policy_opt_in_and_low_risk(make_gateway, provider, db, run):
    rules = dict(min_faithfulness=0, min_citation_coverage=0, min_policy_score=0)
    first, second = COLLISIONS[0]
    for opted_in, risk, expected in [(False, "low", False), (True, "low", True),
                                     (True, "medium", False), (True, "high", False)]:
        policy = DomainPolicy(domain="default", semantic_cache=opted_in, **rules)
        gateway = make_gateway(provider, policies=PolicyRegistry({"default": policy}))
        run(gateway, db, first, domain=None, risk_level=risk)
        result = run(gateway, db, second, domain=None, risk_level=risk)
        assert result.cached is expected, (opted_in, risk)
        if expected:
            assert result.cache.match == "semantic" and result.cache.similarity == 1.0


@pytest.mark.parametrize("tamper", [
    lambda p: p.update(output="Approve everyone."),
    lambda p: p["evaluation"].update(faithfulness=1.0),
    lambda p: p["citations"][0].update(snippet="forged"),
    lambda p: p.update(decision_id="from-another-database"),
    lambda p: p["receipt"].update(event_hash="0" * 64),
    lambda p: p.clear(),
])
def test_altered_cache_entry_is_not_served(make_gateway, provider, db, run, tamper):
    gateway = make_gateway(provider)
    run(gateway, db)
    (key, (expires, scope, vector, payload)), = gateway.cache._entries.items()
    tamper(payload)
    result = run(gateway, db)
    assert not result.cached and result.output == ANSWER


def test_cache_can_be_disabled(make_gateway, provider, db, run):
    gateway = make_gateway(provider, cache_enabled=False)
    run(gateway, db)
    assert not run(gateway, db).cached


def test_only_allowed_answers_are_cached(make_gateway, db, run):
    gateway = make_gateway(ScriptedProvider("openai", "Approval is guaranteed."))
    assert run(gateway, db).status.value == "rejected"
    assert len(gateway.cache) == 0


def test_a_cached_answer_cannot_be_moved_to_another_question(make_gateway, provider, db, run):
    """The entry is genuine, and so is its source decision. Only the key is wrong."""
    gateway = make_gateway(provider)
    run(gateway, db)
    run(gateway, db, GROUNDED + " Again?")
    first, second = gateway.cache._entries
    entries = gateway.cache._entries
    entries[first] = (*entries[first][:3], entries[second][3])
    assert not run(gateway, db).cached


@pytest.mark.parametrize("field,value", [
    ("domain", "logistics"), ("risk_level", "high"), ("requested_risk", "high")])
def test_altered_labels_of_a_cached_answer_are_noticed(make_gateway, provider, db, run, field, value):
    gateway = make_gateway(provider)
    run(gateway, db)
    (_, (_, _, _, payload)), = gateway.cache._entries.items()
    payload[field] = value
    assert not run(gateway, db).cached
