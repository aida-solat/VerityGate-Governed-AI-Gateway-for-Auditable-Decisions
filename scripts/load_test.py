"""Measure gateway overhead and limits with the mock model.

    python scripts/load_test.py --postgres URL [--redis URL] [--out FILE]

Starts its own API (2 worker processes, integration profile) on a new database
on the server of URL, which must be a superuser URL. Every number describes
this machine, synthetic data and a mock model that answers in about 10 ms:
gateway overhead, not model latency, and not capacity of a real deployment.
"""
import argparse
import asyncio
import json
import os
import platform
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKERS, PORT = 2, 8037


def percentile(values, q):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(len(values) * q))], 1)


class Connection:
    """One simulated client with its own keep-alive connection. General HTTP
    clients share a pool, whose own queueing would be measured as latency."""

    def __init__(self, token):
        self.token, self.reader, self.writer = token, None, None

    async def post(self, path, body):
        if self.writer is None:
            self.reader, self.writer = await asyncio.open_connection("127.0.0.1", PORT)
        data = json.dumps(body).encode()
        self.writer.write(
            f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            f"Authorization: Bearer {self.token}\r\nContent-Length: {len(data)}\r\n\r\n"
            .encode() + data)
        await self.writer.drain()
        head = (await self.reader.readuntil(b"\r\n\r\n")).decode().lower()
        length = int(head.split("content-length:")[1].split("\r\n")[0])
        return int(head.split()[1]), json.loads(await self.reader.readexactly(length))

    def close(self):
        if self.writer:
            self.writer.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--postgres", required=True)
    parser.add_argument("--redis", default="")
    parser.add_argument("--seconds", type=float, default=6.0, help="per scenario")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "backend")]
    import demo
    target = demo.configure(args.postgres)
    # One signing key for both workers: a local issuer with a key file.
    import jwt
    from cryptography.hazmat.primitives.asymmetric import ec
    key, folder = ec.generate_private_key(ec.SECP256R1()), Path(tempfile.mkdtemp("vg-load"))
    public = jwt.algorithms.ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    (folder / "jwks.json").write_text(json.dumps(
        {"keys": [{**public, "kid": "load", "alg": "ES256"}]}))
    issuer = "urn:veritygate:load-test"
    os.environ.update(DEMO_ISSUER="false", AUTH_ISSUER=issuer, AUTH_ALGORITHMS="ES256",
                      AUTH_JWKS_FILE=str(folder / "jwks.json"), REDIS_URL=args.redis,
                      DEPLOYMENT_ID=f"load-{os.getpid()}", BREAKER_THRESHOLD="1000")

    def token(subject):
        now = int(time.time())
        return jwt.encode({"iss": issuer, "aud": "veritygate-api", "sub": subject, "iat": now,
                           "exp": now + 3600}, key, algorithm="ES256", headers={"kid": "load"})

    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app import demo_data, migrate
    from app.api.deps import store
    from app.db import make_engine
    from app.demo_data import ACME, BOREALIS
    owner = make_engine(target["owner"])
    migrate.upgrade(owner)
    generous = {"requests_per_minute": 1_000_000, "requests_per_day": 10_000_000,
                "max_concurrent": 8}
    for name, (label, config) in list(demo_data.TENANTS.items()):
        demo_data.TENANTS[name] = (label, config.model_copy(update=generous))
    with Session(owner, autoflush=False) as db:
        demo_data.seed(db, store, issuer)

    log = (folder / "api.log").open("w")
    api = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port",
         str(PORT), "--workers", str(WORKERS), "--log-level", "warning"],
        cwd=ROOT / "backend", stdout=log, stderr=log, start_new_session=True)
    try:
        report = asyncio.run(measure(args, token, ACME, BOREALIS))
        with owner.connect() as conn:
            report["environment"] = {
                "machine": f"{platform.machine()}, {os.cpu_count()} cores",
                "system": platform.platform(), "python": platform.python_version(),
                "postgres": conn.execute(text("SHOW server_version")).scalar(),
                "redis": bool(args.redis), "api_workers": WORKERS, "tenants": 2,
                "model": "mock, about 10 ms", "retrieval": "hybrid with rerank, real local models",
                "client": "same machine, so it competes for the same cores",
                "events_stored": conn.execute(text("SELECT count(*) FROM tenant_events")).scalar()}
    finally:
        os.killpg(api.pid, signal.SIGTERM)
        api.wait(15)
        owner.dispose()
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n")
    print(json.dumps(report, indent=1))
    return 0 if all(report["invariants"].values()) else 1


