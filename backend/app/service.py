"""Gateway orchestration: the end-to-end VerityGate pipeline.

authorize -> cache | (retrieve -> complete -> evaluate -> gate) -> ledger -> respond

A response is returned only after its ledger event is committed, and the
caller's access and the cited evidence are checked again in that transaction.
If anything required is missing, nothing is released.
"""
import time
import uuid
from typing import Any

from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from . import __version__
from .cache import DecisionCache
from .cache_redis import RedisDecisionCache
from .config import Settings
from .core.hashing import stable_hash
from .evaluation import judge as llm_judge
from .evaluation import pipeline as evaluation
from .governance import checkpoints, ledger
from .governance.policy import PolicyRegistry
from .governance.risk import decide_gate
from .observability import (
    CACHE_HITS,
    CACHE_REJECTED,
    COST,
    EVAL_FAILURES,
    GATE_OUTCOMES,
    JUDGE_FALLBACKS,
    LATENCY,
    RELEASES_BLOCKED,
    REQUESTS,
)
from .providers import runner
from .providers.base import BaseProvider
from .providers.errors import ProviderFailure
from .providers.prompts import SYSTEM_PROMPT
from .providers.router import ProviderRouter
from .rag.base import EvidenceStore, RetrievalUnavailable, SearchResult, build_context
from .schemas import (
    CacheProvenance,
    Citation,
    CompletionRequest,
    CompletionResponse,
    DecisionOutcome,
    DomainPolicy,
    EvaluationResult,
    GateStatus,
    Receipt,
    RiskLevel,
)
from .security.access import Principal, highest_risk
from .security.directory import AccessDenied, still_authorized


class CompletionFailed(Exception):
    """No answer was produced. The failure is already in the ledger."""

    def __init__(self, request_id: str, error: str, kind: str, http_status: int,
                 attempts: list[dict], receipt: Receipt) -> None:
        super().__init__(f"{error}: {kind}")
        self.request_id = request_id
        self.error = error
        self.kind = kind
        self.http_status = http_status
        self.attempts = attempts
        self.receipt = receipt


def receipt_for(event) -> Receipt:
    return Receipt(tenant_id=event.tenant_id, seq=event.seq, event_hash=event.event_hash)


