from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

from .enums import GateStatus, RiskLevel
from .evaluation_result import EvaluationResult


class CompletionRequest(BaseModel):
    prompt: str = Field(..., description="The user/application prompt.")
    risk_level: RiskLevel = RiskLevel.low
    domain: Optional[str] = Field(None, description="Vertical context, e.g. 'underwriting'.")
    use_rag: bool = True
    provider: Optional[str] = Field(None, description="Force a provider; otherwise router decides.")
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Caller context. Not sent to the provider or stored; its digest is part "
                    "of the cache key and the ledger event.",
    )


class Citation(BaseModel):
    doc_id: str
    snippet: str
    score: float
    source: Optional[str] = None        # e.g. "credit_policy_v3"
    content_hash: Optional[str] = None  # SHA-256 of the full document text


class CacheProvenance(BaseModel):
    """Where a cached answer came from."""
    match: str                          # "exact" | "semantic"
    similarity: float
    source_decision_id: str
    source_event_hash: str
    source_created_at: datetime


class CompletionResponse(BaseModel):
    decision_id: str
    status: GateStatus
    output: str
    provider: str
    risk_level: RiskLevel
    citations: list[Citation] = Field(default_factory=list)
    evaluation: EvaluationResult
    cost_usd: float
    latency_ms: float
    cached: bool = False
    cache: Optional[CacheProvenance] = None
    created_at: datetime
    # Ledger receipt. A caller that stores it can later check that the ledger
    # still contains this exact event (GET /ledger/verify?seq=&event_hash=).
    ledger_seq: Optional[int] = None
    ledger_event_hash: Optional[str] = None