async def measure(args, token, acme, borealis) -> dict:
    import httpx

    base = f"http://127.0.0.1:{PORT}"
    people = {acme: token("olivia"), borealis: token("omar")}
    async with httpx.AsyncClient(base_url=base, timeout=60) as http:
        for _ in range(150):
            try:
                if (await http.get("/ready")).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
        else:
            raise RuntimeError("the API did not become ready")

        async def ask(connection, body):
            started = time.perf_counter()
            code, answer = await connection.post("/ai/complete",
                                                 {"domain": "underwriting", **body})
            return code, (time.perf_counter() - started) * 1000, answer

        async def scenario(concurrency, make, seconds=args.seconds, only=None):
            """Closed loop: each client sends its next request after an answer."""
            results, stop = [], time.perf_counter() + seconds

            async def client(n):
                connection = Connection(people[only or (acme, borealis)[n % 2]])
                while time.perf_counter() < stop:
                    results.append(await ask(connection, make()))
                connection.close()

            started = time.perf_counter()
            await asyncio.gather(*[client(n) for n in range(concurrency)])
            return summarize(results, time.perf_counter() - started, concurrency), results

        unique = lambda: {"prompt": f"Who must be escalated? Case {uuid.uuid4()}"}  # noqa: E731
        fixed = {"prompt": "Which applicants must be escalated to a senior underwriter?"}
        for t in people:  # warm up
            connection = Connection(people[t])
            for _ in range(10):
                await ask(connection, unique())
            connection.close()

        scenarios, answered = {}, 0
        for name, concurrency, make in [
            ("retrieval, 1 client", 1, unique),
            ("retrieval, 8 clients", 8, unique),
            ("cached answer, 8 clients", 8, lambda: fixed),
            ("no retrieval, 8 clients", 8, lambda: {**unique(), "use_rag": False}),
            ("provider outage, 8 clients", 8, lambda: {**unique(), "provider": "mock-unavailable"}),
        ]:
            scenarios[name], results = await scenario(concurrency, make)
            answered += sum(code == 200 for code, _, _ in results)

        # Overload: one tenant with far more clients than its share, one quiet one.
        flood = asyncio.create_task(scenario(80, unique, only=acme))
        await asyncio.sleep(1)
        quiet, quiet_results = await scenario(1, unique, args.seconds - 2, only=borealis)
        noisy, noisy_results = await flood
        scenarios["overload: 80 clients of one tenant"] = noisy
        scenarios["overload: 1 client of the other tenant"] = quiet
        answered += sum(code == 200 for code, _, _ in noisy_results + quiet_results)

        checks = {}
        for tenant, who in ((acme, "ana"), (borealis, "casey")):
            r = await http.get("/ledger/verify", headers={
                "Authorization": f"Bearer {token(who)}", "X-VerityGate-Tenant": tenant})
            checks[tenant] = r.json()
    decided = sum(c["entries"] for c in checks.values())
    return {"scenarios": scenarios, "invariants": {
        "every_ledger_is_valid": all(c["valid"] for c in checks.values()),
        # 20 warm-up requests were answered too.
        "every_answer_is_recorded_exactly_once": decided == answered + 20,
        "overload_is_refused_not_failed":
            set(noisy["status_codes"]) <= {"200", "503"} and "503" in noisy["status_codes"],
        "quiet_tenant_was_never_refused": set(quiet["status_codes"]) == {"200"},
    }}


def summarize(results, elapsed, concurrency) -> dict:
    times = [ms for _, ms, _ in results]
    ok = [(ms, body) for code, ms, body in results if code == 200]
    stages = {}
    for _, body in ok:
        for name, ms in body["timings"].items():
            stages.setdefault(name, []).append(ms)
    return {
        "clients": concurrency, "samples": len(results), "seconds": round(elapsed, 1),
        "requests_per_second": round(len(results) / elapsed, 1),
        "answered_per_second": round(len(ok) / elapsed, 1),
        "p50_ms": percentile(times, 0.5), "p95_ms": percentile(times, 0.95),
        "p99_ms": percentile(times, 0.99),
        "answered_p95_ms": percentile([ms for ms, _ in ok], 0.95) if ok else None,
        "status_codes": {str(k): v for k, v in
                         sorted(Counter(code for code, _, _ in results).items())},
        "errors": dict(Counter(body["detail"]["error"] for code, _, body in results
                               if code != 200)),
        "cached": sum(body["cached"] for _, body in ok),
        "gate": dict(Counter(body["status"] for _, body in ok)),
        "stage_median_ms": {k: round(statistics.median(v), 1) for k, v in stages.items()},
    }


if __name__ == "__main__":
    sys.exit(main())
