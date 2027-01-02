"""Tamper-evident decision ledger, one chain per tenant.

`tenant_events`     Append-only. An event's hash covers its complete envelope:
                    tenant, sequence, predecessor, type, actor, time and body.
`tenant_decisions`  Current state of each decision, updated once by a review.
`decision_content`  Raw text. Events hold only digests of it, so it can be
                    redacted without breaking the chain.

Verification recomputes every hash and checks that the other two tables still
say what the events say.

Limits: hashes are unkeyed and stored next to the data. Someone who controls
the database can rebuild a whole chain or drop its newest events. Detecting
that needs a signed checkpoint kept elsewhere (see /checkpointer).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.hashing import canonical_json, stable_hash
from ..db import DecisionContent, TenantDecision, TenantEvent, ledger_snapshot, ledger_write, tenant_of
from ..schemas import (
    Citation,
    CompletionResponse,
    EvaluationResult,
    GateStatus,
    LedgerEntry,
    LedgerEventView,
    ReviewDecision,
    ReviewRequest,
    RiskLevel,
)
from ..security.access import Identity, Principal
from ..security.directory import recheck

ENVELOPE_VERSION = 3
GENESIS = "GENESIS"
MAX_ISSUES = 20
RELEASED = (GateStatus.allowed.value, GateStatus.warned.value)

# Checked in the same transaction that would release an answer. Returns a
# reason to withhold it, or None.
ReleaseCheck = Callable[[Session], "str | None"]


class DecisionNotFound(LookupError):
    pass


class ContentErased(LookupError):
    """The decision exists, but an operator erased its text for good."""

    def __init__(self, decision_id: str) -> None:
        super().__init__(decision_id)
        self.decision_id = decision_id


class ReviewConflict(RuntimeError):
    """The review is not possible in the decision's current state."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ReleaseBlocked(RuntimeError):
    """Access or evidence changed while the answer was being produced. The
    answer was not released; the block is recorded."""

    def __init__(self, reason: str, event: TenantEvent) -> None:
        super().__init__(reason)
        self.reason = reason
        self.event = event


# --------------------------------------------------------------------------
# Append
# --------------------------------------------------------------------------

def hash_envelope(envelope: str) -> str:
    """The domain prefix keeps event hashes distinct from any other digest."""
    return stable_hash("veritygate.event.v3\n" + envelope)


def append(db: Session, event_type: str, body: dict[str, Any], *,
           principal: Principal | None, decision_id: str | None = None) -> TenantEvent:
    """Append one event. Must run inside `ledger_write`. `principal` is None
    only for operator tooling, which has no API identity."""
    tenant_id = tenant_of(db)
    head = db.execute(
        select(TenantEvent).where(TenantEvent.tenant_id == tenant_id)
        .order_by(TenantEvent.seq.desc()).limit(1)
    ).scalar()
    if head is None and event_type != "genesis":
        head = append(db, "genesis", {}, principal=None)
    # Times never go backwards within a chain, even if the clock does.
    now = datetime.utcnow()
    if head and now.isoformat() <= head.created_at:
        now = datetime.fromisoformat(head.created_at) + timedelta(microseconds=1)
    seq = head.seq + 1 if head else 1
    prev_hash = head.event_hash if head else GENESIS
    envelope = canonical_json({
        "v": ENVELOPE_VERSION,
        "tenant": tenant_id,
        "seq": seq,
        "prev_hash": prev_hash,
        "type": event_type,
        "decision_id": decision_id,
        "created_at": _stamp(now),
        "actor": principal.actor() if principal else {"system": "operator-tooling"},
        "body": body,
    })
    event = TenantEvent(
        tenant_id=tenant_id, seq=seq, event_type=event_type, decision_id=decision_id,
        created_at=_stamp(now), envelope=envelope, prev_hash=prev_hash,
        event_hash=hash_envelope(envelope),
    )
    db.add(event)
    db.flush()
    return event


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="microseconds")


def _without_text(citations: list[dict]) -> list[dict]:
    """Ledger form of citations: everything but the evidence text."""
    return [{k: v for k, v in c.items() if k != "snippet"} for c in citations]


# --------------------------------------------------------------------------
# Writes
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class NewDecision:
    decision_id: str
    status: GateStatus
    requested_risk: RiskLevel
    risk_level: RiskLevel
    domain: str
    provider: str
    prompt: str
    output: str
    citations: list[Citation]
    evaluation: EvaluationResult
    cost_usd: float
    latency_ms: float
    cached: bool
    provenance: dict[str, Any]


