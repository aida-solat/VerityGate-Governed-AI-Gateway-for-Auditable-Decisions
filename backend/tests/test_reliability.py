"""Provider failures: bounded, explicit, recorded, and never a way past policy."""
import asyncio
import json
import time

import httpx
import pytest

from app.governance import ledger
from app.governance.policy import PolicyRegistry, load_policies
from app.config import get_settings
from app.providers.anthropic_provider import AnthropicProvider
from app.providers.errors import FailureKind, ProviderCallError, ProviderSelectionError
from app.providers.openai_provider import OpenAIProvider
from app.schemas import CompletionRequest, DomainPolicy
from app.security import directory
from app.security.access import Identity
from app.security.demo_issuer import ISSUER
from app.service import CompletionFailed
from tests.conftest import ACME, GROUNDED, ScriptedProvider, run_gateway

DOWN = ConnectionError("upstream down")


def complete(gateway, db, **kw):
    req = CompletionRequest(**{"prompt": GROUNDED, "domain": "underwriting", **kw})
    operator = directory.resolve(db, Identity(ISSUER, "olivia"), ACME)
    return run_gateway(gateway.complete(req, operator, db))


def payload(event):
    return json.loads(event.envelope)["body"]


def test_transient_failure_is_retried(make_gateway, db):
    gateway = make_gateway(ScriptedProvider("openai", DOWN, "ok answer"))
    r = complete(gateway, db)
    provider = ledger.get_entry(db, r.decision_id).provenance["provider"]
    assert [a["outcome"] for a in provider["attempts"]] == ["unavailable", "ok"]
    assert provider["failed_over"] is False


def test_retries_are_bounded_and_the_failure_is_recorded(make_gateway, db):
    provider = ScriptedProvider("openai", DOWN)
    gateway = make_gateway(provider, provider_max_retries=2)
    with pytest.raises(CompletionFailed) as exc:
        complete(gateway, db, risk_level="high")
    assert len(provider.calls) == 3
    assert exc.value.kind == "unavailable"
    event, = ledger.list_events(db, decision_id=exc.value.request_id)
    assert event.event_type == "provider_failure"
    assert payload(event)["released"] is False
    assert len(payload(event)["provider"]["attempts"]) == 3
    assert "upstream down" not in event.envelope  # vendor text is not kept
    assert ledger.list_entries(db) == [] and ledger.verify_chain(db)["valid"]


@pytest.mark.parametrize("kind", ["auth", "misconfigured", "invalid_request", "refused", "unknown"])
def test_permanent_failures_are_not_retried(make_gateway, db, kind):
    provider = ScriptedProvider("openai", ProviderCallError(FailureKind(kind)))
    with pytest.raises(CompletionFailed):
        complete(make_gateway(provider, provider_max_retries=3), db)
    assert len(provider.calls) == 1


def test_slow_provider_times_out_within_the_deadline(make_gateway, db):
    async def hang():
        await asyncio.sleep(30)

    gateway = make_gateway(ScriptedProvider("openai", hang), provider_timeout_seconds=0.1,
                           provider_deadline_seconds=0.25, provider_max_retries=5)
    started = time.monotonic()
    with pytest.raises(CompletionFailed) as exc:
        complete(gateway, db)
    assert time.monotonic() - started < 2
    assert exc.value.kind == "timeout"
    assert exc.value.http_status == 504
    assert len(exc.value.attempts) <= 3


def test_empty_answer_is_a_failure_not_a_decision(make_gateway, db):
    with pytest.raises(CompletionFailed) as exc:
        complete(make_gateway(ScriptedProvider("openai", "  ")), db)
    assert exc.value.kind == "invalid_response"


def test_no_failover_unless_enabled(make_gateway, db):
    backup = ScriptedProvider("anthropic", "ok", quality=0.1, cost=0.9)
    with pytest.raises(CompletionFailed):
        complete(make_gateway(ScriptedProvider("openai", DOWN), backup), db)
    assert backup.calls == []


def test_failover_answer_goes_through_the_same_policy(make_gateway, db):
    # The backup's answer breaks policy: failing over must not release it.
    primary = ScriptedProvider("openai", DOWN)
    backup = ScriptedProvider("anthropic", "Approval is guaranteed.", quality=0.1, cost=0.9)
    r = complete(make_gateway(primary, backup, provider_failover=True), db)
    assert r.provider == "anthropic" and r.status.value == "rejected"
    assert "guaranteed." not in r.output
    provider = ledger.get_entry(db, r.decision_id).provenance["provider"]
    assert provider["failed_over"] is True
    assert [a["provider"] for a in provider["attempts"]] == ["openai", "openai", "anthropic"]


def test_failover_stays_within_approved_providers(make_gateway, db):
    policy = DomainPolicy(domain="default", approved_providers=["openai"])
    backup = ScriptedProvider("anthropic", "ok", quality=0.99, cost=0.0)
    gateway = make_gateway(ScriptedProvider("openai", DOWN), backup, provider_failover=True,
                           policies=PolicyRegistry({"default": policy}))
    with pytest.raises(CompletionFailed):
        complete(gateway, db, domain=None)
    with pytest.raises(ProviderSelectionError, match="not approved"):
        complete(gateway, db, domain=None, provider="anthropic")
    assert backup.calls == []


