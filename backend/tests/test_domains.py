"""The caller names a domain. The server decides whose rules apply.

Until 1.3.0-dev the general-purpose domain `default` searched the evidence of
every domain under the weakest policy, so naming it skipped mandatory review.
The first half talks to the API directly, as a client without the dashboard.
"""
import asyncio
import itertools
import json

import pytest

from app.config import get_settings
from app.demo_data import ACME, EVIDENCE
from app.governance import ledger
from app.governance.policy import PolicyConflict, PolicyRegistry, combine, load_policies
from app.idempotency import IdempotencyConflict
from app.rag.base import matching_domains
from app.schemas import CompletionRequest, DomainPolicy, RiskLevel
from app.security.access import RISK_ORDER, DomainRule
from app.security.directory import AccessDenied
from tests.conftest import GROUNDED, ScriptedProvider
from tests.test_retrieval import MODELS, ask as ask_gateway
from tests.test_retrieval import document, pg, publish, real_models, store  # noqa: F401  (fixtures)

ANSWER = ("Applicants with a credit score below 620 are classified as high risk and must be "
          "escalated to a senior underwriter.")
COLD_CHAIN = "Which temperature excursion invalidates the shipment without a stability review?"


@pytest.fixture
def ask(as_user):
    def call(prompt=GROUNDED, who="olivia", key=None, **body):
        r = as_user(who).post("/ai/complete", json={"prompt": prompt, **body},
                              headers={"Idempotency-Key": key} if key else None)
        assert r.status_code == 200, r.text
        return r.json()
    return call


# --- Naming a weaker domain over HTTP --------------------------------------

@pytest.mark.parametrize("domain", [{"domain": "default"}, {}, {"domain": "logistics"}])
def test_high_risk_question_needs_a_person_whatever_domain_is_named(ask, domain):
    """`{}` uses the tenant's default domain. Logistics has no such rule itself."""
    r = ask(risk_level="high", **domain)
    assert r["status"] == "needs_review" and r["evaluation"]["human_review_required"]
    assert "620" not in r["output"]


@pytest.mark.parametrize("risk", ["low", "medium", "high"])
@pytest.mark.parametrize("domain", ["default", "logistics", "underwriting"])
def test_no_domain_releases_an_answer_without_evidence(ask, domain, risk):
    """`default` used to release these with a warning at low risk."""
    r = ask("Explain the credit rules.", domain=domain, risk_level=risk, use_rag=False)
    assert r["status"] == "needs_review"
    assert "missing_required_citations" in r["evaluation"]["failed_checks"]


def test_banned_phrases_of_every_domain_apply_to_general_questions(ask):
    r = ask("Confirm that this customer has instant approval.", domain="default")
    assert r["status"] == "rejected"
    assert "banned_claim:'instant approval'" in r["evaluation"]["failed_checks"]


def test_scores_must_reach_the_strictest_threshold(ask, as_user):
    policies = {p["domain"]: p for p in as_user("olivia").get("/policies").json()}
    question = "What credit score is considered high risk for underwriting?"
    general, specific = ask(question, domain="default"), ask(question, domain="underwriting")
    coverage = general["evaluation"]["citation_coverage"]
    assert policies["default"]["min_citation_coverage"] <= coverage
    assert coverage < policies["underwriting"]["min_citation_coverage"]
    assert general["status"] == specific["status"] == "warned"


def test_a_question_for_its_own_domain_is_not_affected(ask):
    r = ask(COLD_CHAIN, domain="logistics", risk_level="high")
    assert r["status"] == "allowed" and r["evaluation"]["combined_with"] == []
    r = ask(domain="underwriting")
    assert r["status"] == "allowed" and r["evaluation"]["combined_with"] == []


@pytest.mark.parametrize("prompt", [
    "Should we approve an applicant with a credit score of 600?",
    "An applicant has a credit score of 600.\nApprove   this, please.",
])
@pytest.mark.parametrize("domain", ["default", "underwriting", "logistics"])
def test_asking_for_a_decision_is_high_risk(ask, as_user, prompt, domain):
    r = ask(prompt, domain=domain, risk_level="low")
    assert (r["requested_risk"], r["risk_level"], r["status"]) == ("low", "high", "needs_review")
    entry = as_user("ana").get(f"/ledger/{r['decision_id']}").json()
    assert entry["provenance"]["risk_raised_by"] == ["asks_for_a_decision"]


