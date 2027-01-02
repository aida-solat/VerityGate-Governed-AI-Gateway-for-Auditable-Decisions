"""Break a running Compose stack on purpose and check what must still hold.

    python scripts/failure_drill.py --project NAME --api http://127.0.0.1:8010 [--out FILE]

Stops, kills and restarts the containers of that project, and adds synthetic
decisions and documents to it. Use it on a disposable stack only. It never
removes containers or volumes.
"""
import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("--project", required=True)
parser.add_argument("--api", required=True)
parser.add_argument("--out", type=Path)
args = parser.parse_args()
tokens: dict[str, str] = {}
results: list[dict] = []


def compose(*command, text=None):
    done = subprocess.run(["docker", "compose", "-p", args.project, *command], cwd=ROOT,
                          capture_output=True, text=True, input=text)
    if done.returncode:
        raise RuntimeError(f"{command}: {done.stderr[-500:]}")
    return done.stdout


def call(method, path, body=None, who=None, **headers):
    if who:
        headers["Authorization"] = f"Bearer {tokens[who]}"
    request = urllib.request.Request(
        args.api + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=60) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")
    except OSError:
        return 0, None  # connection refused or cut


def wait_ready(seconds=60):
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        if call("GET", "/ready")[0] == 200:
            sign_in()  # the demo issuer makes a new key at each start
            return round(time.monotonic() - started, 1)
        time.sleep(0.3)
    raise RuntimeError("the API did not become ready")


def sign_in():
    for who in ("olivia", "ana", "adam"):
        tokens[who] = call("POST", "/demo/token", {"subject": who})[1]["access_token"]


def ask(text, **headers):
    return call("POST", "/ai/complete", {"prompt": text, "domain": "underwriting"}, "olivia",
                **headers)


def check(step, name, ok, **detail):
    results.append({"step": step, "check": name, "passed": bool(ok), **detail})
    print("ok  " if ok else "FAIL", f"{step}: {name}", detail or "", flush=True)


def ledger():
    return call("GET", "/ledger/verify", who="ana")[1]


QUESTION = "Which applicants must be escalated to a senior underwriter?"
wait_ready()
ask(QUESTION)
start = ledger()
check("start", "ledger is valid", start["valid"], events=start["events"])

compose("stop", "-t", "2", "redis")
codes = [ask(QUESTION) for _ in range(3)]
check("redis down", "questions are still answered, gated and recorded",
      all(c == 200 and r["status"] == "allowed" for c, r in codes))
check("redis down", "nothing comes from the cache", not any(r["cached"] for _, r in codes))
compose("start", "redis")
time.sleep(2)
ask(QUESTION)
check("redis back", "the cache works again", ask(QUESTION)[1]["cached"])

compose("stop", "-t", "5", "postgres")
code, body = ask(f"{QUESTION} while the database is down")
check("postgres down", "no answer is released",
      code in (500, 503) and "620" not in json.dumps(body), status=code)
check("postgres down", "readiness fails, liveness does not",
      call("GET", "/ready")[0] == 503 and call("GET", "/health")[0] == 200)
compose("start", "postgres")
check("postgres back", "the API recovers without a restart", True, seconds=wait_ready())
check("postgres back", "ledger is valid", ledger()["valid"])

before, lost, killed = {}, [], threading.Event()


def worker():
    """New requests, each with its own key, until the API is gone."""
    while not killed.is_set():
        key = str(uuid.uuid4())
        code, body = ask(f"Case {key}", **{"Idempotency-Key": key})
        if code == 200:
            before[key] = body["decision_id"]
        else:
            lost.append(key)
            return


threads = [threading.Thread(target=worker) for _ in range(6)]
[t.start() for t in threads]
time.sleep(0.5)
compose("kill", "-s", "KILL", "backend")
killed.set()
[t.join() for t in threads]
keys = [*before, *lost]
compose("start", "backend")
restarted = wait_ready()
after = {key: ask(f"Case {key}", **{"Idempotency-Key": key}) for key in keys}
state = ledger()
check("API killed under load", "the kill hit running requests", before and lost,
      answered=len(before), lost=len(lost), restart_seconds=restarted)
check("API killed under load", "answered requests replay the same decision",
      all(after[k][1]["decision_id"] == d for k, d in before.items()))
check("API killed under load", "a lost request has one decision, or its key is still leased",
      all(c == 200 or r["detail"]["error"] == "idempotency_in_progress"
          for c, r in after.values()),
      leased=sum(c != 200 for c, _ in after.values()))
mine = [e for e in call("GET", "/ledger?limit=1000", who="ana")[1]]
check("API killed under load", "no request was decided twice",
      len({r["decision_id"] for c, r in after.values() if c == 200})
      == sum(c == 200 for c, _ in after.values()) and len({e["decision_id"] for e in mine})
      == len(mine))
check("API killed under load", "ledger is valid", state["valid"], events=state["events"])

run = uuid.uuid4().hex[:8]  # the stack may hold documents of earlier drills
DOC, TOPIC = f"drill-{run}", f"giraffe{run}"
document = {"title": "Drill", "source": "drill", "domain": "underwriting", "classification": 1,
            "text": "\n\n".join(
    f"Drill paragraph {i} about the {TOPIC} protocol and its many steps." for i in range(1500))}
outcome = {}
importer = threading.Thread(target=lambda: outcome.update(
    zip(("code", "body"), call("PUT", f"/evidence/{DOC}", document, "adam"))))
importer.start()
time.sleep(1.0)
compose("kill", "-s", "KILL", "backend")
importer.join()
compose("start", "backend")
wait_ready()
listed = [d for d in call("GET", "/evidence", who="adam")[1] if d["doc_id"] == DOC]
check("API killed during import", "the import did not finish", outcome["code"] == 0)
check("API killed during import", "no part of the document was published",
      listed == [] and TOPIC not in json.dumps(ask(f"What is the {TOPIC} protocol?")[1]
                                                   ["citations"]))
small = {**document, "text": f"The {TOPIC} protocol has one step: wave."}
code, published = call("PUT", f"/evidence/{DOC}", small, "adam")
check("API killed during import", "importing again works", code == 200,
      revision=published["revision"])

head = ledger()["head"]
compose("restart", "-t", "5", "postgres", "redis", "backend")
wait_ready()
check("full restart", "ledger head and evidence are unchanged", ledger()["head"] == head
      and TOPIC in json.dumps(ask(f"What is the {TOPIC} protocol?")[1]["citations"]))

head = ledger()["head"]
name = f"restore_{int(time.time())}"
psql = ("exec", "-T", "postgres", "sh", "-c")
compose(*psql, f"createdb -U veritygate_owner {name} && pg_dump -U veritygate_owner -Fc veritygate "
               f"| pg_restore -U veritygate_owner -d {name} --exit-on-error")
verified = json.loads(compose(
    "run", "--rm", "--no-deps", "-T", "migrate", "sh", "-c",
    f"DATABASE_URL=${{DATABASE_URL%/*}}/{name} python -m app.admin verify acme-lending"))
check("backup and restore", "the restored ledger is valid with the same head",
      verified["valid"] and verified["head"] == head, events=verified["events"])

report = {"checks": len(results), "passed": sum(r["passed"] for r in results), "results": results}
if args.out:
    args.out.write_text(json.dumps(report, indent=1) + "\n")
print(f"\n{report['passed']} of {report['checks']} checks passed.")
sys.exit(report["passed"] != report["checks"])
