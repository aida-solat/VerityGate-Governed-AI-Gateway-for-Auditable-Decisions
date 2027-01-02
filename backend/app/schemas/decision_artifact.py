from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .enums import GateStatus, RiskLevel
from .evaluation_result import EvaluationResult

MAX_PROMPT = 8_000
MAX_METADATA = 4_000
MAX_DEPTH = 20


class CompletionRequest(BaseModel):
    """`domain` and `risk_level` are claims. The server decides which policies
    and which risk level apply, and can only make both stricter."""
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(..., min_length=1, max_length=MAX_PROMPT)
    risk_level: RiskLevel = RiskLevel.low
    domain: Optional[str] = Field(None, max_length=100)
    use_rag: bool = True
    provider: Optional[str] = Field(None, max_length=100,
                                    description="Force a provider; otherwise the router decides.")
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Caller context. Not sent to the provider or stored; its digest is part "
                    "of the cache key and the ledger event.",
    )

    @field_validator("metadata")
    @classmethod
    def _bounded(cls, value: dict) -> dict:
        if len(str(value)) > MAX_METADATA:
            raise ValueError(f"metadata is limited to {MAX_METADATA} characters")
        level: list = [value]
        for _ in range(MAX_DEPTH):
            level = [child for item in level if isinstance(item, (dict, list))
                     for child in (item.values() if isinstance(item, dict) else item)]
        if level:
            raise ValueError(f"metadata is limited to {MAX_DEPTH} levels")
        return value

    @field_validator("prompt")
    @classmethod
    def _storable(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("prompt contains a NUL character")
        return value


class Citation(BaseModel):
    """One retrieved chunk of one document revision."""
    doc_id: str
    revision: int = 1
    chunk: int = 0
    snippet: str
    score: float
    source: Optional[str] = None
    content_hash: Optional[str] = None  # SHA-256 of `snippet`
    # How the chunk was found: ranks and scores per retrieval channel.
    retrieval: dict[str, Optional[float]] = Field(default_factory=dict)


class CacheProvenance(BaseModel):
    """Where a cached answer came from."""
    match: str                          # "exact" | "semantic"
    similarity: float
    source_decision_id: str
    source_event_hash: str


class Receipt(BaseModel):
    """Identifies one ledger event. A caller who keeps it can later check that
    the ledger still contains exactly this event."""
    tenant_id: str
    seq: int
    event_hash: str


class Usage(BaseModel):
    """Estimates from reported tokens and configured prices. A cache hit costs
    no generation, but still costs infrastructure."""
    input_tokens: int = 0
    output_tokens: int = 0
    generation_usd: float = 0.0
    judge_usd: float = 0.0
    # Failed calls that the vendor may have billed. Their cost is not in the sums.
    unknown_cost_calls: int = 0


class CompletionResponse(BaseModel):
    decision_id: str
    status: GateStatus
    output: str
    provider: str
    domain: str
    requested_risk: RiskLevel
    risk_level: RiskLevel               # effective, after tenant and policy minimums
    citations: list[Citation] = Field(default_factory=list)
    evaluation: EvaluationResult
    cost_usd: float                     # generation and judge, known costs only
    usage: Usage = Field(default_factory=Usage)
    latency_ms: float                   # until just before the ledger commit
    # Milliseconds per stage. `total` includes queueing and the ledger commit.
    timings: dict[str, float] = Field(default_factory=dict)
    cached: bool = False
    cache: Optional[CacheProvenance] = None
    created_at: str = ""
    receipt: Optional[Receipt] = None


class DecisionOutcome(BaseModel):
    """What the original requester may see of a decision at any time."""
    decision_id: str
    status: GateStatus                  # effective, after any review
    gate_status: GateStatus
    domain: str
    risk_level: RiskLevel
    released: bool
    # The answer, or the reviewer's correction. None while withheld or rejected.
    output: Optional[str] = None
    corrected: bool = False
    created_at: str
    reviewed_at: Optional[str] = None
    erased: bool = False                # an operator removed the text; the record stays
    receipt: Receipt                    # of the event that set the current status
