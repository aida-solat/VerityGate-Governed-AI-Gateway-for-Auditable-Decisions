"""Gateway orchestration: the end-to-end VerityGate pipeline.

route -> cache | (retrieve -> complete -> evaluate -> gate) -> ledger -> respond

A response is returned only after its ledger event is committed. If no approved
provider answers, or the ledger cannot be written, nothing is released.
"""
import time
import uuid
from datetime import datetime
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
from .governance import ledger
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
    REQUESTS,
)
from .providers import runner
from .providers.base import BaseProvider
from .providers.errors import ProviderFailure
from .providers.prompts import SYSTEM_PROMPT
from .providers.router import ProviderRouter
from .rag.retriever import Retriever, format_context
from .schemas import (
    CacheProvenance,
    Citation,
    CompletionRequest,
    CompletionResponse,
    DomainPolicy,
    EvaluationResult,
    GateStatus,
    RiskLevel,
)


class CompletionFailed(Exception):
    """No answer was produced. The failure is already in the ledger."""

    def __init__(self, request_id: str, failure: ProviderFailure, event_hash: str) -> None:
        super().__init__(str(failure))
        self.request_id = request_id
        self.failure = failure
        self.event_hash = event_hash


class Gateway:
    def __init__(self, settings: Settings, router: ProviderRouter,
                 retriever: Retriever, cache: DecisionCache | RedisDecisionCache,
                 policies: PolicyRegistry) -> None:
        self.settings = settings
        self.router = router
        self.retriever = retriever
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
        })[:16]

    async def complete(self, req: CompletionRequest, db: Session) -> CompletionResponse:
        start = time.perf_counter()
        policy = self.policies.resolve(req.domain)
        plan = self.router.plan(req.risk_level, req.provider, policy.approved_providers)
        REQUESTS.labels(provider=plan[0].profile.name, risk_level=req.risk_level.value).inc()

        corpus_version = self.retriever.store.version
        config_version = self.config_version
        # Everything that shaped the answer except the prompt.
        scope = stable_hash({
            "domain": req.domain,
            "risk_level": req.risk_level.value,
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
                "requested_domain": req.domain,
                "fallback_to_default": _is_fallback(req, policy),
                "rules": policy.model_dump(mode="json", exclude={"version"}),
            },
            "corpus_version": corpus_version,
            "config_version": config_version,
            "app_version": __version__,
            "evaluator_version": evaluation.EVALUATOR_VERSION,
        }

        response = await self._from_cache(req, policy, scope, db)
        if response is not None:
            raw_output = response.output  # Only allowed outputs enter the cache.
            assert response.cache is not None
            provenance["cache"] = response.cache.model_dump(mode="json")
            provenance["provider"] = {"mode": self.router.mode, "name": response.provider,
                                      "attempts": []}
        else:
            try:
                response, raw_output, provenance["provider"] = await self._generate(
                    req, plan, policy
                )
            except ProviderFailure as failure:
                request_id = uuid.uuid4().hex
                event = await run_in_threadpool(
                    ledger.record_provider_failure, db, request_id=request_id,
                    payload={
                        **provenance,
                        "risk_level": req.risk_level.value,
                        "prompt_hash": stable_hash(req.prompt),
                        "failure": failure.kind.value,
                        "provider": {"mode": self.router.mode,
                                     "attempts": [a.as_dict() for a in failure.attempts]},
                        "answer_released": False,
                    },
                )
                raise CompletionFailed(request_id, failure, event.event_hash) from failure

        response.latency_ms = round((time.perf_counter() - start) * 1000, 2)
        # In a thread: waiting for the writer lock must not stall the event loop.
        rec, event = await run_in_threadpool(
            ledger.record_decision,
            db,
            decision_id=response.decision_id,
            status=response.status,
            risk_level=req.risk_level,
            provider=response.provider,
            domain=req.domain,
            prompt=req.prompt,
            output=raw_output,
            evidence=format_context(response.citations),
            citations=response.citations,
            evaluation=response.evaluation,
            cost_usd=response.cost_usd,
            latency_ms=response.latency_ms,
            cached=response.cached,
            provenance=provenance,
        )
        response.created_at = rec.created_at
        response.ledger_seq = event.seq
        response.ledger_event_hash = event.event_hash

        LATENCY.observe(response.latency_ms)
        GATE_OUTCOMES.labels(status=response.status.value).inc()
        if (self.settings.cache_enabled and not response.cached
                and response.status == GateStatus.allowed):
            await run_in_threadpool(
                self.cache.put, req.prompt, response.model_dump(mode="json"), scope
            )
        return response

    async def _from_cache(self, req: CompletionRequest, policy: DomainPolicy,
                          scope: str, db: Session) -> CompletionResponse | None:
        if not self.settings.cache_enabled:
            return None
        semantic = policy.semantic_cache and req.risk_level == RiskLevel.low
        hit = await run_in_threadpool(self.cache.get, req.prompt, scope, semantic=semantic)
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
        assert response.ledger_event_hash is not None
        response.cache = CacheProvenance(
            match=hit.match,
            similarity=hit.similarity,
            source_decision_id=response.decision_id,
            source_event_hash=response.ledger_event_hash,
            source_created_at=response.created_at,
        )
        response.decision_id = uuid.uuid4().hex
        response.cached = True
        response.cost_usd = 0.0
        return response

    async def _generate(
        self, req: CompletionRequest, plan: list[BaseProvider], policy: DomainPolicy
    ) -> tuple[CompletionResponse, str, dict[str, Any]]:
        context, citations = ("", [])
        if req.use_rag:
            context, citations = self.retriever.retrieve(req.prompt, domain=req.domain)

        result, provider, attempts = await runner.run(plan, req.prompt, context, self.settings)
        COST.labels(provider=result.provider).inc(result.cost_usd)

        # From here on nothing depends on which provider answered: a failover
        # answer passes the same evaluation and gate as a first-choice one.
        evaluation_result = await self._evaluate(
            provider, result.text, context, citations, policy
        )
        evaluation_result.policy_fallback = _is_fallback(req, policy)
        for check in evaluation_result.failed_checks:
            EVAL_FAILURES.labels(check=check.split()[0].split(":")[0]).inc()

        status = decide_gate(req.risk_level, evaluation_result)

        # Blocked outputs are not surfaced verbatim to the caller.
        surfaced = result.text
        if status in (GateStatus.needs_review, GateStatus.rejected):
            surfaced = (
                f"[{status.value}] Output withheld pending governance. "
                f"Failed checks: {', '.join(evaluation_result.failed_checks) or 'risk policy'}."
            )

        response = CompletionResponse(
            decision_id=uuid.uuid4().hex,
            status=status,
            output=surfaced,
            provider=result.provider,
            risk_level=req.risk_level,
            citations=citations,
            evaluation=evaluation_result,
            cost_usd=result.cost_usd,
            latency_ms=0.0,
            cached=False,
            created_at=datetime.utcnow(),  # replaced by the ledger's timestamp
        )
        return response, result.text, {
            "mode": self.router.mode,
            "name": provider.profile.name,
            "model": provider.model,
            "failed_over": provider is not plan[0],
            "attempts": [a.as_dict() for a in attempts],
        }

    async def _evaluate(self, provider: BaseProvider, output: str, context: str,
                        citations: list[Citation], policy: DomainPolicy) -> EvaluationResult:
        reason = None
        if self.settings.use_llm_judge:
            judge = self.router.providers.get(self.settings.judge_provider, provider)
            approved = policy.approved_providers
            if (self.router.mode == "live" and approved is not None
                    and judge.profile.name not in approved):
                reason = "judge_not_approved"
            else:
                try:
                    return await llm_judge.llm_evaluate(
                        judge, output, context, citations, policy, self.settings
                    )
                except llm_judge.JudgeError as exc:
                    reason = exc.reason
            JUDGE_FALLBACKS.labels(reason=reason).inc()
        return evaluation.evaluate(
            output, context, citations, policy, judge_fallback_reason=reason
        )


def _is_fallback(req: CompletionRequest, policy: DomainPolicy) -> bool:
    return bool(req.domain) and policy.domain != req.domain