class Gateway:
    def __init__(self, settings: Settings, router: ProviderRouter, store: EvidenceStore,
                 cache: DecisionCache | RedisDecisionCache, policies: PolicyRegistry) -> None:
        self.settings = settings
        self.router = router
        self.store = store
        self.cache = cache
        self.policies = policies

    @property
    def config_version(self) -> str:
        """Digest of the settings and code versions that can change an answer,
        its evaluation or its routing. Contains no secrets."""
        s = self.settings
        return stable_hash({
            "app": __version__,
            "evaluator": evaluation.EVALUATOR_VERSION,
            "provider_mode": s.provider_mode,
            "routing_strategy": s.routing_strategy,
            "provider_failover": s.provider_failover,
            "models": {n: p.model for n, p in self.router.providers.items()},
            "use_llm_judge": s.use_llm_judge,
            "judge_provider": s.judge_provider,
            "prompts": stable_hash([SYSTEM_PROMPT, llm_judge.JUDGE_PROMPT]),
            "retrieval": self.store.settings_version(),
            "context_max_chars": s.context_max_chars,
        })[:16]

    def authorize_domain(self, principal: Principal,
                         requested: str | None) -> tuple[str, DomainPolicy]:
        """Only domains the tenant was given exist. There is no fallback to a
        weaker policy, and an unknown domain looks like a forbidden one."""
        domain = requested or principal.tenant.default_domain
        if domain is None:
            raise AccessDenied("domain_required")
        policy = self.policies.find(domain)
        if domain not in principal.tenant.domains or policy is None:
            raise AccessDenied("domain_not_authorized")
        return domain, policy

    @staticmethod
    def approved_providers(principal: Principal, policy: DomainPolicy) -> list[str] | None:
        """Providers approved by both the tenant and the policy."""
        lists = [x for x in (principal.tenant.approved_providers, policy.approved_providers)
                 if x is not None]
        return sorted(set.intersection(*map(set, lists))) if lists else None

    async def complete(self, req: CompletionRequest, principal: Principal,
                       db: Session) -> CompletionResponse:
        start = time.perf_counter()
        domain, policy = self.authorize_domain(principal, req.domain)
        # The caller's risk level is a claim. It can be raised, never lowered.
        risk = highest_risk(req.risk_level, policy.min_risk_level,
                            principal.tenant.domains[domain].min_risk)
        approved = self.approved_providers(principal, policy)
        plan = self.router.plan(risk, req.provider, approved)
        REQUESTS.labels(provider=plan[0].profile.name, risk_level=risk.value).inc()

        if self.settings.checkpoint_max_age_seconds:
            await run_in_threadpool(self._require_fresh_checkpoint, db)
        corpus_version = await run_in_threadpool(
            self._corpus_version, db, principal.tenant_id)
        config_version = self.config_version
        # Everything that shaped the answer except the prompt. Access is part of
        # it: a member with other rights, or after a change, never matches.
        scope = stable_hash({
            "tenant": principal.tenant_id,
            "authz_version": principal.authz_version,
            "domain": domain,
            "requested_risk": req.risk_level.value,
            "risk_level": risk.value,
            "use_rag": req.use_rag,
            "forced_provider": req.provider,
            "metadata": req.metadata,
            "plan": [[p.profile.name, p.model] for p in plan],
            "policy_version": policy.version,
            "corpus_version": corpus_version,
            "config_version": config_version,
        })
        provenance: dict[str, Any] = {
            "request": {
                "request_hash": stable_hash([scope, req.prompt]),
                "use_rag": req.use_rag,
                "forced_provider": req.provider,
                "metadata_hash": stable_hash(req.metadata),
            },
            "policy": {
                "version": policy.version,
                "rules": policy.model_dump(mode="json", exclude={"version"}),
            },
            "authz_version": principal.authz_version,
            "corpus_version": corpus_version,
            "config_version": config_version,
            "app_version": __version__,
            "evaluator_version": evaluation.EVALUATOR_VERSION,
        }
        decision_id = uuid.uuid4().hex

        response = await self._from_cache(req, policy, principal, scope, db)
        if response is not None:
            raw_output = response.output  # Only allowed outputs enter the cache.
            assert response.cache is not None
            provenance["cache"] = response.cache.model_dump(mode="json")
            provenance["provider"] = {"mode": self.router.mode, "name": response.provider,
                                      "attempts": []}
        else:
            try:
                (response, raw_output, provenance["provider"],
                 provenance["retrieval"]) = await self._generate(
                    req, domain, risk, plan, policy, approved, principal, db)
            except ProviderFailure as exc:
                await self._fail(db, principal, decision_id, req, domain, risk, provenance,
                                 "provider_failure", exc.kind.value, exc.http_status,
                                 [a.as_dict() for a in exc.attempts])
            except RetrievalUnavailable as exc:
                await self._fail(db, principal, decision_id, req, domain, risk, provenance,
                                 "retrieval_unavailable", exc.reason, 503, [])
        assert response is not None
        response.decision_id = decision_id
        response.latency_ms = round((time.perf_counter() - start) * 1000, 2)

        def release_check(session: Session) -> str | None:
            if not still_authorized(session, principal):
                return "authorization_changed"
            if response.citations and not self.store.still_citable(
                    session, principal.scope, response.citations):
                return "evidence_changed"
            return None

        try:
            # In a thread: waiting for the writer lock must not stall the event loop.
            event = await run_in_threadpool(ledger.record_decision, db, principal,
                                            ledger.NewDecision(
                decision_id=decision_id,
                status=response.status,
                requested_risk=req.risk_level,
                risk_level=risk,
                domain=domain,
                provider=response.provider,
                prompt=req.prompt,
                output=raw_output,
                citations=response.citations,
                evaluation=response.evaluation,
                cost_usd=response.cost_usd,
                latency_ms=response.latency_ms,
                cached=response.cached,
                provenance=provenance,
            ), release_check)
        except ledger.ReleaseBlocked as exc:
            RELEASES_BLOCKED.labels(reason=exc.reason).inc()
            raise
        response.created_at = event.created_at
        response.receipt = receipt_for(event)

        LATENCY.observe(response.latency_ms)
        GATE_OUTCOMES.labels(status=response.status.value).inc()
        searched = provenance.get("retrieval", {})
        if (self.settings.cache_enabled and not response.cached
                and response.status == GateStatus.allowed
                # Not under a key that describes another corpus, and not if
                # part of the search was down.
                and searched.get("corpus_version", corpus_version) == corpus_version
                and not searched.get("degraded")):
            await run_in_threadpool(
                self.cache.put, req.prompt, response.model_dump(mode="json"), scope,
                principal.tenant_id)
        return response

    def _require_fresh_checkpoint(self, db: Session) -> None:
        try:
            checkpoints.require_fresh(db, self.settings.checkpoint_dir,
                                      self.settings.checkpoint_max_age_seconds)
        finally:
            db.rollback()

    def _corpus_version(self, db: Session, tenant_id: str) -> str:
        try:
            return self.store.corpus_version(db, tenant_id)
        finally:
            db.rollback()

    async def _fail(self, db: Session, principal: Principal, decision_id: str,
                    req: CompletionRequest, domain: str, risk: RiskLevel,
                    provenance: dict, error: str, kind: str, http_status: int,
                    attempts: list[dict]) -> None:
        """Record that the request got no answer, then raise."""
        event = await run_in_threadpool(
            ledger.record_event, db, principal, error, {
                **provenance,
                "domain": domain,
                "requested_risk": req.risk_level.value,
                "risk_level": risk.value,
                "prompt_hash": stable_hash(req.prompt),
                "failure": kind,
                "provider": {"mode": self.router.mode, "attempts": attempts},
                "released": False,
            }, decision_id)
        raise CompletionFailed(decision_id, error, kind, http_status, attempts,
                               receipt_for(event))

    async def _from_cache(self, req: CompletionRequest, policy: DomainPolicy,
                          principal: Principal, scope: str,
                          db: Session) -> CompletionResponse | None:
        if not self.settings.cache_enabled:
            return None
        semantic = (policy.semantic_cache and req.risk_level == RiskLevel.low
                    and self.settings.deployment_profile == "demo")
        hit = await run_in_threadpool(self.cache.get, req.prompt, scope, principal.tenant_id,
                                      semantic=semantic)
        if hit is None:
            return None
        try:
            response = CompletionResponse(**hit.payload)
            valid = await run_in_threadpool(ledger.cached_answer_matches_source, db, response)
        except (TypeError, ValueError, KeyError):
            valid = False
        finally:
            db.rollback()  # do not hold a read transaction during generation
        if not valid:
            CACHE_REJECTED.inc()
            return None

        CACHE_HITS.inc()
        assert response.receipt is not None
        response.cache = CacheProvenance(
            match=hit.match,
            similarity=hit.similarity,
            source_decision_id=response.decision_id,
            source_event_hash=response.receipt.event_hash,
        )
        response.receipt = None
        response.cached = True
        response.cost_usd = 0.0
        return response

    async def _generate(
        self, req: CompletionRequest, domain: str, risk: RiskLevel, plan: list[BaseProvider],
        policy: DomainPolicy, approved: list[str] | None, principal: Principal, db: Session,
    ) -> tuple[CompletionResponse, str, dict[str, Any], dict[str, Any]]:
        citations: list[Citation] = []
        retrieval: dict[str, Any] = {"method": "off", "degraded": []}
        if req.use_rag:
            found = await run_in_threadpool(
                self._search, db, principal, req.prompt, domain,
                policy.allow_degraded_retrieval)
            citations = found.citations
            retrieval = {"method": found.method, "degraded": found.degraded,
                         "corpus_version": found.corpus_version}
        # Cite only what the provider was actually shown.
        context, citations = build_context(citations, self.settings.context_max_chars)

        result, provider, attempts = await runner.run(plan, req.prompt, context, self.settings)
        COST.labels(provider=result.provider).inc(result.cost_usd)

        # From here on nothing depends on which provider answered: a failover
        # answer passes the same evaluation and gate as a first-choice one.
        scores = await self._evaluate(provider, result.text, context, citations, policy, approved)
        scores.human_review_required = risk in policy.require_human_review
        for check in scores.failed_checks:
            EVAL_FAILURES.labels(check=check.split()[0].split(":")[0]).inc()

        status = decide_gate(risk, scores)

        # Blocked outputs are not surfaced verbatim to the caller.
        surfaced = result.text
        if status in (GateStatus.needs_review, GateStatus.rejected):
            why = ", ".join(scores.failed_checks) or "the policy requires a person to decide"
            surfaced = f"[{status.value}] Output withheld pending governance. Reason: {why}."

        response = CompletionResponse(
            decision_id="",
            status=status,
            output=surfaced,
            provider=result.provider,
            domain=domain,
            requested_risk=req.risk_level,
            risk_level=risk,
            citations=citations,
            evaluation=scores,
            cost_usd=result.cost_usd,
            latency_ms=0.0,
        )
        return response, result.text, {
            "mode": self.router.mode,
            "name": provider.profile.name,
            "model": provider.model,
            "failed_over": provider is not plan[0],
            "attempts": [a.as_dict() for a in attempts],
        }, retrieval

    def _search(self, db: Session, principal: Principal, prompt: str, domain: str,
                allow_degraded: bool) -> SearchResult:
        try:
            return self.store.search(db, principal.scope, prompt, domain, allow_degraded)
        finally:
            db.rollback()

    async def _evaluate(self, provider: BaseProvider, output: str, context: str,
                        citations: list[Citation], policy: DomainPolicy,
                        approved: list[str] | None) -> EvaluationResult:
        reason = None
        if self.settings.use_llm_judge:
            judge = self.router.providers.get(self.settings.judge_provider, provider)
            if (self.router.mode == "live" and approved is not None
                    and judge.profile.name not in approved):
                reason = "judge_not_approved"
            else:
                try:
                    return await llm_judge.llm_evaluate(
                        judge, output, context, citations, policy, self.settings)
                except llm_judge.JudgeError as exc:
                    reason = exc.reason
            JUDGE_FALLBACKS.labels(reason=reason).inc()
        return evaluation.evaluate(
            output, context, citations, policy, judge_fallback_reason=reason)

    # ----------------------------------------------------------------------
    # After the decision
    # ----------------------------------------------------------------------

    def approval_problem(self, principal: Principal, db: Session, domain: str, text: str | None,
                         citations: list[Citation]) -> str | None:
        """What still forbids releasing a withheld answer. A reviewer can
        overrule scores. They cannot overrule a banned phrase, a domain the
        tenant lost, or evidence that is no longer valid."""
        policy = self.policies.find(domain)
        if policy is None or domain not in principal.tenant.domains:
            return "domain_not_authorized"
        if text is None:
            return "content_redacted"
        if evaluation.policy_score(text, policy.banned_claims)[1]:
            return "banned_by_current_policy"
        if citations and not self.store.still_citable(db, principal.scope, citations):
            return "evidence_changed"
        return None

    def outcome(self, principal: Principal, db: Session, decision_id: str) -> DecisionOutcome:
        """The requester's own decision, with its text only if it was released."""
        entry = ledger.get_entry(db, decision_id)
        if entry is None or not ledger.requested_by(db, decision_id, principal.identity):
            raise ledger.DecisionNotFound(decision_id)
        released = entry.status.value in ledger.RELEASED
        content = ledger.get_content(db, decision_id) if released else None
        corrected = bool(content and content.corrected_output)
        last = [e for e in ledger.list_events(db, decision_id=decision_id)
                if e.event_type in ("decision", "review")][-1]
        return DecisionOutcome(
            decision_id=decision_id, status=entry.status, gate_status=entry.gate_status,
            domain=entry.domain, risk_level=entry.risk_level, released=released,
            output=(content.corrected_output or content.output) if content else None,
            corrected=corrected, created_at=entry.created_at, reviewed_at=entry.reviewed_at,
            receipt=Receipt(tenant_id=principal.tenant_id, seq=last.seq,
                            event_hash=last.event_hash),
        )
