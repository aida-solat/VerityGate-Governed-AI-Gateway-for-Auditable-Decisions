"""Deterministic risk gates.

Gate outcomes are decided by deterministic rules over evaluation scores and risk
level. The model does not choose the outcome. Two limits are worth stating:

- A high-risk answer that passes every check is released without a human.
- With the LLM judge enabled, two of the scores come from a model, so a model
  can influence the outcome through them. It cannot override a banned phrase,
  a missing required citation or the coverage check.
"""
from ..schemas import EvaluationResult, GateStatus, RiskLevel


def decide_gate(risk_level: RiskLevel, evaluation: EvaluationResult) -> GateStatus:
    # Hard policy violations are always rejected, regardless of risk level.
    if any(c.startswith("banned_claim:") for c in evaluation.failed_checks):
        return GateStatus.rejected

    if risk_level == RiskLevel.high:
        # High stakes: anything less than a clean pass requires a human.
        return GateStatus.allowed if evaluation.passed else GateStatus.needs_review

    if risk_level == RiskLevel.medium:
        if evaluation.passed:
            return GateStatus.allowed
        # Borderline failures are served with a warning; deep failures escalate.
        if len(evaluation.failed_checks) <= 1:
            return GateStatus.warned
        return GateStatus.needs_review

    # low risk
    return GateStatus.allowed if evaluation.passed else GateStatus.warned