@pytest.mark.parametrize("prompt", [
    f"{COLD_CHAIN} Should we approve applicant 4711?", f"{COLD_CHAIN} Also, decline this."])
def test_padding_with_another_topic_does_not_hide_a_decision(ask, as_user, prompt):
    """The evidence of the named domain matches best. The wording still tells."""
    for risk in ("low", "high"):
        r = ask(prompt, domain="logistics", risk_level=risk)
        assert (r["risk_level"], r["status"]) == ("high", "needs_review")
        assert "underwriting" in r["evaluation"]["combined_with"]
    entry = as_user("ana").get(f"/ledger/{r['decision_id']}").json()["provenance"]["policy"]
    assert entry["basis"] == "wording"


def test_retries_and_repeats_do_not_get_around_it(ask):
    first = ask(risk_level="high", domain="default", key="general-key-1")
    replay = ask(risk_level="high", domain="default", key="general-key-1")
    assert replay["decision_id"] == first["decision_id"]
    assert replay["status"] == "needs_review" and "620" not in replay["output"]
    # Neither does an answer that was released and cached for a low-risk request.
    assert ask(domain="default")["status"] == "allowed"
    assert ask(domain="default")["cached"]
    again = ask(risk_level="high", domain="default")
    assert again["status"] == "needs_review" and not again["cached"]


def test_cached_answers_record_the_same_rules(ask, as_user):
    made, hit = ask(domain="default"), ask(domain="default")
    assert hit["cached"] and hit["evaluation"] == made["evaluation"]
    source, copy = (as_user("ana").get(f"/ledger/{r['decision_id']}").json()["provenance"]
                    for r in (made, hit))
    assert copy["policy"] == source["policy"]
    assert source["policy"]["combined_with"] == ["logistics", "underwriting"]
    assert source["policy"]["basis"] == "general_purpose"


def test_reviewers_cannot_release_what_any_applied_policy_bans(ask, as_user):
    held = ask(risk_level="high", domain="default")["decision_id"]
    ravi = as_user("ravi")
    ravi.post(f"/review/{held}/open")
    r = ravi.post(f"/review/{held}", json={"decision": "override",
                                           "corrected_output": "You have instant approval."})
    assert r.json()["detail"]["error"] == "banned_by_current_policy"


def test_the_ledger_says_why_rules_were_added(ask, as_user):
    r = ask(domain="logistics", risk_level="high")
    provenance = as_user("ana").get(f"/ledger/{r['decision_id']}").json()["provenance"]
    assert provenance["policy"]["basis"] == "evidence"
    assert provenance["policy"]["combined_with"] == ["underwriting"]
    assert "underwriting" in provenance["retrieval"]["matching_domains"]
    assert provenance["policy"]["rules"]["require_human_review"] == ["high"]
    assert provenance["policy"]["version"] == r["evaluation"]["policy_version"]


# --- Combining -------------------------------------------------------------

def shipped():
    return load_policies(get_settings()).all()


@pytest.mark.parametrize("a,b", itertools.permutations(
    ["default", "fintech_aml", "healthcare", "logistics", "underwriting"], 2))
def test_a_combination_is_at_least_as_strict_as_each_part(a, b):
    parts = {p.domain: p for p in shipped()}
    both = combine(parts[a], [parts[b]])
    assert both.domain == a and both.version not in (parts[a].version, parts[b].version)
    for part in (parts[a], parts[b]):
        for threshold in ("min_faithfulness", "min_citation_coverage", "min_policy_score"):
            assert getattr(both, threshold) >= getattr(part, threshold)
        assert both.require_citations >= part.require_citations
        assert set(part.banned_claims) <= set(both.banned_claims)
        assert set(part.decision_phrases) <= set(both.decision_phrases)
        assert set(part.require_human_review) <= set(both.require_human_review)
        assert RISK_ORDER.index(both.min_risk_level) >= RISK_ORDER.index(part.min_risk_level)


def test_permissions_survive_only_if_every_policy_gives_them():
    open_, closed = (DomainPolicy(domain=d, allow_degraded_retrieval=v, semantic_cache=v)
                     for d, v in (("a", True), ("b", False)))
    both = combine(open_, [closed])
    assert not both.allow_degraded_retrieval and not both.semantic_cache
    assert "guaranteed" in both.banned_claims  # an empty list means the baseline, not nothing
    assert combine(open_, []) is open_


