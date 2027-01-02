"""Retrieval interface shared by the reference and PostgreSQL stores."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from ..schemas import Citation
from ..security.access import AccessScope, Classification


class RetrievalUnavailable(Exception):
    """Evidence could not be searched. Never treated as "no evidence found"."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EvidenceRejected(ValueError):
    """A document cannot be imported as submitted."""


class ProtectionReduced(Exception):
    """A new revision would let more people see the document than before."""

    def __init__(self, fields: list[str]) -> None:
        super().__init__(", ".join(fields))
        self.fields = fields


class DocumentInput(BaseModel):
    """A new document states its domain and classification. In a revision, a
    field that is left out keeps its current value. See `settle_access`."""
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=300)
    source: str = Field(..., min_length=1, max_length=300)
    domain: str | None = Field(None, min_length=1, max_length=100)
    text: str = Field(..., min_length=1, max_length=200_000)  # plain text or Markdown
    classification: Classification | None = None
    # Members in any of these groups may see it. Empty = every member.
    groups: list[str] | None = Field(None, max_length=20)


class DocumentInfo(BaseModel):
    doc_id: str
    title: str
    source: str
    domain: str
    classification: Classification
    groups: list[str]
    revision: int
    chunks: int
    content_hash: str
    active: bool


def settle_access(document: DocumentInput, current: DocumentInfo | None) -> DocumentInput:
    """The document with its access rules filled in. `current` is the newest
    revision, also of a withdrawn document. Both stores call this inside the
    transaction that publishes, so the rules cannot change in between.

    A revision can narrow access and never widen it, whether by omission or on
    purpose. Nobody can declassify a document: publish the text as a new
    document instead, which states its own classification in the ledger."""
    if current is None:
        missing = [f for f in ("domain", "classification") if getattr(document, f) is None]
        if missing:
            raise EvidenceRejected(f"a new document must state its {' and '.join(missing)}")
        return document.model_copy(update={"groups": document.groups or []})

    settled = document.model_copy(update={
        f: getattr(current, f) for f in ("domain", "classification", "groups")
        if getattr(document, f) is None})
    wider = []
    if settled.domain != current.domain:
        wider.append("domain")  # other readers and other policies
    if settled.classification < current.classification:
        wider.append("classification")
    if current.groups and not (settled.groups and set(settled.groups) <= set(current.groups)):
        wider.append("groups")
    if wider:
        raise ProtectionReduced(wider)
    return settled


@dataclass(frozen=True)
class Prepared:
    """A document after the slow work, ready for a short transaction."""
    document: DocumentInput
    chunks: list = field(default_factory=list)


@dataclass(frozen=True)
class Published:
    info: DocumentInfo
    changed: bool  # False when the same content was already active


@dataclass(frozen=True)
class SearchResult:
    citations: list[Citation]      # best first
    corpus_version: str            # of the snapshot that was searched
    method: str                    # e.g. "lexical+dense+rerank"
    degraded: list[str] = field(default_factory=list)  # parts that failed
    # Domains whose evidence matches the question at least as well as that of
    # the declared one. Empty if nothing matches or it could not be determined.
    domains: list[str] = field(default_factory=list)


def matching_domains(best: dict[str, float], declared: str | None) -> list[str]:
    """`best` is the score of each domain's closest visible passage."""
    floor = best.get(declared, 0.0) if declared else 0.0
    return sorted(d for d, score in best.items() if score >= floor)


class EvidenceStore(Protocol):
    name: str

    def settings_version(self) -> dict:
        """Everything about the store that can change a result."""

    def corpus_version(self, db: Session, tenant_id: str) -> str: ...

    def search(self, db: Session, scope: AccessScope, query: str, domain: str | None,
               allow_degraded: bool = False) -> SearchResult:
        """Search the chunks the scope may see, in one domain or, with None, in
        all domains of the scope. Access rules apply before any
        text is scored, reranked or returned. If a part of the search fails,
        raise RetrievalUnavailable unless `allow_degraded`."""

    def still_citable(self, db: Session, scope: AccessScope,
                      citations: list[Citation]) -> bool:
        """True if every cited chunk is still active and visible to the scope."""

    def may_read(self, db: Session, scope: AccessScope, citations: list[Citation]) -> bool:
        """True if the scope covers every cited chunk, active or not, under the
        rules of the cited revision and under those the document has now. An
        answer can repeat its evidence, so this also decides who may read it."""

    def prepare(self, document: DocumentInput) -> Prepared:
        """Chunk and embed, without touching the database."""

    def publish(self, db: Session, tenant_id: str, doc_id: str,
                prepared: Prepared) -> Published:
        """Make the prepared revision the active one. Call in `ledger_write`.
        Raises ProtectionReduced instead of widening access."""

    def revoke(self, db: Session, tenant_id: str, doc_id: str) -> bool: ...

    def documents(self, db: Session, tenant_id: str) -> list[DocumentInfo]: ...

    def ready(self) -> None:
        """Raise RetrievalUnavailable if the store cannot serve searches."""


def build_context(citations: list[Citation], limit: int) -> tuple[str, list[Citation]]:
    """Evidence block for the provider, and the citations it contains. Takes
    whole chunks, best first, until the next one would exceed `limit`."""
    lines: list[str] = []
    used = 0
    for c in citations:
        line = f"[{c.doc_id}] {c.snippet}"
        used += len(line) + 1
        if used > limit:
            break
        lines.append(line)
    return "\n".join(lines), citations[:len(lines)]