def record_decision(db: Session, principal: Principal, new: NewDecision,
                    release_check: ReleaseCheck | None = None,
                    on_commit: Callable[[Session], None] | None = None) -> TenantEvent:
    """Store a decision, its content and its event in one transaction.

    `on_commit` runs inside the same transaction, for state that must change
    with the decision (the idempotency key)."""
    citations = [c.model_dump(mode="json") for c in new.citations]
    with ledger_write(db):
        reason = release_check(db) if release_check else None
        if reason:
            blocked = append(db, "release_blocked", {
                "reason": reason, "released": False,
                "prompt_hash": stable_hash(new.prompt), "output_hash": stable_hash(new.output),
                **new.provenance,
            }, principal=principal, decision_id=new.decision_id)
        else:
            blocked = None
            event = append(db, "decision", {
                **new.provenance,
                "decision": {
                    "gate_status": new.status.value,
                    "released": new.status.value in RELEASED,
                    "requested_risk": new.requested_risk.value,
                    "risk_level": new.risk_level.value,
                    "domain": new.domain,
                    "provider": new.provider,
                    "prompt_hash": stable_hash(new.prompt),
                    "output_hash": stable_hash(new.output),
                    "citations_hash": stable_hash(citations),
                    "cost_usd": new.cost_usd,
                    "latency_ms": new.latency_ms,
                    "cached": new.cached,
                },
                "citations": _without_text(citations),
                "evaluation": new.evaluation.model_dump(mode="json"),
            }, principal=principal, decision_id=new.decision_id)
            db.add(TenantDecision(
                tenant_id=event.tenant_id, decision_id=new.decision_id, seq=event.seq,
                requester_issuer=principal.identity.issuer,
                requester_subject=principal.identity.subject,
                domain=new.domain, requested_risk=new.requested_risk.value,
                risk_level=new.risk_level.value, gate_status=new.status.value,
                status=new.status.value, provider=new.provider,
                faithfulness=new.evaluation.faithfulness,
                citation_coverage=new.evaluation.citation_coverage,
                policy_score=new.evaluation.policy_score,
                cost_usd=new.cost_usd, latency_ms=new.latency_ms, cached=new.cached,
                created_at=event.created_at,
            ))
            db.flush()
            db.add(DecisionContent(
                tenant_id=event.tenant_id, decision_id=new.decision_id, prompt=new.prompt,
                output=new.output, citations=canonical_json(citations),
            ))
            if on_commit:
                on_commit(db)
    if blocked is not None:
        raise ReleaseBlocked(reason or "", blocked)
    return event


def record_event(db: Session, principal: Principal | None, event_type: str,
                 body: dict[str, Any], decision_id: str | None = None) -> TenantEvent:
    """Append one event in its own transaction."""
    with ledger_write(db):
        event = append(db, event_type, body, principal=principal, decision_id=decision_id)
    return event


def stored_citations(content: DecisionContent) -> list[Citation]:
    return [Citation(**c) for c in json.loads(content.citations or "[]")]


def _get(db: Session, model, decision_id: str):
    return db.get(model, (tenant_of(db), decision_id), populate_existing=True)


def _reviewable(db: Session, principal: Principal, decision_id: str) -> TenantDecision:
    row = _someone_elses(db, principal, decision_id)
    if row.review_action or row.status not in (GateStatus.needs_review.value,
                                               GateStatus.warned.value):
        raise ReviewConflict("not_awaiting_review")
    return row


def applied_domains(entry: LedgerEntry) -> set[str]:
    """Every domain whose rules the decision was held to."""
    return {entry.domain, *entry.provenance.get("policy", {}).get("combined_with", [])}


def _someone_elses(db: Session, principal: Principal, decision_id: str) -> TenantDecision:
    """A decision of another person, in domains this member may work in. Not
    only the one that was named: the review may be required by another."""
    row = _get(db, TenantDecision, decision_id)
    if row is None:
        raise DecisionNotFound(decision_id)
    if (row.requester_issuer, row.requester_subject) == (
            principal.identity.issuer, principal.identity.subject):
        raise ReviewConflict("own_request")
    entry = _to_entry(row, _decision_event(db, decision_id))
    if not applied_domains(entry) <= set(principal.domains):
        raise ReviewConflict("domain_not_authorized")
    return row


