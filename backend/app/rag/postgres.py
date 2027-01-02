"""Persistent hybrid retrieval on PostgreSQL.

Two independent searches over the chunks the caller may see:

  lexical  PostgreSQL full-text search, ranked with ts_rank_cd. Any query word
           may match. (This is not BM25: there is no corpus-wide term weight.)
  dense    cosine similarity of local sentence embeddings, in pgvector.

Reciprocal rank fusion merges the two lists by rank, so their scores need no
common scale. A cross-encoder can then reorder the best candidates.

Tenant, domain, clearance and group filters are part of both SQL searches, and
row-level security applies the tenant filter again. Text the caller may not see
never reaches the fusion step, the reranker or a provider.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import numpy as np
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from ..core.hashing import canonical_json, stable_hash
from ..db import ledger_snapshot, tenant_of
from ..schemas import Citation
from ..security.access import AccessScope, Classification
from . import chunking
from .base import (
    DocumentInfo,
    DocumentInput,
    EvidenceRejected,
    Prepared,
    Published,
    RetrievalUnavailable,
    SearchResult,
    matching_domains,
    settle_access,
)
from .models import Embedder, Reranker

logger = logging.getLogger(__name__)

RRF_K = 60  # the constant from the original RRF paper

# What a caller's clearance covers, and what searches may return. Every read of
# chunk text uses one of them.
READABLE = """
    tenant_id = :tenant AND domain = ANY(:domains)
    AND classification <= :clearance
    AND (groups = '{}' OR groups && CAST(:groups AS text[]))
