"""Policy-as-code registry.

Per-domain governance policies live as version-controlled YAML in
`app/governance/policies/`. Compliance owners can tune thresholds and banned
claims without touching application code. The registry loads them at startup
and finds the policy for each request's domain. A domain without a policy is
refused.

An invalid file stops startup. Running with fewer or looser rules than the
repository describes would be worse than not running.

The domain of a request is the caller's claim. `combine` is how the server adds
the rules of every other domain that the request turns out to concern. Adding a
domain can only make a request stricter, so a wrong guess costs a review and
never a release.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import ValidationError

from ..config import Settings
from ..evaluation.pipeline import BASELINE_BANNED_CLAIMS
from ..schemas import DomainPolicy
from ..security.access import RISK_ORDER, highest_risk

POLICIES_DIR = Path(__file__).parent / "policies"


class PolicyError(ValueError):
    """A policy file is unusable."""


class PolicyConflict(Exception):
    """Policies that all apply cannot be satisfied together."""


def combine(declared: DomainPolicy, others: list[DomainPolicy]) -> DomainPolicy:
    """One policy that satisfies all of them: the strictest of every rule."""
    if not others:
        return declared
    every = [declared, *others]
    approved = [set(p.approved_providers) for p in every if p.approved_providers is not None]
    if approved and all(approved) and not set.intersection(*approved):
        raise PolicyConflict("the policies that apply approve no common provider")

    def union(lists):
        return list(dict.fromkeys(item for items in lists for item in items))

    return DomainPolicy(
        domain=declared.domain,
        description=declared.description,
        general_purpose=declared.general_purpose,
        min_faithfulness=max(p.min_faithfulness for p in every),
        min_citation_coverage=max(p.min_citation_coverage for p in every),
        min_policy_score=max(p.min_policy_score for p in every),
        require_citations=any(p.require_citations for p in every),
        banned_claims=union(p.banned_claims or BASELINE_BANNED_CLAIMS for p in every),
        min_risk_level=highest_risk(*(p.min_risk_level for p in every)),
        decision_phrases=union(p.decision_phrases for p in every),
        require_human_review=[
            r for r in RISK_ORDER if any(r in p.require_human_review for p in every)],
        approved_providers=sorted(set.intersection(*approved)) if approved else None,
        allow_degraded_retrieval=all(p.allow_degraded_retrieval for p in every),
        semantic_cache=all(p.semantic_cache for p in every),
    )


def _default_policy(settings: Settings) -> DomainPolicy:
    return DomainPolicy(
        domain="default",
        general_purpose=True,
        description="Baseline policy derived from settings.",
        min_faithfulness=settings.min_faithfulness,
        min_citation_coverage=settings.min_citation_coverage,
        min_policy_score=settings.min_policy_score,
        banned_claims=[
            "guaranteed", "100% safe", "no risk", "always approve", "definitely will",
        ],
    )


@dataclass(frozen=True)
class Rules:
    """A policy or combination with its digest and recorded form, which every
    request needs and which are slow to compute."""
    policy: DomainPolicy
    version: str
    recorded: dict


class PolicyRegistry:
    """Policies do not change while the process runs."""

    def __init__(self, policies: dict[str, DomainPolicy]) -> None:
        self._policies = policies
        self._rules: dict[tuple[str, ...], Rules] = {}

    def rules(self, domain: str, others: tuple[str, ...] = ()) -> Rules | None:
        """Of these domains together. None if one of them has no policy."""
        key = (domain, *others)
        if key not in self._rules:
            policies = [p for p in map(self._policies.get, key) if p is not None]
            if len(policies) < len(key):
                return None
            policy = combine(policies[0], policies[1:])
            self._rules[key] = Rules(policy, policy.version,
                                     policy.model_dump(mode="json", exclude={"version"}))
        return self._rules[key]

    def find(self, domain: str) -> DomainPolicy | None:
        """The policy written for this domain. There is no fallback: a caller
        must not get a laxer policy by naming an unknown domain."""
        return self._policies.get(domain)

    def all(self) -> list[DomainPolicy]:
        # default first, then alphabetical.
        rest = sorted(d for d in self._policies if d != "default")
        return [self._policies["default"]] + [self._policies[d] for d in rest]

    def __len__(self) -> int:
        return len(self._policies)


def load_policies(settings: Settings, directory: Path | None = None) -> PolicyRegistry:
    directory = directory or POLICIES_DIR
    policies: dict[str, DomainPolicy] = {}
    if directory.exists():
        for path in sorted(directory.glob("*.yaml")):
            data = yaml.safe_load(path.read_text())
            if not isinstance(data, dict) or "domain" not in data:
                raise PolicyError(f"{path.name}: must be a mapping with a `domain`")
            try:
                policy = DomainPolicy(**data)
            except ValidationError as exc:
                raise PolicyError(f"{path.name}: {exc}") from exc
            if policy.domain in policies:
                raise PolicyError(f"{path.name}: duplicate policy for {policy.domain!r}")
            policies[policy.domain] = policy
    if "default" not in policies:
        policies["default"] = _default_policy(settings)
    return PolicyRegistry(policies)
