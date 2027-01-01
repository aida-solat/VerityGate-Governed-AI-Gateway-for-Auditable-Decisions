"""Read-only verifier for the global ledger written before tenants existed.

Covers both older formats: the v0.1.0 to v1.2.1 `decisions` chain, and the
`ledger_events` log of the unreleased 1.3.0-dev builds. Nothing here writes.
Old records keep their hashes, belong to no tenant and are not served by the
API. Operators verify them with `python -m app.admin verify-legacy`.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.hashing import canonical_json, chain_hash, stable_hash
from ..db import DecisionRecord, LedgerEvent, ledger_snapshot

GENESIS = "GENESIS"
MAX_ISSUES = 20
_REVIEW_COLUMNS = ("reviewer", "review_decision", "review_note", "reviewed_at")


def _event_hash(seq: int, prev_hash: str, event_type: str, decision_id: str | None,
                created_at: str, payload: str) -> str:
    return stable_hash([2, seq, prev_hash, event_type, decision_id, created_at, payload])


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


def archive_digest(db: Session) -> dict:
    """One digest over every old record and event, for a new tenant ledger to
    refer to. It fixes their state from now on and proves nothing earlier."""
    with ledger_snapshot(db):
        rows = _rows(db)
        events = list(db.execute(select(LedgerEvent).order_by(LedgerEvent.seq)).scalars())
        digest = hashlib.sha256(_rows_digest(rows, {}).encode())
        for e in events:
            digest.update(e.event_hash.encode())
    return {"decisions": len(rows), "events": len(events), "digest": digest.hexdigest()}