"""
VISIBLE = f"active AND {READABLE}"


@dataclass(frozen=True)
class RetrievalOptions:
    top_k: int = 3
    candidates: int = 20          # per channel
    rerank_candidates: int = 10
    min_similarity: float = 0.0   # dense candidates below this are dropped
    min_relevance: float = 0.0    # reranked candidates below this are dropped


class PostgresStore:
    name = "postgres"

    def __init__(self, embedder: Embedder, reranker: Reranker | None,
                 options: RetrievalOptions) -> None:
        self.embedder = embedder
        self.reranker = reranker
        self.options = options

    def settings_version(self) -> dict:
        return {"store": self.name, "embedding": self.embedder.name,
                "reranker": self.reranker.name if self.reranker else None,
                "chunker": chunking.CHUNKER_VERSION, "lexical": "fts-english/1",
                "rrf_k": RRF_K, **self.options.__dict__}

    def ready(self) -> None:
        """The embedder was verified when it was loaded."""

    # ----------------------------------------------------------------------
    # Search
    # ----------------------------------------------------------------------

    def corpus_version(self, db: Session, tenant_id: str) -> str:
        try:
            version = db.execute(
                text("SELECT version FROM evidence_corpora WHERE tenant_id = :t"),
                {"t": tenant_id}).scalar()
        except DBAPIError as exc:
            raise RetrievalUnavailable("database") from exc
        return f"{version or 0}"

    def search(self, db: Session, scope: AccessScope, query: str, domain: str | None,
               allow_degraded: bool = False) -> SearchResult:
        degraded: list[str] = []
        vector = None
        try:
            vector = self.embedder.embed_query(query)
        except Exception as exc:
            self._degrade("embedding_model", exc, allow_degraded, degraded)

        try:
            with ledger_snapshot(db):
                corpus_version = self.corpus_version(db, scope.tenant_id)
                lexical = self._lexical(db, scope, query, domain)
                dense = self._dense(db, scope, vector, domain) if vector is not None else []
                best = self._best_per_domain(db, scope, vector) if vector is not None else {}
        except DBAPIError as exc:
            raise RetrievalUnavailable("database") from exc

        fused = fuse(lexical, dense)
        method = "lexical+dense" if vector is not None else "lexical"
        if self.reranker and fused:
            try:
                fused = self._rerank(query, fused)
                method += "+rerank"
            except Exception as exc:
                self._degrade("reranker", exc, allow_degraded, degraded)
        return SearchResult(
            citations=[self._citation(row) for row in fused[:self.options.top_k]],
            corpus_version=corpus_version, method=method, degraded=degraded,
            domains=matching_domains(best, domain))

    @staticmethod
    def _degrade(part: str, exc: Exception, allowed: bool, degraded: list[str]) -> None:
        logger.warning("retrieval part %s failed: %s", part, type(exc).__name__)
        if not allowed:
            raise RetrievalUnavailable(part) from exc
        degraded.append(part)

    @staticmethod
    def _parameters(scope: AccessScope, domain: str | None) -> dict:
        domains = list(scope.domains) if domain is None else \
            [domain] if domain in scope.domains else []
        return {"tenant": scope.tenant_id, "domains": domains,
                "clearance": scope.clearance, "groups": list(scope.groups)}

    def _lexical(self, db: Session, scope: AccessScope, query: str,
                 domain: str | None) -> list[dict]:
        # plainto_tsquery normalizes the words safely; OR lets a question match
        # a passage that shares only some of them.
        rows = db.execute(text(f"""
            WITH q AS (SELECT replace(plainto_tsquery('english', :query)::text,
                                      '&', '|')::tsquery AS words)
            SELECT doc_id, revision, chunk, heading, text, content_hash, source,
                   ts_rank_cd(lexemes, q.words, 1) AS score
            FROM evidence_chunks, q
            WHERE {VISIBLE} AND lexemes @@ q.words
            ORDER BY score DESC, doc_id, chunk LIMIT :limit
        """), {**self._parameters(scope, domain), "query": query,
               "limit": self.options.candidates}).mappings()
        return [dict(r) for r in rows]

    def _dense(self, db: Session, scope: AccessScope, vector: np.ndarray,
               domain: str | None) -> list[dict]:
        parameters = {**self._parameters(scope, domain), "model": self.embedder.name}
        # Vectors of different models are not comparable.
        if db.execute(text(
            "SELECT EXISTS (SELECT 1 FROM evidence_chunks WHERE tenant_id = :tenant AND active "
            "AND embedding_model <> :model)"), parameters).scalar():
            raise RetrievalUnavailable("embedding_model_mismatch")
        # Keep scanning the vector index until enough rows pass the filters.
        db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
        rows = db.execute(text(f"""
            SELECT doc_id, revision, chunk, heading, text, content_hash, source,
                   1 - (embedding <=> CAST(:vector AS vector)) AS score
            FROM evidence_chunks
            WHERE {VISIBLE}
            ORDER BY embedding <=> CAST(:vector AS vector) LIMIT :limit
        """), {**parameters, "vector": _literal(vector),
               "limit": self.options.candidates}).mappings()
        ranked = sorted((dict(r) for r in rows),
                        key=lambda r: (-r["score"], r["doc_id"], r["chunk"]))
        return [r for r in ranked if r["score"] >= self.options.min_similarity]

    def _best_per_domain(self, db: Session, scope: AccessScope,
                         vector: np.ndarray) -> dict[str, float]:
        """Similarity of the closest visible passage of each domain."""
        rows = db.execute(text(f"""
            SELECT d.name, c.score FROM unnest(CAST(:domains AS text[])) AS d(name)
            CROSS JOIN LATERAL (
                SELECT 1 - (embedding <=> CAST(:vector AS vector)) AS score
                FROM evidence_chunks WHERE {VISIBLE} AND domain = d.name
                ORDER BY embedding <=> CAST(:vector AS vector) LIMIT 1) c
        """), {**self._parameters(scope, None), "vector": _literal(vector)})
        return {name: score for name, score in rows if score >= self.options.min_similarity}

    def _rerank(self, query: str, rows: list[dict]) -> list[dict]:
        assert self.reranker is not None
        rows = rows[:self.options.rerank_candidates]
        scores = self.reranker.score(query, [f"{r['heading']}\n{r['text']}" for r in rows])
        for row, score in zip(rows, scores, strict=True):
            row["relevance"] = score
        rows.sort(key=lambda r: (-r["relevance"], r["doc_id"], r["chunk"]))
        return [r for r in rows if r["relevance"] >= self.options.min_relevance]

    @staticmethod
    def _citation(row: dict) -> Citation:
        return Citation(
            doc_id=row["doc_id"], revision=row["revision"], chunk=row["chunk"],
            snippet=row["text"], source=row["source"], content_hash=row["content_hash"],
            score=round(row.get("relevance", row["rrf"]), 6),
            retrieval={k: None if row.get(k) is None else round(float(row[k]), 6) for k in
                       ("lexical_rank", "lexical_score", "dense_rank", "dense_score",
                        "rrf", "relevance")})

    def still_citable(self, db: Session, scope: AccessScope,
                      citations: list[Citation]) -> bool:
        return self._covers(db, scope, citations, VISIBLE)

    def may_read(self, db: Session, scope: AccessScope, citations: list[Citation]) -> bool:
        if not self._covers(db, scope, citations, READABLE):
            return False
        ids = {c.doc_id for c in citations}
        return ids == set(db.execute(text(f"""
            SELECT doc_id FROM evidence_documents WHERE {READABLE} AND doc_id = ANY(:ids)
        """), {**self._parameters(scope, None), "ids": list(ids)}).scalars())

    def _covers(self, db: Session, scope: AccessScope, citations: list[Citation],
                condition: str) -> bool:
        wanted = {(c.doc_id, c.revision, c.chunk, c.content_hash) for c in citations}
        found = db.execute(text(f"""
            SELECT doc_id, revision, chunk, content_hash FROM evidence_chunks
            WHERE {condition} AND doc_id = ANY(:ids)
        """), {**self._parameters(scope, None), "ids": [c.doc_id for c in citations]})
        return wanted <= {tuple(r) for r in found}

    # ----------------------------------------------------------------------
    # Import
    # ----------------------------------------------------------------------

    def prepare(self, document: DocumentInput) -> Prepared:
        """Chunk and embed before any lock is taken. A failure here leaves the
        published revision untouched."""
        if "\x00" in document.text:
            raise EvidenceRejected("text contains a NUL character")
        chunks = chunking.chunk(document.title, document.text, self.embedder.count_tokens)
        if not chunks:
            raise EvidenceRejected("document has no text")
        if len(chunks) > chunking.MAX_CHUNKS:
            raise EvidenceRejected(f"document has more than {chunking.MAX_CHUNKS} chunks")
        try:
            vectors = self.embedder.embed_documents([f"{c.heading}\n{c.text}" for c in chunks])
        except Exception as exc:
            raise RetrievalUnavailable("embedding_model") from exc
        if vectors.shape != (len(chunks), self.embedder.dimensions) \
                or not np.isfinite(vectors).all():
            raise RetrievalUnavailable("embedding_model")
        return Prepared(document, list(zip(chunks, vectors, strict=True)))

    def publish(self, db: Session, tenant_id: str, doc_id: str,
                prepared: Prepared) -> Published:
        """Replace the active revision in the caller's transaction. Readers see
        the old revision or the new one, never a mixture."""
        assert tenant_id == tenant_of(db)
        key = {"tenant": tenant_id, "doc": doc_id}
        known = self._info(db, tenant_id, doc_id)
        doc = settle_access(prepared.document, known)
        assert doc.classification is not None and doc.groups is not None
        document_hash = stable_hash(canonical_json(
            [doc.model_dump(mode="json"), self.embedder.name, chunking.CHUNKER_VERSION]))
        current = db.execute(text("""
            SELECT d.active, d.last_revision, r.document_hash FROM evidence_documents d
            JOIN evidence_revisions r ON r.tenant_id = d.tenant_id AND r.doc_id = d.doc_id
                 AND r.revision = d.last_revision
            WHERE d.tenant_id = :tenant AND d.doc_id = :doc"""), key).first()
        if current and current.active and current.document_hash == document_hash:
            return Published(known, changed=False)

        revision = current.last_revision + 1 if current else 1
        meta = {**key, "title": doc.title, "source": doc.source, "domain": doc.domain,
                "classification": doc.classification.value, "groups": sorted(set(doc.groups)),
                "revision": revision, "model": self.embedder.name}
        db.execute(text("""
            INSERT INTO evidence_documents (tenant_id, doc_id, title, source, domain,
                classification, groups, last_revision, active)
            VALUES (:tenant, :doc, :title, :source, :domain, :classification, :groups,
                    :revision, true)
            ON CONFLICT (tenant_id, doc_id) DO UPDATE SET title = excluded.title,
                source = excluded.source, domain = excluded.domain,
                classification = excluded.classification, groups = excluded.groups,
                last_revision = excluded.last_revision, active = true, updated_at = now()
        """), meta)
        db.execute(text("""
            INSERT INTO evidence_revisions (tenant_id, doc_id, revision, content_hash,
                document_hash, embedding_model, chunks)
            VALUES (:tenant, :doc, :revision, :content_hash, :document_hash, :model, :chunks)
        """), {**meta, "content_hash": stable_hash(doc.text), "document_hash": document_hash,
               "chunks": len(prepared.chunks)})
        self._deactivate(db, key)
        db.execute(text("""
            INSERT INTO evidence_chunks (tenant_id, doc_id, revision, chunk, heading, text,
                content_hash, source, domain, classification, groups, active,
                embedding_model, embedding)
            VALUES (:tenant, :doc, :revision, :chunk, :heading, :text, :content_hash, :source,
                    :domain, :classification, :groups, true, :model, CAST(:vector AS vector))
        """), [{**meta, "chunk": n, "heading": c.heading, "text": c.text,
                "content_hash": stable_hash(c.text), "vector": _literal(v)}
               for n, (c, v) in enumerate(prepared.chunks)])
        self._bump(db, tenant_id)
        published = self._info(db, tenant_id, doc_id)
        assert published is not None
        return Published(published, changed=True)

    def revoke(self, db: Session, tenant_id: str, doc_id: str) -> bool:
        key = {"tenant": tenant_id, "doc": doc_id}
        changed = db.execute(text(
            "UPDATE evidence_documents SET active = false, updated_at = now() "
            "WHERE tenant_id = :tenant AND doc_id = :doc AND active"), key).rowcount
        if changed:
            self._deactivate(db, key)
            self._bump(db, tenant_id)
        return bool(changed)

    @staticmethod
    def _deactivate(db: Session, key: dict) -> None:
        """Old chunks stay, out of every search, so past citations can be checked."""
        db.execute(text("UPDATE evidence_chunks SET active = false "
                        "WHERE tenant_id = :tenant AND doc_id = :doc AND active"), key)

    @staticmethod
    def _bump(db: Session, tenant_id: str) -> None:
        db.execute(text("INSERT INTO evidence_corpora VALUES (:t, 1) ON CONFLICT (tenant_id) "
                        "DO UPDATE SET version = evidence_corpora.version + 1"), {"t": tenant_id})

    _INFO = """
        SELECT d.doc_id, d.title, d.source, d.domain, d.classification, d.groups,
               d.last_revision AS revision, d.active, r.chunks, r.content_hash
        FROM evidence_documents d JOIN evidence_revisions r ON r.tenant_id = d.tenant_id
             AND r.doc_id = d.doc_id AND r.revision = d.last_revision
        WHERE d.tenant_id = :tenant"""

    def _info(self, db: Session, tenant_id: str, doc_id: str) -> DocumentInfo | None:
        row = db.execute(text(f"{self._INFO} AND d.doc_id = :doc"),
                         {"tenant": tenant_id, "doc": doc_id}).mappings().first()
        return row and DocumentInfo(**{**row, "classification": Classification(row["classification"])})

    def documents(self, db: Session, tenant_id: str) -> list[DocumentInfo]:
        rows = db.execute(text(f"{self._INFO} ORDER BY d.doc_id"), {"tenant": tenant_id})
        return [DocumentInfo(**{**r, "classification": Classification(r["classification"])})
                for r in rows.mappings()]


def fuse(lexical: list[dict], dense: list[dict]) -> list[dict]:
    """Reciprocal rank fusion. Ties break by document and chunk, so the same
    inputs always give the same order."""
    merged: dict[tuple, dict] = {}
    for channel, rows in (("lexical", lexical), ("dense", dense)):
        for rank, row in enumerate(rows, start=1):
            key = (row["doc_id"], row["revision"], row["chunk"])
            entry = merged.setdefault(key, {**row, "rrf": 0.0})
            entry[f"{channel}_rank"] = rank
            entry[f"{channel}_score"] = row["score"]
            entry["rrf"] += 1.0 / (RRF_K + rank)
    return sorted(merged.values(), key=lambda r: (-r["rrf"], r["doc_id"], r["chunk"]))


def _literal(vector: np.ndarray) -> str:
    return json.dumps([float(x) for x in vector])