def open_for_review(db: Session, principal: Principal, decision_id: str,
                    may_read: Callable[[Session, list[Citation]], bool],
                    ) -> tuple[LedgerEntry, DecisionContent]:
    """Record that this reviewer read the withheld text, then return it. If the
    access cannot be recorded, or the evidence is above the reviewer's
    clearance, nothing is returned."""
    with ledger_write(db):
        recheck(db, principal)
        _reviewable(db, principal, decision_id)
        content = _get(db, DecisionContent, decision_id)
        if content is None or content.output is None:
            raise ReviewConflict("content_redacted")
        if not may_read(db, stored_citations(content)):
            raise ReviewConflict("above_your_clearance")
        append(db, "review_access", {"fields": ["prompt", "output", "citations"]},
               principal=principal, decision_id=decision_id)
    entry = get_entry(db, decision_id)
    assert entry is not None
    return entry, content


def read_note(db: Session, principal: Principal, decision_id: str,
              may_read: Callable[[Session, list[Citation]], bool],
              ) -> tuple[TenantDecision, str | None, bool]:
    """The reviewed decision, the reviewer's note, and whether it was erased.
    A note can quote the answer and its evidence, so it needs the same
    clearance, and reading it is recorded in the same way."""
    with ledger_write(db):
        recheck(db, principal)
        row = _someone_elses(db, principal, decision_id)
        if not row.review_action:
            raise ReviewConflict("not_reviewed")
        content = _get(db, DecisionContent, decision_id)
        review = json.loads(_event(db, decision_id, "review").envelope)["body"]
        note = content.review_note if content else None
        erased = note is None and review["note_hash"] is not None
        if note is not None:
            # After an erasure nothing says which evidence a later note is about.
            if content.citations is None or not may_read(db, stored_citations(content)):
                raise ReviewConflict("above_your_clearance")
            append(db, "review_access", {"fields": ["review_note"]},
                   principal=principal, decision_id=decision_id)
    return row, note, erased


def _has_opened(db: Session, principal: Principal, decision_id: str) -> bool:
    return any(
        json.loads(e.envelope)["actor"].get("subject") == principal.identity.subject
        and json.loads(e.envelope)["actor"].get("issuer") == principal.identity.issuer
        and "output" in json.loads(e.envelope)["body"]["fields"]
        for e in db.execute(select(TenantEvent).where(
            TenantEvent.tenant_id == tenant_of(db), TenantEvent.decision_id == decision_id,
            TenantEvent.event_type == "review_access")).scalars()
    )


def record_review(db: Session, principal: Principal, decision_id: str, req: ReviewRequest,
                  approval_check: Callable[[Session, TenantDecision, DecisionContent],
                                           "str | None"]) -> LedgerEntry:
    """Resolve a withheld or warned decision exactly once.

    State is checked under the tenant's writer lock, so of two simultaneous
    reviews one is recorded and the other gets ReviewConflict.
    `approval_check` re-applies current policy before anything is released."""
    with ledger_write(db):
        recheck(db, principal)
        row = _reviewable(db, principal, decision_id)
        if not _has_opened(db, principal, decision_id):
            raise ReviewConflict("content_not_opened")
        content = _get(db, DecisionContent, decision_id)
        if req.decision != ReviewDecision.reject:
            if content.output is None:
                # Its citations are gone too, so nothing could be checked.
                raise ReviewConflict("content_redacted")
            reason = approval_check(db, row, content)
            if reason:
                raise ReviewConflict(reason)
        to_status = (GateStatus.rejected if req.decision == ReviewDecision.reject
                     else GateStatus.allowed).value
        original = _decision_event(db, decision_id)
        event = append(db, "review", {
            "action": req.decision.value,
            "from_status": row.status,
            "to_status": to_status,
            "released": to_status in RELEASED,
            "original_gate_status": row.gate_status,
            "decision_event_hash": original.event_hash,
            "note_hash": stable_hash(req.note) if req.note else None,
            "corrected_output_hash":
                stable_hash(req.corrected_output) if req.corrected_output else None,
        }, principal=principal, decision_id=decision_id)
        row.status = to_status
        row.reviewer_subject = principal.identity.subject
        row.review_action = req.decision.value
        row.reviewed_at = event.created_at
        content.review_note = req.note
        content.corrected_output = req.corrected_output
    entry = get_entry(db, decision_id)
    assert entry is not None
    return entry


