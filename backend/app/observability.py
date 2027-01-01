"""Prometheus metrics for VerityGate."""
from prometheus_client import Counter, Gauge, Histogram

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
CIRCUIT_TRANSITIONS = Counter(
    "veritygate_circuit_reports_total", "Circuit state after each reported call",
    ["provider", "state"],
)
CIRCUIT_SKIPS = Counter(
    "veritygate_circuit_skips_total", "Calls skipped because a circuit was open", ["provider"])
ABANDONED_CALLS = Gauge(
    "veritygate_abandoned_provider_calls",
    "Provider calls that ignored cancellation and are still running")
REFUSED = Counter(
    "veritygate_refused_total", "Requests refused by a limit, before any work", ["reason"])
IN_FLIGHT = Gauge("veritygate_completions_in_flight", "Completions running in this process")
STAGE_SECONDS = Histogram(
    "veritygate_stage_seconds", "Time per pipeline stage", ["stage"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)
UNKNOWN_COST_CALLS = Counter(
    "veritygate_unknown_cost_calls_total",
    "Failed provider calls the vendor may still have billed", ["provider"])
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
COST = Counter("veritygate_cost_usd_total", "Estimated cost of answered provider calls in USD, judge included", ["provider"])
LATENCY = Histogram(
    "veritygate_latency_ms", "Total completion time including queue and ledger commit (ms)",
    buckets=(10, 25, 50, 100, 250, 500, 1000, 2000, 5000),
)
