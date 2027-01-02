"""Reproducible VerityGate demo that checks its own outcomes.

    python scripts/demo.py                     offline: SQLite, keyword retrieval
    python scripts/demo.py --postgres URL      PostgreSQL with row-level security,
                                               pgvector and the real local models
    python scripts/demo.py --quick             the one-minute version
    python scripts/demo.py serve [--port N]    API for the dashboard (offline profile)

Every run uses a new database: a file under .demo/, or a new database on the
server of URL, which must be a superuser URL and is otherwise left alone.
Nothing touches backend/veritygate.db. People, companies and evidence are
invented. Answers come from a mock model that repeats the question and its
evidence, so the demo shows the controls, not the quality of a model. No API
key is needed and nothing is sent anywhere. Exits with 1 if any outcome differs
from what is announced.
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKPOINTER = ROOT / "checkpointer/vgcheckpoint.py"
QUESTION = "Which applicants must be escalated to a senior underwriter?"
RUNTIME_ROLE, RUNTIME_PASSWORD = "veritygate_demo_app", "demo-only-on-this-machine"


# --------------------------------------------------------------------------
# Databases
# --------------------------------------------------------------------------

def configure(postgres: str | None) -> dict:
    """Fix every setting before the app is imported, overriding .env."""
    stamp = f"{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}"
    settings = {
        "ENVIRONMENT": "demo", "PROVIDER_MODE": "mock", "MOCK_FAULT_PROVIDERS": "true",
        "OPENAI_API_KEY": "", "ANTHROPIC_API_KEY": "", "REDIS_URL": "", "OTEL_ENABLED": "false",
        "USE_LLM_JUDGE": "false", "JUDGE_PROVIDER": "", "ROUTING_STRATEGY": "risk",
        "CACHE_ENABLED": "true", "PROVIDER_MAX_RETRIES": "1", "BREAKER_THRESHOLD": "4",
        "DEMO_ISSUER": "true", "MODELS_DIR": str(ROOT / ".models"), "CHECKPOINT_DIR": "",
        "CHECKPOINT_MAX_AGE_SECONDS": "0", "AUTH_ISSUER": "", "AUTH_JWKS_URL": "",
        "AUTH_JWKS_FILE": "", "METRICS_TOKEN": "",
    }
    sys.path.insert(0, str(ROOT / "backend"))
    if postgres is None:
        folder = ROOT / ".demo"
        folder.mkdir(exist_ok=True)
        path = folder / f"ledger_{stamp}.db"
        os.environ.update(settings, DEPLOYMENT_PROFILE="demo", RETRIEVAL_BACKEND="reference",
                          DATABASE_URL=f"sqlite:///{path}")
        return {"path": path, "label": f"new SQLite file {path.relative_to(ROOT)}"}

    from sqlalchemy import create_engine, make_url, text
    server, name = make_url(postgres), f"veritygate_demo_{stamp}"
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"),
                            {"r": RUNTIME_ROLE}).scalar():
            conn.execute(text(f"CREATE ROLE {RUNTIME_ROLE} LOGIN PASSWORD '{RUNTIME_PASSWORD}' "
                              "NOSUPERUSER NOBYPASSRLS"))
        conn.execute(text(f"CREATE DATABASE {name}"))
    owner = server.set(database=name)
    os.environ.update(settings, DEPLOYMENT_PROFILE="integration", RETRIEVAL_BACKEND="postgres",
                      DB_RUNTIME_ROLE=RUNTIME_ROLE,
                      DATABASE_URL=owner.set(username=RUNTIME_ROLE, password=RUNTIME_PASSWORD)
                      .render_as_string(hide_password=False))
    return {"admin": admin, "name": name, "owner": owner.render_as_string(hide_password=False),
            "label": f"new PostgreSQL database {name}"}


def prepare_postgres(target: dict) -> None:
    """What an operator does: migrate and seed as the owner."""
    from sqlalchemy.orm import Session

    from app import demo_data, migrate
    from app.api.deps import store
    from app.db import make_engine
    from app.security.demo_issuer import ISSUER
    engine = make_engine(target["owner"])
    migrate.upgrade(engine)
    with Session(engine, autoflush=False) as db:
        demo_data.seed(db, store, ISSUER)
    engine.dispose()


def tampered_copy(target: dict, statements):
    """Copy the database, edit the copy as its owner, and open it."""
    from sqlalchemy import create_engine, text

    from app.db import engine, make_engine
    engine.dispose()
    if "path" in target:
        copy = target["path"].with_name(target["path"].stem + f"_copy{time.time_ns() % 10**6}.db")
        shutil.copy(target["path"], copy)
        con = sqlite3.connect(copy)
        for sql, params in statements:
            con.execute(sql, params)
        con.commit()
        con.close()
        return make_engine(f"sqlite:///{copy}")
    name = f"{target['name']}_copy{time.time_ns() % 10**6}"
    with target["admin"].connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name} TEMPLATE {target['name']}"))
    from sqlalchemy import make_url
    url = make_url(target["owner"]).set(database=name)
    with create_engine(url).begin() as conn:
        conn.execute(text("SET LOCAL session_replication_role = replica"))
        for sql, params in statements:
            conn.execute(text(sql), params)
    return make_engine(url.render_as_string(hide_password=False))


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

class Demo:
    def __init__(self, client, issuer) -> None:
        self.client, self.issuer = client, issuer
        self.failures = self.checks = 0

    def title(self, text: str) -> None:
        print(f"\n\033[1m{text}\033[0m" if sys.stdout.isatty() else f"\n{text}")

    def show(self, label: str, value) -> None:
        print(f"   {label:<15} {value}")

    def expect(self, text: str, ok: bool) -> None:
        self.checks += 1
        self.failures += not ok
        print(f"   {'ok' if ok else 'FAIL':<15} {text}")

    def call(self, who: str, method: str, path: str, body=None, tenant=None):
        headers = {"Authorization": f"Bearer {self.issuer.token(who)}"}
        if tenant:
            headers["X-VerityGate-Tenant"] = tenant
        return self.client.request(method, path, json=body, headers=headers)

    def ask(self, who: str, prompt: str, **options):
        self.show(f"{who} asks", f"{prompt} {options or ''}")
        return self.call(who, "POST", "/ai/complete",
                         {"prompt": prompt, "domain": "underwriting", **options})


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------

def run(target: dict, quick: bool) -> int:
    from fastapi.testclient import TestClient

    if "owner" in target:
        prepare_postgres(target)
    from app import __version__
    from app.api.deps import demo_issuer, store
    from app.demo_data import ACME, BOREALIS
    from app.main import app

    with TestClient(app) as client:
        d = Demo(client, demo_issuer)
        print(f"VerityGate {__version__} | mock model | {store.name} retrieval | {target['label']}")

        d.title("1. An authorized question gets an answer with evidence and a receipt")
        d.expect("without a token there is no answer (401)",
                 client.post("/ai/complete", json={"prompt": QUESTION}).status_code == 401)
        first = d.ask("olivia", QUESTION).json()
        top = first["citations"][0]
        d.show("status", first["status"])
        d.show("evidence", f"{top['doc_id']} revision {top['revision']} ({top['source']}) "
                           f"{ {k: v for k, v in top['retrieval'].items() if v is not None} or ''}")
        d.show("receipt", f"event {first['receipt']['seq']} {first['receipt']['event_hash'][:16]}")
        d.expect("allowed, citing policy-002",
                 first["status"] == "allowed" and top["doc_id"] == "policy-002")
        if store.name == "postgres":
            meaning = d.ask("olivia", "What if somebody's rating is really poor?").json()
            hit = meaning["citations"][0] if meaning["citations"] else {"doc_id": None,
                                                                       "retrieval": {}}
            d.expect("no shared keywords, found by meaning",
                     hit["doc_id"] == "policy-002" and not hit["retrieval"].get("lexical_rank"))

        d.title("2. The policy sends high risk to a person, even if every check passes")
        held = d.ask("olivia", QUESTION, risk_level="high").json()
        decision = held["decision_id"]
        d.show("answer", held["output"])
        d.expect("withheld although all checks passed",
                 held["status"] == "needs_review" and held["evaluation"]["passed"])
        approve = {"decision": "approve", "note": "Matches the policy."}
        early = d.call("ravi", "POST", f"/review/{decision}", approve)
        d.expect("a reviewer cannot decide without opening it", early.status_code == 409)
        opened = d.call("ravi", "POST", f"/review/{decision}/open").json()
        d.show("ravi reads", opened["output"][:88] + "...")
        done = d.call("ravi", "POST", f"/review/{decision}", approve).json()
        outcome = d.call("olivia", "GET", f"/decisions/{decision}").json()
        d.show("now", f"effective {done['status']}, original gate {done['gate_status']}, "
                      f"by {done['reviewer_subject']}")
        d.expect("olivia can now read the answer; the original gate result is kept",
                 outcome["output"] == opened["output"] and done["gate_status"] == "needs_review")
        d.expect("a second review is refused",
                 d.call("ravi", "POST", f"/review/{decision}", approve).status_code == 409)

        d.title("3. A banned phrase is rejected at any risk level")
        banned = d.ask("olivia", "Confirm that this applicant has guaranteed approval.").json()
        d.show("failed checks", [c for c in banned["evaluation"]["failed_checks"] if "banned" in c])
        d.expect("rejected, and no reviewer can release it", banned["status"] == "rejected"
                 and d.call("ravi", "POST", f"/review/{banned['decision_id']}/open")
                 .status_code == 409)

        if not quick:
            cache_scenario(d, first)
        tenant_scenario(d, first, decision, ACME, BOREALIS)
        outage_scenario(d, quick)
        audit_scenario(d, target, first, ACME)
        if not quick:
            reports(d)
    print(f"\n{d.checks - d.failures} of {d.checks} checks passed.")
    return 1 if d.failures else 0


def cache_scenario(d: Demo, first: dict) -> None:
    d.title("4. A repeat comes from cache as a new audited decision; changes end that")
    hit = d.ask("olivia", QUESTION).json()
    d.show("cached", f"{hit['cached']}, new decision {hit['decision_id'][:12]} "
                     f"from {hit['cache'] and hit['cache']['source_decision_id'][:12]}")
    d.expect("new event, linked to the original decision",
             hit["cached"] and hit["cache"]["source_decision_id"] == first["decision_id"]
             and hit["receipt"]["seq"] > first["receipt"]["seq"])
    alice = d.ask("olivia", f"{QUESTION} Escalate Alice, not Bob.").json()
    bob = d.ask("olivia", f"{QUESTION} Escalate Bob, not Alice.").json()
    d.expect("same words, opposite meaning: answered separately",
             alice["status"] == "allowed" and not bob["cached"])
    published = d.call("adam", "PUT", "/evidence/policy-003", {
        "title": "Second look", "source": "credit_policy_v4", "domain": "underwriting",
        "classification": 1,
        "text": "From March, a second senior underwriter checks every escalation."}).json()
    d.show("adam publishes", f"policy-003 revision {published['revision']}")
    d.expect("new evidence ends the old cache entry",
             not d.ask("olivia", QUESTION).json()["cached"])


def tenant_scenario(d: Demo, first: dict, decision: str, acme: str, borealis: str) -> None:
    d.title("5. Another company cannot see or use any of it")
    own = d.ask("omar", QUESTION).json()
    d.show("evidence", f"{own['citations'][0]['doc_id']} ({own['citations'][0]['source']})")
    d.expect("same question, same document ID: Borealis gets its own rule, not a cache hit",
             "580" in own["output"] and "620" not in own["output"] and not own["cached"])
    tries = {
        "read the decision": d.call("casey", "GET", f"/ledger/{decision}", tenant=borealis),
        "open it for review": d.call("rita", "POST", f"/review/{decision}/open"),
        "read its outcome": d.call("omar", "GET", f"/decisions/{decision}"),
        "pose as an Acme member": d.call("omar", "POST", "/ai/complete", {"prompt": QUESTION},
                                         tenant=acme),
    }
    d.show("attempts", {k: r.status_code for k, r in tries.items()})
    d.expect("all refused, without confirming that it exists",
             [r.status_code for r in tries.values()] == [404, 404, 404, 403])
    hidden = d.ask("olivia", "May the exception committee waive escalation with verified "
                             "collateral?").json()
    d.expect("inside Acme, restricted minutes stay out of olivia's evidence",
             "policy-090" not in [c["doc_id"] for c in hidden["citations"]])


def outage_scenario(d: Demo, quick: bool) -> None:
    d.title("6. Providers fail")
    failed = d.ask("olivia", QUESTION, provider="mock-unavailable")
    detail = failed.json()["detail"]
    d.show("response", f"HTTP {failed.status_code} {detail['kind']}: {detail['message']}")
    d.show("attempts", [f"#{a['attempt']} {a['outcome']}" for a in detail["attempts"]])
    events = d.call("ana", "GET", f"/ledger/{detail['request_id']}/events").json()
    d.expect("a forced provider is not replaced; bounded retry, nothing released, recorded",
             failed.status_code == 503 and len(detail["attempts"]) == 2
             and [e["event_type"] for e in events] == ["provider_failure"])
    if quick:
        return
    d.ask("olivia", QUESTION, provider="mock-unavailable")
    opened = d.ask("olivia", QUESTION, provider="mock-unavailable").json()["detail"]
    d.show("circuit", [a["outcome"] for a in opened["attempts"]])
    d.expect("after repeated failures the circuit opens and the provider is not called",
             [a["outcome"] for a in opened["attempts"]] == ["circuit_open"])

    result, attempts = simulated_failover()
    d.show("failover", attempts)
    d.expect("an approved backup answers, and the gate judges it the same way: rejected",
             attempts == ["primary unavailable", "primary unavailable", "backup ok"]
             and result.status.value == "rejected")


def simulated_failover():
    """Mock mode has one provider, so this step builds a second gateway with two
    simulated ones, on the same database, evidence and policies."""
    import asyncio

    from app.api.deps import gateway, settings
    from app.db import SessionLocal, bind_identity, bind_tenant
    from app.demo_data import ACME
    from app.governance import ledger
    from app.providers.base import BaseProvider, ProviderProfile, ProviderResult
    from app.providers.router import ProviderRouter
    from app.schemas import CompletionRequest
    from app.security import directory
    from app.security.access import Identity
    from app.security.demo_issuer import ISSUER
    from app.service import Gateway

    class Simulated(BaseProvider):
        def __init__(self, name, quality, answer):
            self.model, self.answer = f"{name}-simulated", answer
            self.profile = ProviderProfile(name, 0.0, 1.0, quality)

        async def complete(self, prompt, context=""):
            if self.answer is None:
                raise ConnectionError
            return ProviderResult(self.answer, self.profile.name, 0.0, 1.0, 1)

    router = ProviderRouter(settings)
    router.settings = settings.model_copy(update={"provider_failover": True,
                                                  "routing_strategy": "quality"})
    router.providers = {"primary": Simulated("primary", 0.9, None),
                        "backup": Simulated("backup", 0.5, "Approval is guaranteed.")}
    other = Gateway(settings, router, gateway.store, gateway.cache, gateway.policies)
    with SessionLocal() as db:
        bind_identity(db, ISSUER, "olivia")
        who = directory.resolve(db, Identity(ISSUER, "olivia"), ACME)
        bind_tenant(db, ACME)
        result, _ = asyncio.run(other.complete(
            CompletionRequest(prompt="Simulated failover", domain="underwriting"), who, db))
        tried = ledger.get_entry(db, result.decision_id).provenance["provider"]["attempts"]
    return result, [f"{a['provider']} {a['outcome']}" for a in tried]


def audit_scenario(d: Demo, target: dict, first: dict, acme: str) -> None:
    from sqlalchemy.orm import Session

    from app.core.hashing import canonical_json
    from app.db import bind_tenant
    from app.governance import ledger

    d.title("7. Audit: what the database can prove, and what needs an outside witness")
    receipt = first["receipt"]
    v = d.call("ana", "GET",
               f"/ledger/verify?seq={receipt['seq']}&event_hash={receipt['event_hash']}").json()
    d.show("ana verifies", f"{v['entries']} decisions, {v['events']} events")
    d.expect("the chain is consistent and still contains the receipt from step 1",
             v["valid"] and v["checkpoint_found"])

    with tempfile.TemporaryDirectory(prefix="vg-signer-") as folder:
        signer, log = Path(folder) / "signer", Path(folder) / "events.jsonl"

        def export(events):
            log.write_text("".join(json.dumps(e) + "\n" for e in events))

        def tool(*args):
            done = subprocess.run([sys.executable, str(CHECKPOINTER), *map(str, args)],
                                  capture_output=True, text=True)
            return done.returncode, (done.stdout + done.stderr).strip()

        def outside_check():
            return tool("verify", "--trust", signer / "trust.json", "--tenant", acme,
                        "--checkpoints", signer / f"{acme}.checkpoints.jsonl", "--events", log)

        events = [{k: e[k] for k in ("envelope", "event_hash")} for e in d.call(
            "ana", "GET", "/ledger/events?after_seq=0&limit=1000").json()]
        export(events)
        tool("keygen", "--dir", signer)
        d.show("signer", tool("sign", "--dir", signer, "--tenant", acme, "--events", log)[1]
               + "  (separate program, its own key)")
        code, message = outside_check()
        d.expect("the outside verifier agrees", code == 0)

        def inside_check(engine):
            with Session(engine) as db:
                bind_tenant(db, acme)
                result = ledger.verify_chain(db)
                copy = [{"envelope": e.envelope, "event_hash": e.event_hash}
                        for e in ledger.list_events(db, after_seq=0, limit=1000)]
            engine.dispose()
            return result, copy

        where = {"d": first["decision_id"], "t": acme}
        edited, _ = inside_check(tampered_copy(target, [(
            "UPDATE tenant_decisions SET faithfulness = 0.01 WHERE decision_id = :d "
            "AND tenant_id = :t", where)]))
        d.show("copy A", f"one score edited -> {edited['reason']}")
        d.expect("the database check finds the edit",
                 not edited["valid"] and edited["broken_at"] == first["decision_id"])

        # Copy B: an attacker with full access changes who asked, recomputes
        # every later hash, and repairs the references between events.
        statements, previous, replaced = [], "GENESIS", {}
        for seq, event in enumerate(events, start=1):
            text = event["envelope"]
            for old, new in replaced.items():
                text = text.replace(old, new)
            envelope = json.loads(text)
            if envelope["decision_id"] == first["decision_id"]:
                envelope["actor"]["subject"] = "someone-else"
            text = canonical_json(envelope)
            digest = ledger.hash_envelope(text)
            replaced[event["event_hash"]] = digest
            statements.append((
                "UPDATE tenant_events SET envelope = :e, prev_hash = :p, event_hash = :h "
                "WHERE tenant_id = :t AND seq = :s",
                {"e": text, "p": previous, "h": digest, "t": acme, "s": seq}))
            previous = digest
        statements.append((
            "UPDATE tenant_decisions SET requester_subject = 'someone-else' "
            "WHERE decision_id = :d AND tenant_id = :t", where))
        rebuilt, copy = inside_check(tampered_copy(target, statements))
        d.show("copy B", "history rewritten and every hash recomputed")
        d.expect("the database check is fooled: this is its documented limit", rebuilt["valid"])
        export(copy)
        code, message = outside_check()
        d.show("outside", message)
        d.expect("the signed checkpoint is not fooled", code == 1)
    d.show("limit", "events after the newest checkpoint are only protected by the next one")


def reports(d: Demo) -> None:
    d.title("8. Measured results, from the reports in evaluation/reports")
    path = ROOT / "evaluation/reports/retrieval.json"
    data = json.loads(path.read_text())
    shipped = next(k for k in data["test"] if "shipped" in k)
    for name in ("lexical", "dense", shipped):
        m = data["test"][name]
        d.show("retrieval", f"{name:<45} recall@3 {m['recall@3']:<6} MRR {m['mrr@3']:<6} "
                            f"unanswerable left empty {m['correctly_empty']}")
    d.show("limitation", f"{data['dataset']['queries']} synthetic questions; "
                         "some unanswerable ones still return weak evidence")
    load = ROOT / "evaluation/reports/load.json"
    if load.exists():
        for name, m in json.loads(load.read_text())["scenarios"].items():
            d.show("load", f"{name:<45} {m['requests_per_second']} req/s, p95 {m['p95_ms']} ms")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", nargs="?", choices=["run", "serve"], default="run")
    parser.add_argument("--postgres", metavar="URL")
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--port", type=int, default=8019)
    args = parser.parse_args()
    target = configure(args.postgres)
    if args.mode == "run":
        return run(target, args.quick)
    if "owner" in target:
        prepare_postgres(target)
    import uvicorn

    print(f"Demo data: {target['label']}")
    uvicorn.run("app.main:app", host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