def redact_content(db: Session, decision_id: str, reason: str) -> TenantEvent:
    """Erase a decision's raw text, keeping its digests. Operator tooling only:
    the API's database role cannot clear these columns. The text cannot be
    recovered from the ledger, but backups keep it until they expire."""
    with ledger_write(db):
        content = _get(db, DecisionContent, decision_id)
        if content is None:
            raise DecisionNotFound(decision_id)
        event = append(db, "content_redacted", {"reason": reason}, principal=None,
                       decision_id=decision_id)
        content.prompt = content.output = content.citations = None
        content.review_note = content.corrected_output = None
    return event


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------

def _event(db: Session, decision_id: str, event_type: str) -> TenantEvent | None:
    return db.execute(select(TenantEvent).where(
        TenantEvent.tenant_id == tenant_of(db), TenantEvent.decision_id == decision_id,
        TenantEvent.event_type == event_type)).scalar()


def _decision_event(db: Session, decision_id: str) -> TenantEvent | None:
    return _event(db, decision_id, "decision")


def _to_entry(row: TenantDecision, event: TenantEvent) -> LedgerEntry:
    values = {n: getattr(row, n) for n in LedgerEntry.model_fields if hasattr(TenantDecision, n)}
    return LedgerEntry(**values, event_hash=event.event_hash, prev_hash=event.prev_hash,
                       provenance=json.loads(event.envelope)["body"])


def get_entry(db: Session, decision_id: str) -> LedgerEntry | None:
    row = _get(db, TenantDecision, decision_id)
    return _to_entry(row, _decision_event(db, decision_id)) if row else None


def list_entries(db: Session, *, limit: int = 100, status: str | None = None,
                 requester: Identity | None = None, reviewed: bool = False,
                 domains: tuple[str, ...] | None = None,
                 oldest_first: bool = False) -> list[LedgerEntry]:
    """Newest first unless asked otherwise. `domains` keeps only decisions whose every applied domain
    is among them."""
    stmt = (select(TenantDecision, TenantEvent)
            .join(TenantEvent, (TenantEvent.tenant_id == TenantDecision.tenant_id)
                  & (TenantEvent.seq == TenantDecision.seq))
            .where(TenantDecision.tenant_id == tenant_of(db))
            .order_by(TenantDecision.seq if oldest_first else TenantDecision.seq.desc())
            .limit(limit))
    if status:
        stmt = stmt.where(TenantDecision.status == status)
    if reviewed:
        stmt = stmt.where(TenantDecision.review_action.is_not(None))
    if requester:
        stmt = stmt.where(TenantDecision.requester_issuer == requester.issuer,
                          TenantDecision.requester_subject == requester.subject)
    found: list[LedgerEntry] = []
    while True:
        rows = db.execute(stmt).all()
        entries = [_to_entry(r, e) for r, e in rows]
        found += [e for e in entries if domains is None or applied_domains(e) <= set(domains)]
        if len(rows) < limit or len(found) >= limit:
            return found[:limit]
        last = entries[-1].seq  # continue with the next page
        stmt = stmt.where(TenantDecision.seq > last if oldest_first else TenantDecision.seq < last)


def requested_by(db: Session, decision_id: str, identity: Identity) -> bool:
    row = _get(db, TenantDecision, decision_id)
    return row is not None and (row.requester_issuer, row.requester_subject) == (
        identity.issuer, identity.subject)


def get_content(db: Session, decision_id: str) -> DecisionContent | None:
    return _get(db, DecisionContent, decision_id)


def is_erased(db: Session, decision_id: str) -> bool:
    content = get_content(db, decision_id)
    return content is None or content.output is None


def _to_view(event: TenantEvent) -> LedgerEventView:
    return LedgerEventView(seq=event.seq, event_type=event.event_type,
                           decision_id=event.decision_id, created_at=event.created_at,
                           envelope=event.envelope, prev_hash=event.prev_hash,
                           event_hash=event.event_hash)


def list_events(db: Session, *, limit: int = 100, after_seq: int | None = None,
                event_type: str | None = None,
                decision_id: str | None = None) -> list[LedgerEventView]:
    """Newest first. With `after_seq` or `decision_id`, oldest first."""
    stmt = select(TenantEvent).where(TenantEvent.tenant_id == tenant_of(db))
    if event_type:
        stmt = stmt.where(TenantEvent.event_type == event_type)
    if decision_id:
        stmt = stmt.where(TenantEvent.decision_id == decision_id)
    if after_seq is not None:
        stmt = stmt.where(TenantEvent.seq > after_seq)
    ascending = decision_id or after_seq is not None
    stmt = stmt.order_by(TenantEvent.seq if ascending else TenantEvent.seq.desc())
    return [_to_view(e) for e in db.execute(stmt.limit(limit)).scalars()]


