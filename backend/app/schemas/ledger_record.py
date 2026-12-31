from datetime import datetime
from typing import Annotated, Any, Optional

from pydantic import BaseModel, StringConstraints, model_validator

from .enums import GateStatus, ReviewDecision, RiskLevel

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ReviewRequest(BaseModel):
    decision: ReviewDecision
    reviewer: NonBlank
    note: Optional[str] = None
    corrected_output: Optional[NonBlank] = None

    @model_validator(mode="after")
    def _correction_matches_decision(self) -> "ReviewRequest":
        if self.decision == ReviewDecision.override and not self.corrected_output:
            raise ValueError("override requires corrected_output")
        if self.decision != ReviewDecision.override and self.corrected_output:
            raise ValueError("corrected_output is only valid with override")
        return self


class LedgerEntry(BaseModel):
    decision_id: str
    status: GateStatus
    gate_status: GateStatus
    risk_level: RiskLevel
    provider: str
    domain: Optional[str]
    input_hash: str
    evidence_hash: str
    output_hash: str
    decision_hash: str
    prev_hash: Optional[str]
    faithfulness: float
    citation_coverage: float
    policy_score: float
    cost_usd: float
    latency_ms: float
    cached: bool
    reviewer: Optional[str] = None
    review_decision: Optional[str] = None
    review_note: Optional[str] = None
    created_at: datetime
    reviewed_at: Optional[datetime] = None
    # From the event log. None for rows written before v1.3 (never backfilled).
    ledger_seq: Optional[int] = None
    ledger_event_hash: Optional[str] = None
    provenance: Optional[dict[str, Any]] = None


class LedgerEventView(BaseModel):
    """One immutable ledger event."""
    seq: int
    event_type: str
    decision_id: Optional[str]
    created_at: str
    payload: dict[str, Any]
    prev_hash: Optional[str]
    event_hash: str
