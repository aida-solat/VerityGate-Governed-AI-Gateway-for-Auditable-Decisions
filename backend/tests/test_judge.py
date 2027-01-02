"""LLM judge: strict verdicts and an explicit, observable fallback."""
import asyncio
import time

import pytest
from prometheus_client import REGISTRY

from app.config import get_settings
from app.evaluation import judge
from app.governance import ledger
from app.governance.policy import PolicyRegistry
from app.providers.runner import Runner
from app.schemas import CompletionRequest, DomainPolicy
from tests.conftest import GROUNDED, ScriptedProvider, run_gateway

INVALID = {
    '{"faithfulness": NaN, "policy_score": NaN}': "non_finite_score",
    '{"faithfulness": Infinity, "policy_score": 1}': "non_finite_score",
    '{"faithfulness": 1, "policy_score": -Infinity}': "non_finite_score",
    '{"faithfulness": 1e999, "policy_score": 1}': "non_finite_score",
    '{"faithfulness": 1.7, "policy_score": 1}': "score_out_of_range",
    '{"faithfulness": -0.1, "policy_score": 1}': "score_out_of_range",
    '{"faithfulness": 1%s, "policy_score": 1}' % ("0" * 400): "score_out_of_range",
    '{"faithfulness": true, "policy_score": true}': "non_numeric_score",
    '{"faithfulness": "0.99", "policy_score": 1}': "non_numeric_score",
    '{"faithfulness": null, "policy_score": 1}': "non_numeric_score",
    '{"faithfulness": 0.8}': "missing_score",
    "I cannot produce JSON, sorry.": "unparseable",
    "{not json}": "unparseable",
    "": "unparseable",
}


def test_valid_verdict_is_parsed():
    out = judge.parse_judge_response('here: {"faithfulness": 0.8, "policy_score": 1}')
    assert out == {"faithfulness": 0.8, "policy_score": 1.0, "rationale": None}


@pytest.mark.parametrize("text,reason", INVALID.items())
def test_invalid_verdicts_are_rejected_not_clamped(text, reason):
    # v1.2.1 clamped NaN and Infinity to 1.0: a broken judge gave a perfect score.
    with pytest.raises(judge.JudgeError) as exc:
        judge.parse_judge_response(text)
    assert exc.value.reason == reason


def test_valid_scores_are_applied():
    provider = ScriptedProvider(
        "fake", '{"faithfulness": 0.95, "policy_score": 0.9, "rationale": "grounded"}')
    result, calls = asyncio.run(judge.llm_evaluate(
        provider, "answer", "evidence", [], DomainPolicy(min_citation_coverage=0.0),
        Runner(get_settings()), time.monotonic() + 10))
    assert (result.faithfulness, result.policy_score) == (0.95, 0.9)
    assert result.judge == "llm:fake" and result.rationale == "grounded"
    assert result.judge_fallback_reason is None


@pytest.mark.parametrize("verdict,reason", [
    ('{"faithfulness": NaN, "policy_score": NaN}', "non_finite_score"),
    (ConnectionError("down"), "provider_unavailable"),
])
def test_fallback_is_visible_in_response_ledger_and_metrics(make_gateway, db, operator, verdict, reason):
    generator = ScriptedProvider("openai", "An unsupported claim about nothing relevant.")
    judging = ScriptedProvider("anthropic", verdict, quality=0.1)
    gateway = make_gateway(generator, judging, use_llm_judge=True, judge_provider="anthropic")
    before = REGISTRY.get_sample_value(
        "veritygate_judge_fallbacks_total", {"reason": reason}) or 0
    r = run_gateway(gateway.complete(
        CompletionRequest(prompt=GROUNDED, domain="underwriting", risk_level="high"), operator, db))
    assert r.evaluation.judge == "heuristic"
    assert r.evaluation.judge_fallback_reason == reason
    assert r.status.value == "needs_review"  # the broken verdict did not pass it
    stored = ledger.get_entry(db, r.decision_id).provenance["evaluation"]
    assert stored["judge_fallback_reason"] == reason
    assert REGISTRY.get_sample_value(
        "veritygate_judge_fallbacks_total", {"reason": reason}) == before + 1


def test_judge_must_be_approved_for_the_domain(make_gateway, db, operator):
    judging = ScriptedProvider("anthropic", '{"faithfulness": 1, "policy_score": 1}')
    policy = DomainPolicy(domain="default", approved_providers=["openai"])
    gateway = make_gateway(ScriptedProvider("openai", "text"), judging, use_llm_judge=True,
                           judge_provider="anthropic",
                           policies=PolicyRegistry({"default": policy}))
    r = run_gateway(gateway.complete(CompletionRequest(prompt="x"), operator, db))
    assert r.evaluation.judge_fallback_reason == "judge_not_approved"
    assert judging.calls == []


def test_perfect_judge_cannot_release_a_banned_phrase(make_gateway, db, operator):
    judging = ScriptedProvider("anthropic", '{"faithfulness": 1, "policy_score": 1}', quality=0)
    gateway = make_gateway(ScriptedProvider("openai", "Approval is guaranteed."), judging,
                           use_llm_judge=True, judge_provider="anthropic")
    r = run_gateway(gateway.complete(CompletionRequest(prompt=GROUNDED, domain="logistics", use_rag=False), operator, db))
    assert r.evaluation.judge == "llm:anthropic" and r.status.value == "rejected"


def test_the_judges_sentence_is_not_kept(make_gateway, db, operator):
    """It can quote an answer that is withheld now, or erased later."""
    judging = ScriptedProvider("anthropic", '{"faithfulness": 1, "policy_score": 1, '
                                            '"rationale": "It says: pay nine million."}', quality=0)
    gateway = make_gateway(ScriptedProvider("openai", "Pay nine million."), judging,
                           use_llm_judge=True, judge_provider="anthropic")
    r = run_gateway(gateway.complete(CompletionRequest(
        prompt=GROUNDED, domain="underwriting", risk_level="high"), operator, db))
    assert r.evaluation.judge == "llm:anthropic" and r.status.value == "needs_review"
    assert "nine million" not in r.model_dump_json()
    assert "nine million" not in ledger.list_events(db, decision_id=r.decision_id)[0].envelope