def status_event(db: Session, decision_id: str) -> TenantEvent:
    """The event that set the decision's current status."""
    return db.execute(select(TenantEvent).where(
        TenantEvent.tenant_id == tenant_of(db), TenantEvent.decision_id == decision_id,
        TenantEvent.event_type.in_(("decision", "review")))
        .order_by(TenantEvent.seq.desc()).limit(1)).scalar_one()


def head(db: Session) -> TenantEvent | None:
    return db.execute(select(TenantEvent).where(TenantEvent.tenant_id == tenant_of(db))
                      .order_by(TenantEvent.seq.desc()).limit(1)).scalar()


def cached_answer_matches_source(db: Session, response: CompletionResponse,
                                 request_hash: str | None) -> bool:
    """True if a cached answer is exactly what its source decision recorded, in
    this tenant, for this request (None: for a similar one). The cache is a
    separate, unauthenticated store: an entry that was altered, moved or came
    from elsewhere is treated as a miss."""
    event = _decision_event(db, response.decision_id)
    if is_erased(db, response.decision_id):
        return False  # the cache may still hold text that was erased here
    if event is None or response.receipt is None or event.event_hash != response.receipt.event_hash:
        return False
    body = json.loads(event.envelope)["body"]
    citations = [c.model_dump(mode="json") for c in response.citations]
    return (
        request_hash in (None, body["request"]["request_hash"])
        and body["decision"]["domain"] == response.domain
        and body["decision"]["risk_level"] == response.risk_level.value
        and body["decision"]["requested_risk"] == response.requested_risk.value
        and body["decision"]["gate_status"] == GateStatus.allowed.value == response.status.value
        and body["decision"]["output_hash"] == stable_hash(response.output)
        and body["decision"]["provider"] == response.provider
        and body["decision"]["citations_hash"] == stable_hash(citations)
        and body["evaluation"] == response.evaluation.model_dump(mode="json")
    )


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------

def _issue(reason: str, *, decision_id: str | None = None, seq: int | None = None) -> dict:
    return {"decision_id": decision_id, "seq": seq, "reason": reason}


def _check_chain(tenant_id: str, events: list[TenantEvent]) -> list[dict]:
    issues: list[dict] = []
    prev_hash = GENESIS
    for expected_seq, e in enumerate(events, start=1):
        where = {"decision_id": e.decision_id, "seq": e.seq}
        if e.seq != expected_seq or e.prev_hash != prev_hash:
            return issues + [_issue("event missing or reordered", **where)]
        if hash_envelope(e.envelope) != e.event_hash:
            issues.append(_issue("event tampered", **where))
        else:
            body = json.loads(e.envelope)
            if (body["tenant"], body["seq"], body["prev_hash"], body["type"],
                    body["decision_id"], body["created_at"]) != (
                    tenant_id, e.seq, e.prev_hash, e.event_type, e.decision_id, e.created_at):
                issues.append(_issue("event columns tampered", **where))
        prev_hash = e.event_hash
    return issues


