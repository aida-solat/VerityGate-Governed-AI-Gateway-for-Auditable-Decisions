"""Reference evidence store: in memory, for the offline demo and unit tests.

Ranks whole documents by hashed bag-of-words similarity plus keyword overlap.
It understands neither word order nor meaning. The PostgreSQL store is the real
retrieval path; the integration and shared profiles refuse to start with this.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

import numpy as np
from sqlalchemy import event
from sqlalchemy.orm import Session

from ..core.embeddings import cosine, embed
from ..core.hashing import stable_hash
from ..schemas import Citation
from ..security.access import AccessScope
from .base import (
    DocumentInfo,
    DocumentInput,
    Prepared,
    Published,
    SearchResult,
    matching_domains,
    settle_access,
)

TOP_K = 3


@dataclass
class _Document:
    doc_id: str
    content: DocumentInput
    revision: int
    active: bool = True
    vector: np.ndarray = field(init=False)

    def __post_init__(self) -> None:
        self.vector = embed(self.content.text)

    def info(self) -> DocumentInfo:
        return DocumentInfo(
            doc_id=self.doc_id, revision=self.revision, chunks=1, active=self.active,
            content_hash=stable_hash(self.content.text),
            **self.content.model_dump(exclude={"text"}),
        )


class ReferenceStore:
    name = "reference"

    def __init__(self) -> None:
        self._docs: dict[tuple[str, str], _Document] = {}
        self._lock = threading.Lock()

    def settings_version(self) -> dict:
        return {"store": self.name, "top_k": TOP_K, "algorithm": "hashed-bow+overlap/1"}

    def ready(self) -> None:
        pass

    def _tenant_docs(self, tenant_id: str) -> list[_Document]:
        return [d for (t, _), d in sorted(self._docs.items()) if t == tenant_id]

    def corpus_version(self, db: Session, tenant_id: str) -> str:
        return stable_hash([
            [d.doc_id, d.revision, d.active, d.content.model_dump(mode="json")]
            for d in self._tenant_docs(tenant_id)
        ])[:16]

    @staticmethod
    def _readable(scope: AccessScope, doc: _Document) -> bool:
        c = doc.content
        return (c.domain in scope.domains
                and c.classification.value <= scope.clearance
                and (not c.groups or bool(set(c.groups) & set(scope.groups))))

    def _visible(self, scope: AccessScope, doc: _Document) -> bool:
        return doc.active and self._readable(scope, doc)

    def may_read(self, db: Session, scope: AccessScope, citations: list[Citation]) -> bool:
        # Only the newest revision is kept here, so its access rules decide.
        docs = [self._docs.get((scope.tenant_id, c.doc_id)) for c in citations]
        return all(d is not None and self._readable(scope, d) for d in docs)

    def search(self, db: Session, scope: AccessScope, query: str, domain: str | None,
               allow_degraded: bool = False) -> SearchResult:
        vector = embed(query)
        words = set(query.lower().split())
        scored, best = [], {}
        for doc in self._tenant_docs(scope.tenant_id):
            if not self._visible(scope, doc):
                continue
            overlap = len(words & set(doc.content.text.lower().split())) / max(1, len(words))
            score = round(0.6 * cosine(vector, doc.vector) + 0.4 * overlap, 4)
            if score <= 0:
                continue
            best[doc.content.domain] = max(score, best.get(doc.content.domain, 0.0))
            if domain in (None, doc.content.domain):
                scored.append((-score, doc.doc_id, doc))
        return SearchResult([
            Citation(doc_id=doc.doc_id, revision=doc.revision, snippet=doc.content.text,
                     score=-negative, source=doc.content.source,
                     content_hash=stable_hash(doc.content.text))
            for negative, _, doc in sorted(scored, key=lambda s: s[:2])[:TOP_K]
        ], self.corpus_version(db, scope.tenant_id), "reference",
            domains=matching_domains(best, domain))

    def still_citable(self, db: Session, scope: AccessScope,
                      citations: list[Citation]) -> bool:
        for c in citations:
            doc = self._docs.get((scope.tenant_id, c.doc_id))
            if doc is None or doc.revision != c.revision or not self._visible(scope, doc):
                return False
        return True

    def prepare(self, document: DocumentInput) -> Prepared:
        return Prepared(document)

    def publish(self, db: Session, tenant_id: str, doc_id: str,
                prepared: Prepared) -> Published:
        with self._lock:
            old = self._docs.get((tenant_id, doc_id))
            document = settle_access(prepared.document, old.info() if old else None)
            if old and old.active and old.content == document:
                return Published(old.info(), changed=False)
            doc = _Document(doc_id, document, old.revision + 1 if old else 1)
            self._put(db, (tenant_id, doc_id), doc)
            return Published(doc.info(), changed=True)

    def revoke(self, db: Session, tenant_id: str, doc_id: str) -> bool:
        with self._lock:
            doc = self._docs.get((tenant_id, doc_id))
            if doc is None or not doc.active:
                return False
            self._put(db, (tenant_id, doc_id), _Document(
                doc_id, doc.content, doc.revision, active=False))
            return True

    def _put(self, db: Session | None, key: tuple[str, str], doc: _Document) -> None:
        """A change is undone if its ledger event cannot be written."""
        old = self._docs.get(key)
        self._docs[key] = doc
        if db is None or not db.in_transaction():
            return

        def undo(_session: Session) -> None:
            if self._docs.get(key) is doc and not committed:
                if old is None:
                    del self._docs[key]
                else:
                    self._docs[key] = old

        committed: list[bool] = []
        event.listen(db, "after_commit", lambda _session: committed.append(True), once=True)
        event.listen(db, "after_rollback", undo, once=True)

    def documents(self, db: Session, tenant_id: str) -> list[DocumentInfo]:
        return [d.info() for d in self._tenant_docs(tenant_id)]
