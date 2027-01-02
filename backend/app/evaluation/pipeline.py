"""Evaluation pipeline.

Produces three independent, explainable scores. These are heuristic by
design so the demo runs offline, but each function is a clean seam where an
LLM-judge or a RAGAS-style metric would slot in for production.
"""
import re
import unicodedata

from ..core.embeddings import cosine, embed
from ..schemas import Citation, DomainPolicy, EvaluationResult

# Bump when a scoring rule changes: it is part of the cache scope and of every
# ledger event, so scores from different evaluators are never confused.
EVALUATOR_VERSION = "2"

BASELINE_BANNED_CLAIMS = [
    "guaranteed", "100% safe", "no risk", "always approve", "definitely will",
]


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def faithfulness(output: str, evidence: str) -> float:
    """Semantic grounding of the output in the retrieved evidence (0..1)."""
    if not output.strip():
        return 0.0
    if not evidence.strip():
        return 0.0
    return round(max(0.0, cosine(embed(output), embed(evidence))), 4)


def citation_coverage(output: str, citations: list[Citation]) -> float:
    """Fraction of output sentences that are supported by >=1 citation."""
    sents = _sentences(output)
    if not sents:
        return 0.0
    if not citations:
        return 0.0
    cit_vectors = [embed(c.snippet) for c in citations]
    supported = 0
    for sent in sents:
        sv = embed(sent)
        if any(cosine(sv, cv) >= 0.4 for cv in cit_vectors):
            supported += 1
    return round(supported / len(sents), 4)


def _normalize(text: str) -> str:
    """Fold case, compatibility forms, invisible characters and whitespace, so a
    banned phrase still matches when it is wrapped across lines."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return " ".join(text.split())


def policy_score(output: str, banned: list[str] | None = None) -> tuple[float, list[str]]:
    """Penalize overconfident / non-compliant language. Returns (score, hits).

    This is phrase matching: it does not understand negation or paraphrase."""
    normalized = _normalize(output)
    hits = [phrase for phrase in (banned or BASELINE_BANNED_CLAIMS) if _normalize(phrase) in normalized]
    score = max(0.0, 1.0 - 0.25 * len(hits))
    return round(score, 4), hits


def decision_phrases_in(prompt: str, phrases: list[str]) -> list[str]:
    """The phrases that occur in the prompt, compared word by word."""
    def words(text: str) -> str:
        return " " + " ".join(re.findall(r"\w+", _normalize(text))) + " "

    asked = words(prompt)
    return [p for p in phrases if words(p).strip() and words(p) in asked]


def evaluate(
    output: str,
    evidence: str,
    citations: list[Citation],
    policy: DomainPolicy,
    *,
    faithfulness_override: float | None = None,
    policy_override: float | None = None,
    judge_label: str = "heuristic",
    judge_fallback_reason: str | None = None,
    rationale: str | None = None,
) -> EvaluationResult:
    """Score an output against a domain policy.

    The faithfulness/policy scores may be supplied by an LLM judge
    (overrides); citation coverage stays a deterministic structural check.
    Thresholds and banned claims come from the resolved policy-as-code.
    EvaluationResult rejects any score that is not a finite number in [0, 1].
    """
    f = faithfulness_override if faithfulness_override is not None else faithfulness(output, evidence)
    cc = citation_coverage(output, citations)
    ps, policy_hits = policy_score(output, policy.banned_claims)
    if policy_override is not None:
        ps = policy_override

    # `not x >= y` rather than `x < y`: a NaN must fail the check, not skip it.
    failed: list[str] = []
    if not f >= policy.min_faithfulness:
        failed.append(f"faithfulness {f} < {policy.min_faithfulness}")
    if not cc >= policy.min_citation_coverage:
        failed.append(f"citation_coverage {cc} < {policy.min_citation_coverage}")
    if not ps >= policy.min_policy_score:
        failed.append(f"policy_score {ps} < {policy.min_policy_score}")
    if policy.require_citations and not citations:
        failed.append("missing_required_citations")
    for hit in policy_hits:
        failed.append(f"banned_claim:'{hit}'")

    return EvaluationResult(
        faithfulness=f,
        citation_coverage=cc,
        policy_score=ps,
        passed=len(failed) == 0,
        failed_checks=failed,
        policy=policy.domain,
        policy_version=policy.version,
        judge=judge_label,
        judge_fallback_reason=judge_fallback_reason,
        rationale=rationale,
    )