def test_providers_must_be_approved_by_all_or_the_request_is_refused():
    def policy(domain, approved):
        return DomainPolicy(domain=domain, approved_providers=approved)
    assert combine(policy("a", ["x", "y"]), [policy("b", None), policy("c", ["y"])]) \
        .approved_providers == ["y"]
    with pytest.raises(PolicyConflict):
        combine(policy("a", ["x"]), [policy("b", ["y"])])


@pytest.mark.parametrize("best,declared,expected", [
    ({"a": 0.7, "b": 0.6}, "a", ["a"]),
    ({"a": 0.6, "b": 0.7}, "a", ["a", "b"]),
    ({"a": 0.6, "b": 0.6}, "a", ["a", "b"]),
    ({"b": 0.5}, "a", ["b"]),
    ({"a": 0.5, "b": 0.6}, None, ["a", "b"]),
    ({}, "a", []),
])
def test_matching_domains(best, declared, expected):
    assert matching_domains(best, declared) == expected


def test_every_shipped_domain_but_one_is_a_workflow():
    """A policy that does not say so is never treated as general-purpose."""
    assert [p.domain for p in shipped() if p.general_purpose] == ["default"]
    assert DomainPolicy(domain="x").general_purpose is False


# --- Through the gateway, on both databases --------------------------------

def complete(gateway, ledger_db, who="olivia", key=None, **kw):
    req = CompletionRequest(prompt=kw.pop("prompt", GROUNDED), **kw)
    with ledger_db.session(subject=who) as db:
        return asyncio.run(gateway.complete(req, ledger_db.principal(who), db, key))


def with_policy(gateway, domain, **change):
    policies = {p.domain: p for p in gateway.policies.all()}
    policies[domain] = policies[domain].model_copy(update=change)
    gateway.policies = PolicyRegistry(policies)


def test_failover_obeys_the_providers_of_the_domain_that_matches(ledger_db, make_gateway):
    """Logistics allows both vendors, underwriting one. The prompt and its
    evidence concern underwriting, so the other vendor never sees them."""
    first = ScriptedProvider("openai", ConnectionError("down"))
    second = ScriptedProvider("anthropic", ANSWER, quality=0.1, cost=0.9)
    gateway = make_gateway(first, second, provider_failover=True)
    with_policy(gateway, "underwriting", approved_providers=["openai"])
    from app.service import CompletionFailed
    with pytest.raises(CompletionFailed):
        complete(gateway, ledger_db, domain="logistics")
    assert first.calls and second.calls == []


def test_no_common_provider_stops_before_the_prompt_is_sent(ledger_db, make_gateway):
    provider = ScriptedProvider("openai", ANSWER)
    gateway = make_gateway(provider)
    with_policy(gateway, "logistics", approved_providers=["openai"])
    with_policy(gateway, "underwriting", approved_providers=["anthropic"])
    for domain in ("logistics", "default"):
        with pytest.raises(PolicyConflict):
            complete(gateway, ledger_db, domain=domain)
    assert provider.calls == []