@pytest.mark.parametrize("kind", [FailureKind.refused, FailureKind.invalid_request])
def test_content_refusals_do_not_shop_for_another_vendor(make_gateway, db, kind):
    backup = ScriptedProvider("anthropic", "ok", quality=0.1, cost=0.9)
    primary = ScriptedProvider("openai", ProviderCallError(kind))
    with pytest.raises(CompletionFailed):
        complete(make_gateway(primary, backup, provider_failover=True), db)
    assert backup.calls == []


def test_forced_provider_is_never_substituted(make_gateway, db):
    backup = ScriptedProvider("anthropic", "ok")
    gateway = make_gateway(ScriptedProvider("openai", DOWN), backup, provider_failover=True)
    with pytest.raises(CompletionFailed):
        complete(gateway, db, provider="openai")
    assert backup.calls == []


@pytest.mark.parametrize("name,status", [("mock-unavailable", 503), ("mock-timeout", 504)])
def test_failure_over_http(as_user, name, status):
    r = as_user("olivia").post("/ai/complete", json={"prompt": "x", "provider": name})
    detail = r.json()["detail"]
    assert r.status_code == status and detail["error"] == "provider_failure"
    history = as_user("ana").get(f"/ledger/{detail['request_id']}/events").json()
    assert history[0]["event_hash"] == detail["receipt"]["event_hash"]


# --- Real SDKs against a fake transport: no network, no key ---------------

def openai_adapter(handler):
    return OpenAIProvider("test-key", "m", input_usd_per_mtok=0.15, output_usd_per_mtok=0.60,
                          http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def anthropic_adapter(handler):
    return AnthropicProvider("test-key", "m", input_usd_per_mtok=2, output_usd_per_mtok=10,
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize("build", [openai_adapter, anthropic_adapter])
@pytest.mark.parametrize("status,kind", [
    (401, "auth"), (403, "auth"), (404, "misconfigured"), (400, "invalid_request"),
    (429, "rate_limited"), (500, "unavailable"), (529, "unavailable"),
])
def test_sdk_status_errors_are_classified_after_one_request(make_gateway, db, build, status, kind):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json={"error": {"message": "secret detail"}})

    gateway = make_gateway(build(handler), provider_max_retries=0)
    with pytest.raises(CompletionFailed) as exc:
        complete(gateway, db)
    assert exc.value.kind == kind
    assert len(requests) == 1  # the SDK's own hidden retries are off


@pytest.mark.parametrize("build", [openai_adapter, anthropic_adapter])
@pytest.mark.parametrize("error,kind", [
    (httpx.ConnectError("x"), "unavailable"), (httpx.ReadTimeout("x"), "timeout")])
def test_sdk_transport_errors_are_classified(make_gateway, db, build, error, kind):
    def handler(request):
        raise error

    with pytest.raises(CompletionFailed) as exc:
        complete(make_gateway(build(handler), provider_max_retries=0), db)
    assert exc.value.kind == kind


def openai_body(text, finish="stop"):
    return {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": finish,
                         "message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000,
                      "total_tokens": 2_000_000}}


def anthropic_body(text, stop="end_turn"):
    return {"id": "x", "type": "message", "role": "assistant", "model": "m",
            "stop_reason": stop, "stop_sequence": None,
            "content": [{"type": "thinking", "thinking": "", "signature": "s"},
                        {"type": "text", "text": text}],
            "usage": {"input_tokens": 1_000_000, "output_tokens": 1_000_000}}


@pytest.mark.parametrize("build,body,cost", [
    (openai_adapter, openai_body("hello"), 0.75), (anthropic_adapter, anthropic_body("hello"), 12)])
def test_adapter_parses_answers_and_prices_per_million_tokens(build, body, cost):
    # v1.2.1 used 0.15 USD per thousand tokens for a 0.15-per-million model.
    result = asyncio.run(build(lambda _: httpx.Response(200, json=body)).complete("p"))
    assert result.text == "hello" and result.cost_usd == cost


@pytest.mark.parametrize("build,body,kind", [
    (openai_adapter, openai_body("par", "length"), "invalid_response"),
    (openai_adapter, openai_body("", "content_filter"), "refused"),
    (anthropic_adapter, anthropic_body("par", "max_tokens"), "invalid_response"),
    (anthropic_adapter, anthropic_body("", "refusal"), "refused"),
])
def test_truncated_and_refused_answers_are_not_scored(build, body, kind):
    with pytest.raises(ProviderCallError) as exc:
        asyncio.run(build(lambda _: httpx.Response(200, json=body)).complete("p"))
    assert exc.value.kind.value == kind


def test_shipped_policies_do_not_opt_in_to_semantic_cache():
    assert not any(p.semantic_cache for p in load_policies(get_settings()).all())
