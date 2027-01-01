"""Prometheus metrics for VerityGate."""
from prometheus_client import Counter, Histogram

REQUESTS = Counter(
    "veritygate_requests_total", "Total completion requests", ["provider", "risk_level"]
)
GATE_OUTCOMES = Counter(
    "veritygate_gate_outcomes_total", "Gate outcomes", ["status"]
)
EVAL_FAILURES = Counter(
    "veritygate_eval_failures_total", "Evaluation check failures", ["check"]
)
CACHE_HITS = Counter("veritygate_cache_hits_total", "Decision cache hits")
CACHE_REJECTED = Counter(
    "veritygate_cache_rejected_total",
    "Cached answers discarded because they did not match their source ledger event",
)
RELEASES_BLOCKED = Counter(
    "veritygate_releases_blocked_total",
    "Answers discarded because access or evidence changed before release", ["reason"],
)
PROVIDER_FAILURES = Counter(
    "veritygate_provider_failures_total", "Failed provider attempts", ["provider", "kind"]
)
PROVIDER_FAILOVERS = Counter(
    "veritygate_provider_failovers_total", "Failovers between approved providers",
    ["source", "target"],
)
JUDGE_FALLBACKS = Counter(
    "veritygate_judge_fallbacks_total",
    "Evaluations scored by the heuristic because the LLM judge was unusable", ["reason"],
)
COST = Counter("veritygate_cost_usd_total", "Cumulative model cost in USD", ["provider"])
LATENCY = Histogram(
    "veritygate_latency_ms", "End-to-end request latency (ms)",
    buckets=(10, 25, 50, 100, 250, 500, 1000, 2000, 5000),
)
