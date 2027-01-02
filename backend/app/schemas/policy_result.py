from typing import Annotated, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, computed_field

from ..core.hashing import stable_hash
from .enums import RiskLevel

Score = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
Phrase = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class DomainPolicy(BaseModel):
    """Policy-as-code: per-domain governance thresholds + banned claims.

    Loaded from app/governance/policies/*.yaml so compliance rules live in
    version-controlled config rather than scattered through code. Unknown keys
    and thresholds outside 0..1 (including NaN) are load errors: a typo must
    not silently relax a policy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    domain: Phrase = "default"
    description: str = ""
    # For questions that belong to no particular workflow. Such a domain may
    # search every domain's evidence, so it is never governed by less than all
    # of the tenant's policies together. See governance/policy.py.
    general_purpose: bool = False
    min_faithfulness: Score = 0.6
    min_citation_coverage: Score = 0.5
    min_policy_score: Score = 0.7
    require_citations: bool = False
    # Empty means "use the evaluator's baseline list", not "ban nothing".
    banned_claims: list[Phrase] = Field(default_factory=list)
    # Requests in this domain are treated as at least this risky.
    min_risk_level: RiskLevel = RiskLevel.low
    # Wording of a request for a decision rather than for information. It raises
    # the request to high risk. Like banned claims this is phrase matching, so
    # it can only add protection: its absence proves nothing.
    decision_phrases: list[Phrase] = Field(default_factory=list)
    # At these risk levels a person decides, even if every check passes.
    require_human_review: list[RiskLevel] = Field(default_factory=list)
    # Live providers allowed to receive this domain's prompts. None = any
    # configured provider. Applies to routing, forced selection and failover.
    approved_providers: Optional[list[Phrase]] = None
    # If the embedding model or reranker fails, use what is left and say so.
    # Otherwise the request fails: weaker evidence is not silently accepted.
    allow_degraded_retrieval: bool = False
    # Similar-but-not-identical prompts may share a cached answer. Honoured for
    # low-risk requests in the demo profile only. Everything else is exact.
    semantic_cache: bool = False

    @computed_field  # type: ignore[prop-decorator]
    @property
    def version(self) -> str:
        """Content digest: changes whenever any rule in the policy changes."""
        return stable_hash(self.model_dump(mode="json", exclude={"version"}))[:16]
