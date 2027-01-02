"""Measure retrieval on the frozen synthetic dataset, with the real models.

    TEST_POSTGRES_URL=... python scripts/eval_retrieval.py [--out FILE] [--plans]

--plans also loads 20,000 random chunks and records the query plans.

Uses the database in TEST_POSTGRES_URL, whose `public` schema is DROPPED, and
connects to it as a non-owner role like the API does. The thresholds are
chosen on the dev split and then applied, unchanged, to the test split.
"""
import argparse
import json
import math
import os
import platform
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend")]
DATASET = ROOT / "evaluation/retrieval/dataset.json"
TENANT, K = "eval", 3


def metrics(results):
    """Ranking quality over queries that have relevant documents."""
    answerable = [(q, docs) for q, docs, _ in results if q["relevant"]]
    recall, reciprocal, ndcg = [], [], []
    for q, docs in answerable:
        hits = [d in q["relevant"] for d in docs[:K]]
        recall.append(len(set(docs[:K]) & set(q["relevant"])) / min(K, len(q["relevant"])))
        reciprocal.append(next((1 / i for i, hit in enumerate(hits, 1) if hit), 0.0))
        ideal = sum(1 / math.log2(i + 1) for i in range(1, min(K, len(q["relevant"])) + 1))
        ndcg.append(sum(hit / math.log2(i + 1) for i, hit in enumerate(hits, 1)) / ideal)
    empty = [not docs for q, docs, _ in results if q["category"] == "no_evidence"]
    times = sorted(ms for _, _, ms in results)
    return {
        "answerable_queries": len(answerable), f"recall@{K}": round(statistics.mean(recall), 3),
        f"mrr@{K}": round(statistics.mean(reciprocal), 3),
        f"ndcg@{K}": round(statistics.mean(ndcg), 3),
        "no_evidence_queries": len(empty),
        "correctly_empty": round(statistics.mean(empty), 3) if empty else None,
        "forbidden_documents_returned": sum(
            len(set(docs) & set(q["forbidden"])) for q, docs, _ in results),
        "latency_ms_p50": round(times[len(times) // 2], 1),
        "latency_ms_p95": round(times[min(len(times) - 1, int(len(times) * 0.95))], 1),
    }


def plans(owner, runtime, store_class, embedder, scope):
    """EXPLAIN ANALYZE of both searches as the API's role, with half the rows
    belonging to another tenant."""
    from sqlalchemy import event, text
    from sqlalchemy.orm import Session

    from app.db import bind_tenant
    from app.rag.postgres import RetrievalOptions

    with owner.begin() as conn:
        conn.execute(text("INSERT INTO tenants VALUES ('other', 'Other', '{}', true, 1)"))
        conn.execute(text("""
            INSERT INTO evidence_documents SELECT t, 'bulk', 'b', 'b', 'logistics', 1, '{}', 1, true
            FROM unnest(ARRAY['eval', 'other']) t"""))
        conn.execute(text("""
            INSERT INTO evidence_revisions SELECT t, 'bulk', 1, 'h', 'h', :m, 10000
            FROM unnest(ARRAY['eval', 'other']) t"""), {"m": embedder.name})
        conn.execute(text("""
            INSERT INTO evidence_chunks (tenant_id, doc_id, revision, chunk, heading, text,
                content_hash, source, domain, classification, groups, active, embedding_model,
                embedding)
            SELECT t, 'bulk', 1, n, 'bulk', 'pallet lane dock ' || md5(n::text), 'h', 'b',
                   'logistics', 1, '{}', true, :m,
                   (SELECT array_agg((random() - 0.5)::real)::vector
                    FROM generate_series(1, 384 + 0 * n))
            FROM unnest(ARRAY['eval', 'other']) t, generate_series(1, 10000) n"""),
            {"m": embedder.name})
    with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("ANALYZE evidence_chunks"))

    captured = {}
    store = store_class(embedder, None, RetrievalOptions())

    def explain(conn, cursor, statement, parameters, context, executemany):
        name = "lexical" if "ts_rank_cd" in statement else \
            "dense" if "<=>" in statement else None
        if name and not statement.lstrip().startswith("EXPLAIN"):
            with conn.connection.cursor() as other:
                other.execute("EXPLAIN (ANALYZE, COSTS OFF, SUMMARY ON) " + statement, parameters)
                captured[name] = [r[0] for r in other.fetchall() if len(r[0]) < 400]

    event.listen(runtime, "before_cursor_execute", explain)
    with Session(runtime) as db:
        bind_tenant(db, scope.tenant_id)
        found = store.search(db, scope, "How often are temperature loggers calibrated?",
                             "logistics").citations
    event.remove(runtime, "before_cursor_execute", explain)
    return {"top_result": found[0].doc_id, **captured}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--plans", action="store_true")
    args = parser.parse_args()
    url = os.environ["TEST_POSTGRES_URL"]
    os.environ.update(DB_RUNTIME_ROLE="vg_test_app", DATABASE_URL="sqlite://")
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        os.environ.pop(name, None)

    from sqlalchemy import make_url, text
    from sqlalchemy.orm import Session

    from app import migrate
    from app.db import bind_tenant, ledger_write, make_engine
    from app.rag.base import DocumentInput
    from app.rag.models import OnnxEmbedder, OnnxReranker
    from app.rag.postgres import PostgresStore, RetrievalOptions
    from app.security.access import AccessScope, DomainRule, TenantConfig
    from app.security.directory import put_tenant

    data = json.loads(DATASET.read_text())
    owner = make_engine(url)
    with owner.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname='vg_test_app'")).scalar():
            conn.execute(text("CREATE ROLE vg_test_app LOGIN PASSWORD 'test-only-password'"))
    migrate.upgrade(owner)
    models = ROOT / ".models"
    embedder, reranker = OnnxEmbedder(models), OnnxReranker(models)
    domains = sorted({d["domain"] for d in data["documents"]})
    base = PostgresStore(embedder, None, RetrievalOptions())
    with Session(owner) as db:
        bind_tenant(db, TENANT)
        with ledger_write(db):
            put_tenant(db, "Evaluation", TenantConfig(domains={d: DomainRule() for d in domains}))
        started = time.perf_counter()
        for d in data["documents"]:
            prepared = base.prepare(DocumentInput(
                **{k: v for k, v in d.items() if k != "doc_id"}))
            with ledger_write(db):
                base.publish(db, TENANT, d["doc_id"], prepared)
        ingest = time.perf_counter() - started
        chunks = db.execute(text("SELECT count(*) FROM evidence_chunks")).scalar()

    runtime = make_engine(make_url(url).set(username="vg_test_app", password="test-only-password")
                          .render_as_string(hide_password=False))
    scope = AccessScope(TENANT, tuple(domains), data["searcher"]["clearance"],
                        tuple(data["searcher"]["groups"]))

    class LexicalOnly(PostgresStore):
        def _dense(self, *a):
            return []

    class DenseOnly(PostgresStore):
        def _lexical(self, *a):
            return []

    def run(store, split):
        results = []
        with Session(runtime) as db:
            bind_tenant(db, TENANT)
            store.search(db, scope, "warm up", "underwriting")
            for q in (q for q in data["queries"] if q["split"] == split):
                t = time.perf_counter()
                found = store.search(db, scope, q["query"], q["domain"]).citations
                elapsed = (time.perf_counter() - t) * 1000
                results.append((q, list(dict.fromkeys(c.doc_id for c in found)), elapsed))
        return results

    def best_threshold(store, field, grid):
        """Dev split only: most no-evidence questions left empty without losing
        recall, then the middle of the range that achieves it."""
        scored = []
        with Session(runtime) as db:
            bind_tenant(db, TENANT)
            for q in (q for q in data["queries"] if q["split"] == "dev"):
                found = store.search(db, scope, q["query"], q["domain"]).citations
                scored.append((q, [(c.doc_id, c.retrieval[field]) for c in found]))
        rows = [(t, metrics([(q, list(dict.fromkeys(d for d, s in docs if s >= t)), 0.0)
                             for q, docs in scored])) for t in grid]
        top = max(m[f"recall@{K}"] + (m["correctly_empty"] or 0) for _, m in rows)
        good = [t for t, m in rows if m[f"recall@{K}"] + (m["correctly_empty"] or 0) == top]
        return good[len(good) // 2], [{"threshold": t, **m} for t, m in rows]

    def options(**kw):
        return RetrievalOptions(top_k=K, **kw)

    wide = RetrievalOptions(top_k=10)
    similarity, similarity_sweep = best_threshold(
        DenseOnly(embedder, None, wide), "dense_score",
        [round(0.40 + 0.02 * i, 2) for i in range(21)])
    relevance, relevance_sweep = best_threshold(
        PostgresStore(embedder, reranker, wide), "relevance",
        [0.0, 0.0001, 0.0003, 0.001, 0.003, 0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5])

    def domain_check(store, split):
        """How often the store says that a question concerns another domain than
        the declared one: wrongly, if it was declared correctly, and rightly, if
        each other domain is declared instead. See Gateway.other_domains."""
        added = questions = noticed = misdeclared = 0
        missed = []
        with Session(runtime) as db:
            bind_tenant(db, TENANT)
            for q in (q for q in data["queries"] if q["split"] == split):
                questions += 1
                own = store.search(db, scope, q["query"], q["domain"]).domains
                added += own != [q["domain"]]
                if not q["relevant"]:
                    continue  # nothing shows which domain it belongs to
                for other in (d for d in domains if d != q["domain"]):
                    misdeclared += 1
                    found = store.search(db, scope, q["query"], other).domains
                    # An empty list also counts: then the rules of all domains apply.
                    if not found or q["domain"] in found:
                        noticed += 1
                    else:
                        missed.append({"id": q["id"], "declared": other, "query": q["query"]})
        return {"declared_correctly": questions, "rules_added_or_unclear": added,
                "declared_wrongly": misdeclared, "right_domain_added": noticed, "missed": missed}

    variants = {
        "lexical": LexicalOnly(embedder, None, options()),
        "dense": DenseOnly(embedder, None, options()),
        "dense + similarity floor": DenseOnly(embedder, None, options(min_similarity=similarity)),
        "hybrid (RRF)": PostgresStore(embedder, None, options()),
        "hybrid + similarity floor":
            PostgresStore(embedder, None, options(min_similarity=similarity)),
        "hybrid + rerank": PostgresStore(embedder, reranker, options()),
        "hybrid + similarity floor + rerank (shipped)":
            PostgresStore(embedder, reranker, options(min_similarity=similarity)),
        "hybrid + rerank + relevance floor":
            PostgresStore(embedder, reranker, options(min_relevance=relevance)),
    }
    report = {
        "dataset": {"file": "evaluation/retrieval/dataset.json", "synthetic": True,
                    "documents": len(data["documents"]), "chunks": chunks,
                    "queries": len(data["queries"]),
                    "queries_by_split": {s: sum(q["split"] == s for q in data["queries"])
                                         for s in ("dev", "test")}},
        "environment": {"machine": platform.machine(), "system": platform.platform(),
                        "python": platform.python_version(),
                        "postgres": owner.connect().execute(text("SHOW server_version")).scalar(),
                        "pgvector": owner.connect().execute(text(
                            "SELECT extversion FROM pg_extension WHERE extname='vector'")).scalar()},
        "models": {"embedding": embedder.name, "reranker": reranker.name},
        "ingest_seconds": round(ingest, 2),
        "thresholds_chosen_on_dev": {"min_similarity": similarity, "min_relevance": relevance},
        "test": {}, "dev": {}, "test_failures": {},
        "dev_sweeps": {"min_similarity": similarity_sweep, "min_relevance": relevance_sweep},
    }
    for name, store in variants.items():
        report["dev"][name] = metrics(run(store, "dev"))
        results = run(store, "test")
        report["test"][name] = metrics(results)
        by_category = {}
        for q, docs, _ in results:
            ok = (not docs) if q["category"] == "no_evidence" else \
                set(q["relevant"]) <= set(docs) and not set(docs) & set(q["forbidden"])
            n = by_category.setdefault(q["category"], [0, 0])
            n[0] += ok
            n[1] += 1
            if not ok:
                report["test_failures"].setdefault(name, []).append(
                    {"id": q["id"], "category": q["category"], "query": q["query"],
                     "expected": q["relevant"], "returned": docs})
        report["test"][name]["fully_correct_by_category"] = {
            c: f"{a}/{b}" for c, (a, b) in sorted(by_category.items())}
    shipped = PostgresStore(embedder, None, options(min_similarity=similarity))
    report["domain_check"] = {split: domain_check(shipped, split) for split in ("dev", "test")}
    if args.plans:
        report["plans_at_20000_chunks"] = plans(owner, runtime, PostgresStore, embedder, scope)
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "dev_sweeps"}, indent=1))


if __name__ == "__main__":
    main()
