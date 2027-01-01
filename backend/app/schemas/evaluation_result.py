from typing import Annotated, Optional

from pydantic import BaseModel, Field

Score = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]


class EvaluationResult(BaseModel):
    faithfulness: Score
    citation_coverage: Score
    policy_score: Score
    passed: bool
    failed_checks: list[str] = Field(default_factory=list)
    policy: str = "default"          # which domain policy was applied
    policy_version: str = ""         # content digest of that policy
    # The policy sends this risk level to a person whatever the scores say.
    human_review_required: bool = False
    judge: str = "heuristic"         # "heuristic" | "llm:<provider>"
    # Why an enabled LLM judge was not used. None when no fallback happened.
    judge_fallback_reason: Optional[str] = None
    rationale: Optional[str] = None  # judge explanation, when available
