"""Gateway orchestration: the end-to-end VerityGate pipeline.

route -> retrieve -> complete -> evaluate -> gate -> ledger -> observe
"""
import time
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from . import __version__
from .cache import SemanticCache
from .cache_redis import RedisSemanticCache
from .config import Settings
from .core.hashing import stable_hash
from .evaluation import judge as llm_judge
from .evaluation import pipeline as evaluation
from .governance import ledger
from .governance.policy import PolicyRegistry
from .governance.risk import decide_gate
from .observability import (
    CACHE_HITS,
    COST,
    EVAL_FAILURES,
    GATE_OUTCOMES,
    LATENCY,
    REQUESTS,
)
from .providers.base import BaseProvider
from .providers.router import ProviderRouter
from .rag.retriever import Retriever, format_context
from .schemas import CompletionRequest, CompletionResponse, DomainPolicy, GateStatus


class Gateway:
    def __init__(self, settings: Settings, router: ProviderRouter,
                 retriever: Retriever, cache: SemanticCache | RedisSemanticCache,
                 policies: PolicyRegistry) -> None:
        self.settings = settings
        self.router = router
        self.retriever = retriever
        self.cache = cache
        self.policies = policies

    async def complete(self, req: CompletionRequest, db: Session) -> CompletionResponse:
        start = time.perf_counter()
        provider = self.router.select(req.risk_level, forced=req.provider)
        policy = self.policies.resolve(req.domain)
        scope = stable_hash([
            __version__, req.domain, req.risk_level.value, req.use_rag, req.provider,
            provider.profile.name, getattr(provider, "model", None),
            self.settings.use_llm_judge, policy.model_dump(mode="json"),
        ])
        REQUESTS.labels(provider=provider.profile.name, risk_level=req.risk_level.value).inc()

        payload = self.cache.get(req.prompt, scope=scope)
        if payload is None:
            response, raw_output = await self._generate(req, provider, policy)
        else:
            CACHE_HITS.inc()
            response = CompletionResponse(**payload)
            response.decision_id = uuid.uuid4().hex
            response.created_at = datetime.utcnow()
            response.cached = True
            response.cost_usd = 0.0
            raw_output = response.output  # Only allowed outputs enter the cache.

        response.latency_ms = round((time.perf_counter() - start) * 1000, 2)
        ledger.record_decision(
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
        )
        LATENCY.observe(response.latency_ms)
        GATE_OUTCOMES.labels(status=response.status.value).inc()
        if not response.cached and response.status == GateStatus.allowed:
            self.cache.put(req.prompt, response.model_dump(mode="json"), scope=scope)
        return response

    async def _generate(
        self, req: CompletionRequest, provider: BaseProvider, policy: DomainPolicy
    ) -> tuple[CompletionResponse, str]:
        context, citations = ("", [])
        if req.use_rag:
            context, citations = self.retriever.retrieve(req.prompt, domain=req.domain)

        result = await provider.complete(req.prompt, context=context)
        COST.labels(provider=result.provider).inc(result.cost_usd)

        evaluation_result = None
        if self.settings.use_llm_judge:
            evaluation_result = await llm_judge.llm_evaluate(
                provider, result.text, context, citations, policy
            )
        if evaluation_result is None:
            evaluation_result = evaluation.evaluate(
                result.text, context, citations, policy
            )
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
            created_at=datetime.utcnow(),
        )

        return response, result.text
