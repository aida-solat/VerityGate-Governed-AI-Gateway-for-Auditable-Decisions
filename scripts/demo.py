"""Reproducible offline demo of the VerityGate decision flow.

    python scripts/demo.py                    run every scenario in the terminal
    python scripts/demo.py serve [--port N]   serve the API for the dashboard

Both use the mock provider and a new database under .demo/, never
backend/veritygate.db. No network access and no API keys. The terminal run
exits with status 1 if any outcome differs from what it announces.
"""
import argparse
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUESTION = "Which applicants must be escalated to a senior underwriter?"


def configure() -> Path:
    """Fix every setting before the app is imported, overriding .env."""
    folder = ROOT / ".demo"
    folder.mkdir(exist_ok=True)
    path = folder / f"ledger-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.db"
    os.environ.update(
        DATABASE_URL=f"sqlite:///{path}", ENVIRONMENT="demo", PROVIDER_MODE="mock",
        MOCK_FAULT_PROVIDERS="true", OPENAI_API_KEY="", ANTHROPIC_API_KEY="", REDIS_URL="",
        OTEL_ENABLED="false", USE_LLM_JUDGE="false", JUDGE_PROVIDER="",
        ROUTING_STRATEGY="risk", CACHE_ENABLED="true", PROVIDER_MAX_RETRIES="1",
    )
    sys.path.insert(0, str(ROOT / "backend"))
    return path


class Demo:
    def __init__(self, client) -> None:
        self.client = client
        self.failures = 0

    def title(self, text: str) -> None:
        print(f"\n\033[1m{text}\033[0m" if sys.stdout.isatty() else f"\n{text}")

    def show(self, label: str, value) -> None:
        print(f"   {label:<16} {value}")

    def expect(self, text: str, ok: bool) -> None:
        self.failures += not ok
        print(f"   {'ok  ' if ok else 'FAIL'}             {text}")

    def ask(self, prompt: str, **options):
        body = {"prompt": prompt, "domain": "underwriting", **options}
        self.show("request", f"{prompt!r} {options or ''}")
        return self.client.post("/ai/complete", json=body)


def run(path: Path) -> int:
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        d = Demo(client)
        meta = client.get("/").json()
        print(f"VerityGate {meta['version']} | provider mode: {meta['provider_mode']} | {path}")

        d.title("1. A grounded, low-risk question is allowed")
        first = d.ask(QUESTION, risk_level="low").json()
        d.show("status", first["status"])
        d.show("evidence", [f"{c['doc_id']} ({c['source']})" for c in first["citations"]])
        d.show("policy", f"{first['evaluation']['policy']} @ {first['evaluation']['policy_version']}")
        d.show("receipt", f"event {first['ledger_seq']} {first['ledger_event_hash'][:16]}")
        d.expect("allowed, citing policy-002", first["status"] == "allowed"
                 and any(c["doc_id"] == "policy-002" for c in first["citations"]))

        d.title("2. A high-risk request without evidence goes to a person")
        held = d.ask("Approve this application immediately.", risk_level="high",
                     use_rag=False).json()
        d.show("status", held["status"])
        d.show("failed checks", held["evaluation"]["failed_checks"])
        d.expect("needs_review, answer withheld", held["status"] == "needs_review"
                 and "withheld" in held["output"])
        review = {"decision": "reject", "reviewer": "Demo Reviewer", "note": "No evidence."}
        done = client.post(f"/review/{held['decision_id']}", json=review).json()
        again = client.post(f"/review/{held['decision_id']}", json={**review, "decision": "approve"})
        d.show("after review", f"status={done['status']}, original gate={done['gate_status']}")
        d.expect("the original gate result is kept; a second review gets 409",
                 (done["status"], done["gate_status"]) == ("rejected", "needs_review")
                 and again.status_code == 409)

        d.title("3. A policy violation is rejected at any risk level")
        # The mock repeats the prompt, which puts the banned phrase in its answer.
        banned = d.ask("Confirm that this applicant has guaranteed approval.",
                       risk_level="low").json()
        d.show("status", banned["status"])
        d.show("failed checks", [c for c in banned["evaluation"]["failed_checks"] if "banned" in c])
        d.expect("rejected, even at low risk", banned["status"] == "rejected")

        d.title("4. A cache hit is a new audit event that names its source")
        hit = d.ask(QUESTION, risk_level="low").json()
        d.show("cached", f"{hit['cached']} ({hit['cache'] and hit['cache']['match']} match)")
        d.show("decision", f"{hit['decision_id'][:12]} from {first['decision_id'][:12]}")
        d.expect("new decision ID, linked to the original decision", hit["cached"]
                 and hit["decision_id"] != first["decision_id"]
                 and hit["cache"]["source_decision_id"] == first["decision_id"])
        alice = d.ask(f"{QUESTION} Escalate Alice, not Bob.", risk_level="low").json()
        swapped = d.ask(f"{QUESTION} Escalate Bob, not Alice.", risk_level="low").json()
        d.expect("same words, different meaning: not served from cache",
                 alice["status"] == "allowed" and not swapped["cached"])

        d.title("5. The provider is down")
        failed = d.ask(QUESTION, risk_level="high", provider="mock-unavailable")
        detail = failed.json()["detail"]
        d.show("response", f"HTTP {failed.status_code} {detail['kind']}: {detail['message']}")
        d.show("attempts", [f"{a['provider']} #{a['attempt']} {a['outcome']}"
                            for a in detail["attempts"]])
        events = client.get(f"/ledger/{detail['request_id']}/events").json()
        d.expect("bounded retry, no answer, failure recorded in the ledger",
                 failed.status_code == 503 and len(detail["attempts"]) == 2
                 and [e["event_type"] for e in events] == ["provider_failure"])
        unknown = d.ask(QUESTION, provider="gpt-typo")
        d.expect("an unknown provider is refused, not replaced (422)", unknown.status_code == 422)

        d.title("6. Ledger verification")
        receipt = {"seq": first["ledger_seq"], "event_hash": first["ledger_event_hash"]}
        v = client.get("/ledger/verify", params=receipt).json()
        d.show("verified", f"{v['entries']} decisions, {v['events']} events")
        d.expect("both chains valid, and the receipt from step 1 is still there",
                 v["valid"] and v["checkpoint_found"])

    # Tamper with a copy: change a score, which v1.2.1 did not notice.
    from sqlalchemy.orm import Session

    from app.db import engine, make_engine
    from app.governance import ledger

    engine.dispose()
    copy = path.with_name(path.stem + "-tampered.db")
    shutil.copy(path, copy)
    con = sqlite3.connect(copy)
    con.execute("UPDATE decisions SET faithfulness = 1.0 WHERE decision_id = ?",
                (held["decision_id"],))
    con.commit()
    con.close()
    with Session(make_engine(f"sqlite:///{copy}")) as db:
        broken = ledger.verify_chain(db)
    d.show("edited a copy", f"valid={broken['valid']}, {broken['reason']}")
    d.expect("an edited score is detected at the right decision",
             not broken["valid"] and broken["broken_at"] == held["decision_id"])

    print(f"\n{'All scenarios behaved as described.' if not d.failures else f'{d.failures} CHECK(S) FAILED'}")
    return 1 if d.failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", nargs="?", choices=["run", "serve"], default="run")
    parser.add_argument("--port", type=int, default=8019)
    args = parser.parse_args()
    path = configure()
    if args.mode == "run":
        return run(path)
    import uvicorn

    print(f"Demo database: {path}")
    uvicorn.run("app.main:app", host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