def _check_state(rows: list[TenantDecision], contents: dict[str, DecisionContent],
                 events: list[TenantEvent]) -> list[dict]:
    """Every row must say what its events say."""
    issues: list[dict] = []
    decisions: dict[str, tuple[TenantEvent, dict]] = {}
    reviews: dict[str, tuple[TenantEvent, dict]] = {}
    redacted: dict[str | None, int] = {}  # newest erasure
    for e in events:
        envelope = json.loads(e.envelope)
        if e.event_type == "decision":
            decisions[str(e.decision_id)] = (e, envelope)
        elif e.event_type == "review":
            if e.decision_id in reviews or e.decision_id not in decisions:
                issues.append(_issue("illegal review", decision_id=e.decision_id, seq=e.seq))
            reviews[str(e.decision_id)] = (e, envelope)
        elif e.event_type == "content_redacted":
            redacted[e.decision_id] = e.seq

    by_id = {r.decision_id: r for r in rows}
    for decision_id in decisions.keys() - by_id.keys():
        issues.append(_issue("decision record missing", decision_id=decision_id))
    for decision_id in (by_id.keys() | contents.keys()) - decisions.keys():
        issues.append(_issue("decision has no ledger event", decision_id=decision_id))

    for decision_id, (event, envelope) in decisions.items():
        row = by_id.get(decision_id)
        if row is None:
            continue
        where = {"decision_id": decision_id, "seq": event.seq}
        d, evaluation = envelope["body"]["decision"], envelope["body"]["evaluation"]
        review = reviews.get(decision_id)
        expected = {
            "seq": event.seq, "created_at": event.created_at,
            "requester_issuer": envelope["actor"]["issuer"],
            "requester_subject": envelope["actor"]["subject"],
            **{k: d[k] for k in ("domain", "requested_risk", "risk_level", "gate_status",
                                 "provider", "cost_usd", "latency_ms", "cached")},
            **{k: evaluation[k] for k in ("faithfulness", "citation_coverage", "policy_score")},
            "status": review[1]["body"]["to_status"] if review else d["gate_status"],
            "reviewer_subject": review[1]["actor"]["subject"] if review else None,
            "review_action": review[1]["body"]["action"] if review else None,
            "reviewed_at": review[0].created_at if review else None,
        }
        issues += [_issue(f"{field} tampered", **where) for field, value in expected.items()
                   if getattr(row, field) != value]
        erased_at = redacted.get(decision_id, 0)
        issues += _check_content(contents.get(decision_id), d,
                                 review[1]["body"] if review else {}, bool(erased_at),
                                 bool(review and review[0].seq < erased_at), where)
        cache = envelope["body"].get("cache")
        if cache and (cache["source_decision_id"] not in decisions or
                      decisions[cache["source_decision_id"]][0].event_hash
                      != cache["source_event_hash"]):
            issues.append(_issue("cache source missing", **where))
    return issues


def _check_content(content: DecisionContent | None, decision: dict, review: dict,
                   redacted: bool, review_redacted: bool, where: dict) -> list[dict]:
    """A review can follow an erasure. Its own text is then still there."""
    if content is None:
        return [_issue("content missing", **where)]
    digests = {
        "prompt": decision["prompt_hash"], "output": decision["output_hash"],
        "citations": decision["citations_hash"],
        "review_note": review.get("note_hash"),
        "corrected_output": review.get("corrected_output_hash"),
    }
    issues = []
    for field, digest in digests.items():
        value = getattr(content, field)
        if review_redacted if field in ("review_note", "corrected_output") else redacted:
            ok = value is None
        elif value is None or digest is None:
            ok = value is None and digest is None
        else:
            ok = stable_hash(json.loads(value) if field == "citations" else value) == digest
        if not ok:
            issues.append(_issue(f"{field} tampered", **where))
    return issues


def verify_chain(db: Session, checkpoint: tuple[int, str] | None = None) -> dict:
    """Recompute every hash of the session's tenant and cross-check its tables.

    `checkpoint` is a (seq, event_hash) kept outside the database, such as a
    response receipt. It exposes a truncated or rebuilt chain, which the
    database alone cannot reveal."""
    tenant_id = tenant_of(db)
    with ledger_snapshot(db):
        def load(model, order):
            return list(db.execute(
                select(model).where(model.tenant_id == tenant_id).order_by(order)).scalars())

        events = load(TenantEvent, TenantEvent.seq)
        rows = load(TenantDecision, TenantDecision.seq)
        contents = {c.decision_id: c for c in load(DecisionContent, DecisionContent.decision_id)}
        issues = _check_chain(tenant_id, events)
        # Bodies are only interpreted once their hashes check out.
        if not issues:
            issues = _check_state(rows, contents, events)
        found = None
        if checkpoint:
            found = any((e.seq, e.event_hash) == checkpoint for e in events)
            if not found:
                issues.append(_issue("checkpoint not found", seq=checkpoint[0]))
        last = events[-1] if events else None
        counts = {"entries": len(rows), "events": len(events),
                  "head": {"seq": last.seq, "event_hash": last.event_hash} if last else None}
    first = issues[0] if issues else None
    return {
        "valid": not issues,
        "broken_at": first["decision_id"] if first else None,
        "reason": first["reason"] if first else None,
        **counts,
        "checkpoint_found": found,
        "issue_count": len(issues),
        "issues": issues[:MAX_ISSUES],
    }