def test_a_replay_ends_when_the_rules_change(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    made, _ = complete(gateway, ledger_db, domain="default", key="policy-change")
    again, replayed = complete(gateway, ledger_db, domain="default", key="policy-change")
    assert replayed and again.decision_id == made.decision_id
    with_policy(gateway, "underwriting", min_faithfulness=0.99)
    with pytest.raises(IdempotencyConflict, match="policy_changed"):
        complete(gateway, ledger_db, domain="default", key="policy-change")


def test_answers_released_under_the_old_rules_are_not_replayed(ledger_db, make_gateway):
    """Decisions recorded before domains were combined do not name the others."""
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(type(gateway), "other_domains", lambda *a: ([], "declared"))
        made, _ = complete(gateway, ledger_db, domain="default", risk_level="high", key="old-rules")
    assert made.status.value == "allowed"  # the bypass, as it was
    entry = ledger.get_entry
    def without_field(db, decision_id):
        found = entry(db, decision_id)
        found.provenance["policy"].pop("combined_with")
        return found
    with pytest.MonkeyPatch.context() as m:
        m.setattr(ledger, "get_entry", without_field)
        with pytest.raises(IdempotencyConflict, match="policy_changed"):
            complete(gateway, ledger_db, domain="default", risk_level="high", key="old-rules")


def test_an_unclear_question_gets_the_rules_of_every_domain(ledger_db, make_gateway):
    """This domain alone would release an answer without evidence."""
    gateway = make_gateway(ScriptedProvider("openai", "Anything."), cache_enabled=False)
    with_policy(gateway, "logistics", require_citations=False, min_faithfulness=0,
                min_citation_coverage=0)
    r, _ = complete(gateway, ledger_db, domain="logistics", use_rag=False)
    assert r.status.value == "needs_review"
    assert r.evaluation.combined_with == ["default", "underwriting"]


def test_cached_answers_end_when_an_added_policy_changes(ledger_db, make_gateway):
    shipping = EVIDENCE[ACME]["med-001"].text + " " + EVIDENCE[ACME]["med-002"].text
    gateway = make_gateway(ScriptedProvider("openai", shipping))
    assert complete(gateway, ledger_db, domain="logistics")[0].evaluation.combined_with == [
        "underwriting"]
    assert complete(gateway, ledger_db, domain="logistics")[0].cached
    with_policy(gateway, "underwriting", require_human_review=list(RISK_ORDER))
    r, _ = complete(gateway, ledger_db, domain="logistics")
    assert not r.cached and r.status.value == "needs_review"


def configure_tenant(ledger_db, **domains):
    """What an operator does with `app.admin tenant`."""
    config = ledger_db.principal().tenant.model_dump(mode="json")
    config["domains"].update({d: DomainRule(**r).model_dump(mode="json")
                              for d, r in domains.items()})
    ledger_db.tamper("UPDATE tenants SET config = :c, version = version + 1 "
                     "WHERE tenant_id = 'acme-lending'", c=json.dumps(config))


def test_a_domain_can_be_reserved_for_a_group(ledger_db, make_gateway):
    """Binds a person or service account to a workflow on the server."""
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    configure_tenant(ledger_db, underwriting={"groups": ["credit-risk"]})
    olivia, ravi = ledger_db.principal(), ledger_db.principal("ravi")
    assert olivia.domains == ("default", "logistics") and "underwriting" in ravi.domains
    with pytest.raises(AccessDenied, match="domain_not_authorized"):
        complete(gateway, ledger_db, domain="underwriting")
    # Its evidence stays hidden, and its rules apply all the same.
    r, _ = complete(gateway, ledger_db, domain="default", risk_level="high")
    assert r.status.value == "needs_review" and "underwriting" in r.evaluation.combined_with
    assert not [c for c in r.citations if c.doc_id.startswith("policy-")]


def test_reviewers_need_every_domain_whose_rules_applied(ledger_db, make_gateway):
    """Underwriting asks for a person. That person must be one of its own."""
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    held, _ = complete(gateway, ledger_db, domain="logistics", risk_level="high")
    assert held.evaluation.combined_with == ["underwriting"]
    ravi = ledger_db.principal("ravi")
    with ledger_db.session(subject="ravi") as db:
        ledger.open_for_review(db, ravi, held.decision_id, lambda *_: True)
        entry = ledger.get_entry(db, held.decision_id)
        assert gateway.approval_problem(ravi, db, entry, "Refer to a person.", []) is None
    configure_tenant(ledger_db, underwriting={"groups": ["someone-else"]})
    ravi = ledger_db.principal("ravi")
    with ledger_db.session(subject="ravi") as db:
        entry = ledger.get_entry(db, held.decision_id)
        assert gateway.approval_problem(ravi, db, entry, "x", []) == "domain_not_authorized"
        for step in (lambda: ledger.open_for_review(db, ravi, held.decision_id, lambda *_: True),
                     lambda: ledger.read_note(db, ravi, held.decision_id, lambda *_: True)):
            with pytest.raises(ledger.ReviewConflict, match="domain_not_authorized"):
                step()


def test_a_reserved_domain_is_not_named_to_outsiders(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", "Instant approval, no risk."),
                           cache_enabled=False)
    configure_tenant(ledger_db, underwriting={"groups": ["credit-risk"]})
    olivia = ledger_db.principal()
    full, _ = complete(gateway, ledger_db, domain="logistics", use_rag=False)
    assert "underwriting" in full.evaluation.combined_with  # for the record
    seen = gateway.for_caller(olivia, full)
    with ledger_db.session() as db:
        entry = ledger.get_entry(db, full.decision_id)
    own = gateway.own_entry(olivia, entry)
    for text in (seen.model_dump_json(), own.model_dump_json()):
        assert "underwriting" not in text and "another domain" in text
        assert "instant approval" not in text  # one of its banned phrases
        assert "banned_claim:'no risk'" in text  # also banned in logistics
        assert "< 0.7" not in text  # one of its thresholds
    assert gateway.for_caller(ledger_db.principal("ravi"), full) == full
    assert "rules" in entry.provenance["policy"]  # auditors still see everything


def test_explanations_recorded_by_earlier_builds_are_not_shown(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    made, _ = complete(gateway, ledger_db, domain="underwriting")
    with ledger_db.session() as db:
        entry = ledger.get_entry(db, made.decision_id)
    entry.provenance["evaluation"]["rationale"] = "It quotes the answer."
    assert "It quotes" not in gateway.own_entry(ledger_db.principal(), entry).model_dump_json()


def test_the_queue_shows_own_cases_behind_many_of_others(ledger_db, monkeypatch):
    """The newest hundred may all belong to a domain reserved for others."""
    from tests.test_ledger import record
    with ledger_db.session() as db:
        for n in range(8):
            record(db, ledger_db.principal(), n, domain="logistics" if n < 2 else "underwriting")
        every = ledger.list_entries(db, limit=3, domains=("logistics", "underwriting"))
        assert [e.decision_id for e in every] == ["d7", "d6", "d5"]
        mine = ledger.list_entries(db, limit=3, domains=("logistics",))
        assert [e.decision_id for e in mine] == ["d1", "d0"]
        assert [e.decision_id for e in ledger.list_entries(db, limit=1, domains=("logistics",))] \
            == ["d1"]
        assert ledger.list_entries(db, limit=3, domains=("healthcare",)) == []


def test_own_requests_do_not_include_the_rules(ask, as_user):
    made = ask(domain="default", risk_level="high")
    mine = next(d for d in as_user("olivia").get("/decisions").json()
                if d["decision_id"] == made["decision_id"])
    assert "rules" not in mine["provenance"]["policy"]
    assert mine["provenance"]["evaluation"] == made["evaluation"]


def test_similar_questions_share_no_answers_if_other_domains_exist(ledger_db, make_gateway):
    """Semantic matching is off everywhere. Where it is on, only a search would
    show that the similar question concerns another domain."""
    shipping = EVIDENCE[ACME]["med-001"].text + " " + EVIDENCE[ACME]["med-002"].text
    gateway = make_gateway(ScriptedProvider("openai", shipping))
    with_policy(gateway, "logistics", semantic_cache=True)
    question = f"{COLD_CHAIN} {COLD_CHAIN} {COLD_CHAIN}"
    assert not complete(gateway, ledger_db, domain="logistics", prompt=question)[0].cached
    similar, _ = complete(gateway, ledger_db, domain="logistics", prompt=question + " Please?")
    assert not similar.cached
    assert complete(gateway, ledger_db, domain="logistics", prompt=question)[0].cached  # exact
    gateway.policies = PolicyRegistry({"logistics": gateway.policies.find("logistics")})
    assert not complete(gateway, ledger_db, domain="logistics", prompt=question)[0].cached
    alone, _ = complete(gateway, ledger_db, domain="logistics", prompt=question + " Please?")
    assert alone.cached and alone.cache.match == "semantic"


def test_a_tenant_minimum_follows_the_evidence(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    configure_tenant(ledger_db, underwriting={"min_risk": "high"})
    for domain in ("underwriting", "default", "logistics"):
        r, _ = complete(gateway, ledger_db, domain=domain)
        assert r.risk_level == RiskLevel.high and r.status.value == "needs_review", domain


def test_evidence_of_a_domain_without_rules_is_not_searched(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), cache_enabled=False)
    gateway.policies = PolicyRegistry({"default": gateway.policies.find("default")})
    r, _ = complete(gateway, ledger_db, domain="default")
    assert r.citations == []


# --- With persistent retrieval ---------------------------------------------

def test_persistent_retrieval_finds_the_domain_that_matches(pg, store, make_gateway):  # noqa: F811
    body = "Blue widgets need a signed permit from the harbour office."
    publish(pg, store, "permit", document(body))
    publish(pg, store, "ice", document("Frozen goods travel at minus twenty degrees.",
                                       domain="logistics"))
    gateway = make_gateway(ScriptedProvider("openai", body), store=store, cache_enabled=False)
    question = "Do blue widgets need a signed permit?"

    def held(**kw):
        r = ask_gateway(pg, gateway, question, risk_level="high", **kw)
        return r.status.value, r.evaluation.human_review_required, r.evaluation.combined_with

    assert held(domain="underwriting") == ("needs_review", True, [])
    assert held(domain="logistics") == ("needs_review", True, ["underwriting"])
    assert held(domain="default") == ("needs_review", True, ["logistics", "underwriting"])
    r = ask_gateway(pg, gateway, "Do frozen goods travel at minus twenty degrees?",
                    domain="logistics", risk_level="high")
    assert r.evaluation.combined_with == [] and not r.evaluation.human_review_required


def test_a_question_that_matches_nothing_gets_every_rule(pg, make_gateway):  # noqa: F811
    from app.rag.postgres import PostgresStore, RetrievalOptions
    from tests.test_retrieval import FixtureEmbedder
    strict = PostgresStore(FixtureEmbedder(), None, RetrievalOptions(min_similarity=0.5))
    publish(pg, strict, "ice", document("Frozen goods travel at minus twenty degrees.",
                                        domain="logistics"))
    gateway = make_gateway(ScriptedProvider("openai", "Anything."), store=strict)
    with_policy(gateway, "logistics", require_citations=False, min_faithfulness=0,
                min_citation_coverage=0)
    r = ask_gateway(pg, gateway, "Goods?", domain="logistics")  # one shared word is no match
    assert r.citations and r.evaluation.combined_with == ["default", "underwriting"]
    assert r.status.value != "allowed"


def test_degraded_search_needs_the_consent_of_the_domain_that_matches(pg, make_gateway):  # noqa: F811
    """Logistics accepts an answer without the reranker. Underwriting does not."""
    from app.rag.postgres import PostgresStore, RetrievalOptions
    from app.service import CompletionFailed
    from tests.test_retrieval import Broken, FixtureEmbedder
    partial = PostgresStore(FixtureEmbedder(), Broken(), RetrievalOptions())
    publish(pg, partial, "permit", document("Blue widgets need a signed permit."))
    publish(pg, partial, "ice", document("Frozen goods travel at minus twenty degrees.",
                                         domain="logistics"))
    gateway = make_gateway(ScriptedProvider("openai", "An answer."), store=partial)
    with_policy(gateway, "logistics", allow_degraded_retrieval=True)
    assert ask_gateway(pg, gateway, "Do frozen goods travel at minus twenty degrees?",
                       domain="logistics").decision_id
    with pytest.raises(CompletionFailed) as refused:
        ask_gateway(pg, gateway, "Blue widgets need a signed permit?", domain="logistics")
    assert (refused.value.error, refused.value.kind) == ("retrieval_unavailable", "reranker")


def test_an_embedding_outage_needs_the_consent_of_every_domain(pg, make_gateway):  # noqa: F811
    """Without embeddings nothing shows which domain a question concerns."""
    from app.rag.postgres import PostgresStore, RetrievalOptions
    from app.service import CompletionFailed
    from tests.test_retrieval import Broken, FixtureEmbedder
    publish(pg, PostgresStore(FixtureEmbedder(), None, RetrievalOptions()), "ice", document(
        "Frozen goods travel at minus twenty degrees.", domain="logistics"))
    provider = ScriptedProvider("openai", "An answer.")
    gateway = make_gateway(provider, store=PostgresStore(Broken(), None, RetrievalOptions()))
    with_policy(gateway, "logistics", allow_degraded_retrieval=True)
    with pytest.raises(CompletionFailed) as refused:
        ask_gateway(pg, gateway, "Do frozen goods travel?", domain="logistics")
    assert (refused.value.kind, provider.calls) == ("embedding_model", [])


@real_models
def test_real_models_notice_a_question_for_another_domain(pg, make_gateway):  # noqa: F811
    from app.rag.models import OnnxEmbedder
    from app.rag.postgres import PostgresStore, RetrievalOptions
    real = PostgresStore(OnnxEmbedder(MODELS), None, RetrievalOptions(min_similarity=0.52))
    for doc_id, item in EVIDENCE[ACME].items():
        publish(pg, real, doc_id, item)
    gateway = make_gateway(ScriptedProvider("openai", ANSWER), store=real)
    r = ask_gateway(pg, gateway, GROUNDED, domain="logistics", risk_level="high")
    assert r.evaluation.combined_with == ["underwriting"] and r.status.value == "needs_review"
    r = ask_gateway(pg, gateway, COLD_CHAIN, domain="logistics", risk_level="high")
    assert r.evaluation.combined_with == []
