"""Deterministic risk gates.

Gate outcomes are decided by deterministic rules over evaluation scores, risk
level and policy. The model does not choose the outcome. Two limits are worth
stating:

- Where the policy does not require a person, a high-risk answer that passes
  every check is released automatically.
- With the LLM judge enabled, two of the scores come from a model, so a model
  can influence the outcome through them. It cannot override a banned phrase,
  a missing required citation, the coverage check or a mandatory review.
"""
from ..schemas import EvaluationResult, GateStatus, RiskLevel


def decide_gate(risk_level: RiskLevel, evaluation: EvaluationResult) -> GateStatus:
    # Hard policy violations are always rejected, regardless of risk level.
    if any(c.startswith("banned_claim:") for c in evaluation.failed_checks):
        return GateStatus.rejected

    # Mandatory evidence or a mandatory person cannot be traded for low risk.
    if evaluation.human_review_required or "missing_required_citations" in evaluation.failed_checks:
        return GateStatus.needs_review

    if evaluation.passed:
        return GateStatus.allowed

    if risk_level == RiskLevel.high:
        # High stakes: anything less than a clean pass requires a human.
        return GateStatus.needs_review
    if risk_level == RiskLevel.medium and len(evaluation.failed_checks) > 1:
        # Borderline failures are served with a warning; deep failures escalate.
        return GateStatus.needs_review
    return GateStatus.warned
