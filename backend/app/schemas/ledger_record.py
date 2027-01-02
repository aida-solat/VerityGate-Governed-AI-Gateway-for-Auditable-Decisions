from typing import Annotated, Any, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .decision_artifact import Citation
from .enums import GateStatus, ReviewDecision, RiskLevel

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8_000)]


class ReviewRequest(BaseModel):
    """The reviewer is the authenticated caller, so there is no name field."""
    model_config = ConfigDict(extra="forbid")

    decision: ReviewDecision
    note: Optional[str] = Field(None, max_length=2_000)
    corrected_output: Optional[NonBlank] = None

    @model_validator(mode="after")
    def _correction_matches_decision(self) -> "ReviewRequest":
        if self.decision == ReviewDecision.override and not self.corrected_output:
            raise ValueError("override requires corrected_output")
        if self.decision != ReviewDecision.override and self.corrected_output:
            raise ValueError("corrected_output is only valid with override")
        return self


class QueueItem(BaseModel):
    """A decision awaiting review, without any of its text."""
    decision_id: str
    status: GateStatus
    risk_level: RiskLevel
    domain: str
    requester_subject: str
    faithfulness: float
    citation_coverage: float
    policy_score: float
    failed_checks: list[str]
    human_review_required: bool
    created_at: str


class ReviewContent(BaseModel):
    """The withheld text. Each time it is read, a ledger event says who read it."""
    decision_id: str
    prompt: str
    output: str
    citations: list[Citation]
    failed_checks: list[str]
    human_review_required: bool


class DecidedItem(BaseModel):
    """A reviewed decision, without any of its text."""
    decision_id: str
    status: GateStatus
    gate_status: GateStatus
    risk_level: RiskLevel
    domain: str
    reviewer_subject: str
    review_action: str
    reviewed_at: str


class ReviewNote(BaseModel):
    """Why a reviewer decided as they did. Reading it is a ledger event."""
    decision_id: str
    reviewer_subject: str
    review_action: str
    reviewed_at: str
    note: Optional[str]
    erased: bool


class LedgerEntry(BaseModel):
    """A decision for auditors: everything except the raw text."""
    decision_id: str
    seq: int
    status: GateStatus
    gate_status: GateStatus
    requested_risk: RiskLevel
    risk_level: RiskLevel
    provider: str
    domain: str
    requester_subject: str
    faithfulness: float
    citation_coverage: float
    policy_score: float
    cost_usd: float
    latency_ms: float
    cached: bool
    reviewer_subject: Optional[str] = None
    review_action: Optional[str] = None
    reviewed_at: Optional[str] = None
    created_at: str
    event_hash: str
    prev_hash: str
    provenance: dict[str, Any]


class LedgerEventView(BaseModel):
    """One immutable event. `envelope` is the exact text that was hashed, so a
    client can verify `event_hash` itself."""
    seq: int
    event_type: str
    decision_id: Optional[str]
    created_at: str
    envelope: str
    prev_hash: str
    event_hash: str
