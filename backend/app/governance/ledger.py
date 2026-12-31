"""Tamper-evident decision ledger.

Two linked structures are kept:

`decisions`      Current state of each decision, plus the original (v1) hash
                 chain over input, evidence digest, output and gate outcome.
                 Its schema and hash formula are unchanged, so rows written by
                 earlier versions verify exactly as before.

`ledger_events`  Append-only log. Each event's hash covers its whole payload:
                 the original automated decision with policy, evidence,
                 evaluation, provider and cache provenance; each human review;
                 and each provider failure. Verification also checks that every
                 `decisions` row still says what its events say.

Rows from before the event log are never rewritten or backfilled. The first
append to such a database writes one `legacy_anchor` event with a digest over
all of them, which fixes their state from that moment on. It proves nothing
about changes made earlier.

Limits: hashes are unkeyed and stored next to the data. Someone who can write
to the database can rebuild the whole log, or drop its newest events. Detecting
that needs a head hash kept elsewhere (see `verify_chain(checkpoint=...)`).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.hashing import canonical_json, chain_hash, stable_hash
from ..db import DecisionRecord, LedgerEvent, ledger_snapshot, ledger_write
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

GENESIS = "GENESIS"
MAX_ISSUES = 20

# Columns that a review changes. Everything else in a row is fixed at creation.
_REVIEW_COLUMNS = ("reviewer", "review_decision", "review_note", "reviewed_at")


class DecisionNotFound(LookupError):
    pass


class ReviewConflict(RuntimeError):
    """The decision is not (or no longer) awaiting review."""


# --------------------------------------------------------------------------
# Event log
# --------------------------------------------------------------------------

def _event_hash(seq: int, prev_hash: str, event_type: str, decision_id: str | None,
                created_at: str, payload: str) -> str:
    return stable_hash([2, seq, prev_hash, event_type, decision_id, created_at, payload])


def _append(db: Session, event_type: str, decision_id: str | None,
            payload: dict[str, Any], created_at: datetime | None = None) -> LedgerEvent:
    """Append one event. Must run inside `ledger_write`."""
    head = db.execute(select(LedgerEvent).order_by(LedgerEvent.seq.desc()).limit(1)).scalar()
    if head is None and event_type != "legacy_anchor":
        head = _anchor_legacy_rows(db)
    seq = head.seq + 1 if head else 1
    prev_hash = head.event_hash if head else GENESIS
    body = canonical_json(payload)
    stamp = (created_at or datetime.utcnow()).isoformat()
    event = LedgerEvent(
        seq=seq, event_type=event_type, decision_id=decision_id, created_at=stamp,
        payload=body, prev_hash=prev_hash,
        event_hash=_event_hash(seq, prev_hash, event_type, decision_id, stamp, body),
    )
    db.add(event)
    db.flush()
    return event


def _anchor_legacy_rows(db: Session) -> LedgerEvent | None:
    rows = _rows(db)
    if not rows:
        return None
    issues = _check_decision_chain(rows)
    return _append(db, "legacy_anchor", None, {
        "schema": "veritygate.legacy_anchor/1",
        "entries": len(rows),
        "rows_digest": _rows_digest(rows, {}),
        "chain_valid_when_anchored": not issues,
        "issues_when_anchored": issues[:MAX_ISSUES],
    })


def _rows(db: Session) -> list[DecisionRecord]:
    return list(db.execute(
        select(DecisionRecord).order_by(DecisionRecord.created_at, DecisionRecord.decision_id)
    ).scalars())


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _rows_digest(rows: Iterable[DecisionRecord], first_reviews: dict[str, dict]) -> str:
    """Digest of complete legacy rows. A row reviewed after it was anchored is
    first wound back, using its review event, to how it was before."""
    digest = hashlib.sha256()
    for row in rows:
        values = {c.name: getattr(row, c.name) for c in DecisionRecord.__table__.columns}
        review = first_reviews.get(row.decision_id)
        if review:
            values.update(dict.fromkeys(_REVIEW_COLUMNS), status=review["from_status"])
        values = {k: _iso(v) if isinstance(v, datetime) else v for k, v in values.items()}
        digest.update(canonical_json(values).encode("utf-8") + b"\n")
    return digest.hexdigest()


# --------------------------------------------------------------------------
# Writes
# --------------------------------------------------------------------------

def record_decision(
    db: Session,
    *,
    decision_id: str,
    status: GateStatus,
    risk_level: RiskLevel,
    provider: str,
    domain: str | None,
    prompt: str,
    output: str,
    evidence: str,
    citations: list[Citation],
    evaluation: EvaluationResult,
    cost_usd: float,
    latency_ms: float,
    cached: bool,
    provenance: dict[str, Any] | None = None,
) -> tuple[DecisionRecord, LedgerEvent]:
    """Store a decision and its event in one transaction.

    `provenance` carries the request, provider, policy, config and cache
    sections assembled by the gateway."""
    with ledger_write(db):
        prev = db.execute(
            select(DecisionRecord).order_by(DecisionRecord.created_at.desc()).limit(1)
        ).scalar()
        prev_hash = prev.decision_hash if prev else None

        # The v1 chain is ordered by time. Keep time strictly increasing even
        # if the clock steps back or two appends share a microsecond.
        created_at = datetime.utcnow()
        if prev and created_at <= prev.created_at:
            created_at = prev.created_at + timedelta(microseconds=1)

        citation_dump = [c.model_dump(mode="json") for c in citations]
        input_hash = stable_hash({"prompt": prompt, "risk": risk_level.value, "domain": domain})
        evidence_hash = stable_hash(citation_dump)
        output_hash = stable_hash(output)
        decision_hash = chain_hash(
            prev_hash, input_hash, evidence_hash, output_hash, status.value
        )

        rec = DecisionRecord(
            decision_id=decision_id,
            status=status.value,
            gate_status=status.value,
            risk_level=risk_level.value,
            provider=provider,
            domain=domain,
            prompt=prompt,
            output=output,
            evidence=evidence,
            input_hash=input_hash,
            evidence_hash=evidence_hash,
            output_hash=output_hash,
            decision_hash=decision_hash,
            prev_hash=prev_hash,
            faithfulness=evaluation.faithfulness,
            citation_coverage=evaluation.citation_coverage,
            policy_score=evaluation.policy_score,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            cached=cached,
            created_at=created_at,
        )
        event = _append(db, "decision", decision_id, {
            **(provenance or {}),
            "schema": "veritygate.decision/1",
            "decision": {
                "gate_status": status.value,
                "risk_level": risk_level.value,
                "domain": domain,
                "provider": provider,
                "input_hash": input_hash,
                "output_hash": output_hash,
                "evidence_text_hash": stable_hash(evidence),
                "evidence_hash": evidence_hash,
                "decision_hash": decision_hash,
                "prev_decision_hash": prev_hash,
                "cost_usd": cost_usd,
                "latency_ms": latency_ms,
                "cached": cached,
            },
            "citations": citation_dump,
            "evaluation": evaluation.model_dump(mode="json"),
        }, created_at)
        db.add(rec)
    return rec, event


def record_provider_failure(db: Session, *, request_id: str,
                            payload: dict[str, Any]) -> LedgerEvent:
    """Record that a request got no answer. There is no decision row."""
    with ledger_write(db):
        event = _append(db, "provider_failure", request_id,
                        {**payload, "schema": "veritygate.provider_failure/1"})
    return event


def record_review(db: Session, decision_id: str, req: ReviewRequest) -> LedgerEntry:
    """Resolve a withheld or warned decision exactly once.

    Eligibility is checked under the writer lock, so of two simultaneous
    reviews one is recorded and the other gets ReviewConflict."""
    with ledger_write(db):
        rec = db.get(DecisionRecord, decision_id, populate_existing=True)
        if rec is None:
            raise DecisionNotFound(decision_id)
        if rec.reviewer is not None or rec.status not in (
            GateStatus.needs_review.value, GateStatus.warned.value
        ):
            raise ReviewConflict(rec.status)

        note = req.note
        if req.decision == ReviewDecision.override:
            # The original output stays as it is; the correction is a note.
            note = (
                f"{note or ''} | corrected_output_hash={stable_hash(req.corrected_output)}"
                f" | corrected_output={req.corrected_output}"
            ).strip(" |")
        to_status = (GateStatus.rejected if req.decision == ReviewDecision.reject
                     else GateStatus.allowed).value
        reviewed_at = datetime.utcnow()

        original = _decision_event(db, decision_id)
        _append(db, "review", decision_id, {
            "schema": "veritygate.review/1",
            "action": req.decision.value,
            "reviewer": req.reviewer,
            "reviewer_identity": "self-reported",
            "note": req.note,
            "corrected_output": req.corrected_output,
            "from_status": rec.status,
            "to_status": to_status,
            "original_gate_status": rec.gate_status,
            "decision_hash": rec.decision_hash,
            "decision_event_hash": original.event_hash if original else None,
            "recorded_note": note,
        }, reviewed_at)

        rec.status = to_status
        rec.reviewer = req.reviewer
        rec.review_decision = req.decision.value
        rec.review_note = note
        rec.reviewed_at = reviewed_at
    entry = get_entry(db, decision_id)
    assert entry is not None
    return entry


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------

def _decision_event(db: Session, decision_id: str) -> LedgerEvent | None:
    return db.execute(
        select(LedgerEvent).where(LedgerEvent.decision_id == decision_id,
                                  LedgerEvent.event_type == "decision")
    ).scalar()


def _to_entry(rec: DecisionRecord, event: LedgerEvent | None) -> LedgerEntry:
    values = {name: getattr(rec, name) for name in LedgerEntry.model_fields
              if hasattr(DecisionRecord, name)}
    return LedgerEntry(
        **values,
        ledger_seq=event.seq if event else None,
        ledger_event_hash=event.event_hash if event else None,
        provenance=json.loads(event.payload) if event else None,
    )


def _to_view(event: LedgerEvent) -> LedgerEventView:
    return LedgerEventView(
        seq=event.seq, event_type=event.event_type, decision_id=event.decision_id,
        created_at=event.created_at, payload=json.loads(event.payload),
        prev_hash=None if event.prev_hash == GENESIS else event.prev_hash,
        event_hash=event.event_hash,
    )


def get_entry(db: Session, decision_id: str) -> LedgerEntry | None:
    rec = db.get(DecisionRecord, decision_id)
    return _to_entry(rec, _decision_event(db, decision_id)) if rec else None


def list_entries(db: Session, limit: int = 100, status: str | None = None) -> list[LedgerEntry]:
    stmt = select(DecisionRecord).order_by(DecisionRecord.created_at.desc()).limit(limit)
    if status:
        stmt = stmt.where(DecisionRecord.status == status)
    recs = db.execute(stmt).scalars().all()
    events = {e.decision_id: e for e in db.execute(
        select(LedgerEvent).where(LedgerEvent.event_type == "decision",
                                  LedgerEvent.decision_id.in_([r.decision_id for r in recs]))
    ).scalars()}
    return [_to_entry(r, events.get(r.decision_id)) for r in recs]


def list_events(db: Session, *, limit: int = 100, event_type: str | None = None,
                decision_id: str | None = None) -> list[LedgerEventView]:
    """Newest first, or the full history of one decision in order."""
    stmt = select(LedgerEvent)
    if event_type:
        stmt = stmt.where(LedgerEvent.event_type == event_type)
    if decision_id:
        stmt = stmt.where(LedgerEvent.decision_id == decision_id).order_by(LedgerEvent.seq)
    else:
        stmt = stmt.order_by(LedgerEvent.seq.desc())
    return [_to_view(e) for e in db.execute(stmt.limit(limit)).scalars()]


def cached_answer_matches_source(db: Session, response: CompletionResponse) -> bool:
    """True if a cached answer is exactly what its source decision recorded.

    The cache is a separate, unauthenticated store. An entry that was altered,
    or that came from another database, is treated as a miss."""
    event = _decision_event(db, response.decision_id)
    if event is None or event.event_hash != response.ledger_event_hash:
        return False
    payload = json.loads(event.payload)
    return (
        payload["decision"]["gate_status"] == GateStatus.allowed.value
        and response.status == GateStatus.allowed
        and payload["decision"]["output_hash"] == stable_hash(response.output)
        and payload["decision"]["provider"] == response.provider
        and payload["citations"] == [c.model_dump(mode="json") for c in response.citations]
        and payload["evaluation"] == response.evaluation.model_dump(mode="json")
    )


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------

def _issue(reason: str, *, decision_id: str | None = None, seq: int | None = None) -> dict:
    return {"decision_id": decision_id, "seq": seq, "reason": reason}


def _check_decision_chain(rows: list[DecisionRecord]) -> list[dict]:
    """Verify the v1 chain by following its links from the first row."""
    issues: list[dict] = []
    children: dict[str | None, list[DecisionRecord]] = {}
    for rec in rows:
        children.setdefault(rec.prev_hash, []).append(rec)
        if stable_hash(rec.output) != rec.output_hash:
            issues.append(_issue("output tampered", decision_id=rec.decision_id))
        if stable_hash({"prompt": rec.prompt, "risk": rec.risk_level,
                        "domain": rec.domain}) != rec.input_hash:
            issues.append(_issue("input tampered", decision_id=rec.decision_id))
        if chain_hash(rec.prev_hash, rec.input_hash, rec.evidence_hash,
                      rec.output_hash, rec.gate_status) != rec.decision_hash:
            issues.append(_issue("chain broken", decision_id=rec.decision_id))

    hashes = {rec.decision_hash for rec in rows}
    for prev_hash, linked in children.items():
        if prev_hash is not None and prev_hash not in hashes:
            issues += [_issue("chain broken", decision_id=r.decision_id) for r in linked]
        elif len(linked) > 1:
            issues += [_issue("chain fork", decision_id=r.decision_id) for r in linked[1:]]
    return _dedupe(issues)


def _dedupe(issues: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    return [i for i in issues if not (key := tuple(i.values())) in seen and not seen.add(key)]


def _check_event_chain(events: list[LedgerEvent]) -> list[dict]:
    issues: list[dict] = []
    prev_hash, expected_seq = GENESIS, 1
    for e in events:
        if e.seq != expected_seq or e.prev_hash != prev_hash:
            issues.append(_issue("event missing or reordered", decision_id=e.decision_id, seq=e.seq))
        if _event_hash(e.seq, e.prev_hash, e.event_type, e.decision_id,
                       e.created_at, e.payload) != e.event_hash:
            issues.append(_issue("event tampered", decision_id=e.decision_id, seq=e.seq))
        prev_hash, expected_seq = e.event_hash, e.seq + 1
    return issues


def _check_rows_against_events(rows: list[DecisionRecord],
                               events: list[LedgerEvent]) -> list[dict]:
    """Every row must say what its events say, and every row needs an event or
    the legacy anchor."""
    issues: list[dict] = []
    decisions: dict[str, tuple[LedgerEvent, dict]] = {}
    reviews: dict[str, tuple[LedgerEvent, dict]] = {}
    anchor: dict | None = None
    for e in events:
        payload = json.loads(e.payload)
        if e.event_type == "decision":
            decisions[e.decision_id] = (e, payload)
        elif e.event_type == "review":
            if e.decision_id in reviews:
                issues.append(_issue("duplicate review", decision_id=e.decision_id, seq=e.seq))
            reviews[e.decision_id] = (e, payload)
        elif e.event_type == "legacy_anchor":
            anchor = payload

    by_id = {r.decision_id: r for r in rows}
    for decision_id in decisions.keys() | reviews.keys():
        if decision_id not in by_id:
            issues.append(_issue("decision record missing", decision_id=decision_id))

    for rec in rows:
        review = reviews.get(rec.decision_id)
        if review:
            event, p = review
            expected = (p["to_status"], p["reviewer"], p["action"], p["recorded_note"],
                        event.created_at)
        elif rec.decision_id in decisions:
            expected = (rec.gate_status, None, None, None, None)
        else:
            expected = None  # unreviewed legacy row: covered by the anchor digest
        actual = (rec.status, rec.reviewer, rec.review_decision, rec.review_note,
                  _iso(rec.reviewed_at))
        if expected and actual != expected:
            issues.append(_issue("review state tampered", decision_id=rec.decision_id))

        if rec.decision_id not in decisions:
            continue
        event, p = decisions[rec.decision_id]
        d, ev = p["decision"], p["evaluation"]
        recorded = {
            "gate_status": d["gate_status"], "risk_level": d["risk_level"],
            "domain": d["domain"], "provider": d["provider"], "input_hash": d["input_hash"],
            "output_hash": d["output_hash"], "evidence_hash": d["evidence_hash"],
            "decision_hash": d["decision_hash"], "prev_hash": d["prev_decision_hash"],
            "cost_usd": d["cost_usd"], "latency_ms": d["latency_ms"], "cached": d["cached"],
            "faithfulness": ev["faithfulness"], "citation_coverage": ev["citation_coverage"],
            "policy_score": ev["policy_score"],
        }
        for field, value in recorded.items():
            if getattr(rec, field) != value:
                issues.append(_issue(f"{field} tampered", decision_id=rec.decision_id))
        if _iso(rec.created_at) != event.created_at:
            issues.append(_issue("created_at tampered", decision_id=rec.decision_id))
        if stable_hash(rec.evidence) != d["evidence_text_hash"]:
            issues.append(_issue("evidence tampered", decision_id=rec.decision_id))
        if stable_hash(p["citations"]) != d["evidence_hash"]:
            issues.append(_issue("citations inconsistent", decision_id=rec.decision_id))
        source = (p.get("cache") or {}).get("source_decision_id")
        if source and (source not in decisions
                       or decisions[source][0].event_hash != p["cache"]["source_event_hash"]):
            issues.append(_issue("cache source missing", decision_id=rec.decision_id))

    legacy = [r for r in rows if r.decision_id not in decisions]
    if events:
        anchored = anchor["entries"] if anchor else 0
        if len(legacy) > anchored:
            issues += [_issue("decision has no ledger event", decision_id=r.decision_id)
                       for r in legacy[anchored:]]
        elif len(legacy) < anchored:
            issues.append(_issue("legacy records missing"))
        if anchor and len(legacy) >= anchored and anchor["rows_digest"] != _rows_digest(
            legacy[:anchored], {k: p for k, (_, p) in reviews.items()}
        ):
            issues.append(_issue("legacy records tampered"))
    return issues


def verify_chain(db: Session, checkpoint: tuple[int, str] | None = None) -> dict:
    """Recompute every hash and cross-check records against events.

    `checkpoint` is a (seq, event_hash) kept outside the database, such as the
    receipt on a completion. It exposes a truncated or rebuilt log, which the
    database alone cannot reveal."""
    with ledger_snapshot(db):
        rows = _rows(db)
        events = list(db.execute(select(LedgerEvent).order_by(LedgerEvent.seq)).scalars())

        issues = _check_decision_chain(rows)
        event_issues = _check_event_chain(events)
        # Payloads are only interpreted once their hashes check out.
        event_issues += [] if event_issues else _check_rows_against_events(rows, events)
        checkpoint_ok = None
        if checkpoint:
            seq, expected = checkpoint
            checkpoint_ok = any(e.seq == seq and e.event_hash == expected for e in events)
            if not checkpoint_ok:
                event_issues.append(_issue("checkpoint not found", seq=seq))
        decided = {e.decision_id for e in events if e.event_type == "decision"}
        head = events[-1] if events else None
        result = {
            "entries": len(rows),
            "events": len(events),
            # Rows from before the event log: only the v1 fields are chained.
            "legacy_entries": sum(r.decision_id not in decided for r in rows),
            "legacy_anchored": any(e.event_type == "legacy_anchor" for e in events),
            "head": {"seq": head.seq, "event_hash": head.event_hash} if head else None,
        }
    all_issues = issues + event_issues
    first = all_issues[0] if all_issues else None
    return {
        "valid": not all_issues,
        "broken_at": first["decision_id"] if first else None,
        "reason": first["reason"] if first else None,
        **result,
        "decision_chain_valid": not issues,
        "event_log_valid": not event_issues,
        "checkpoint_found": checkpoint_ok,
        "issue_count": len(all_issues),
        "issues": all_issues[:MAX_ISSUES],
    }

