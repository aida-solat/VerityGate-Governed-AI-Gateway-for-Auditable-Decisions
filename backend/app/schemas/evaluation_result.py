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
    policy_version: str = ""         # content digest of that policy, or of the combination
    # Other domains whose mandatory rules were applied on top of it.
    combined_with: list[str] = Field(default_factory=list)
    # The policy sends this risk level to a person whatever the scores say.
    human_review_required: bool = False
    judge: str = "heuristic"         # "heuristic" | "llm:<provider>"
    # Why an enabled LLM judge was not used. None when no fallback happened.
    judge_fallback_reason: Optional[str] = None
    # The judge's explanation. Never released or recorded: it can quote the answer.
    rationale: Optional[str] = None
