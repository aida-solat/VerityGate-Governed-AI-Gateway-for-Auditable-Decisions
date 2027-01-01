"""What the API knows about signed checkpoints. It can read them, not make them.

The signer (/checkpointer) publishes its checkpoint files and the trust file
where the API can read them. The API holds no signing key and should have no
write access there. It uses them to show how much of a ledger is anchored and,
if configured, to stop releasing answers when anchoring has stalled.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.hashing import canonical_json
from ..db import TenantEvent, tenant_of

SIGNING_DOMAIN = b"veritygate.checkpoint.v1\n"


class CheckpointStale(RuntimeError):
    """Policy requires anchoring and it is missing, broken or too old."""


@dataclass(frozen=True)
class Anchoring:
    status: str  # "not_configured" | "anchored" | "missing" | "invalid"
    anchored_through: int = 0
    events: int = 0
    detail: str | None = None
    oldest_unanchored_at: str | None = None

    @property
    def unanchored_tail(self) -> int:
        return self.events - self.anchored_through


def _newest_valid(folder: Path, tenant: str) -> dict:
    """Payload of the newest checkpoint. Raises ValueError if it is not
    signed by a trusted key for this tenant."""
    lines = (folder / f"{tenant}.checkpoints.jsonl").read_text().splitlines()
    checkpoint = json.loads(lines[-1])
    payload = checkpoint["payload"]
    trusted = json.loads((folder / "trust.json").read_text())["keys"].get(payload["key_id"])
    if trusted is None:
        raise ValueError("untrusted key")
    if trusted.get("retired_at") and payload["created_at"] >= trusted["retired_at"]:
        raise ValueError("retired key")
    if payload["tenant"] != tenant:
        raise ValueError("other tenant")
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(trusted["public_key"])).verify(
            base64.b64decode(checkpoint["signature"]),
            SIGNING_DOMAIN + canonical_json(payload).encode())
    except InvalidSignature:
        raise ValueError("bad signature") from None
    return payload


def anchoring(db: Session, folder: str) -> Anchoring:
    tenant = tenant_of(db)
    mine = select(TenantEvent).where(TenantEvent.tenant_id == tenant)
    last = db.execute(mine.order_by(TenantEvent.seq.desc()).limit(1)).scalar()
    events = last.seq if last else 0

    def first_after(seq: int) -> str | None:
        event = db.execute(mine.where(TenantEvent.seq > seq)
                           .order_by(TenantEvent.seq).limit(1)).scalar()
        return event.created_at if event else None

    if not folder:
        return Anchoring("not_configured", events=events)
    try:
        payload = _newest_valid(Path(folder), tenant)
    except (FileNotFoundError, IndexError):
        return Anchoring("missing", events=events, oldest_unanchored_at=first_after(0))
    except (ValueError, KeyError, TypeError) as exc:
        return Anchoring("invalid", events=events, detail=str(exc)[:80],
                         oldest_unanchored_at=first_after(0))
    event = db.execute(mine.where(TenantEvent.seq == payload["seq"])).scalar()
    if event is None or event.event_hash != payload["event_hash"]:
        return Anchoring("invalid", events=events, detail="ledger does not match checkpoint",
                         oldest_unanchored_at=first_after(0))
    return Anchoring("anchored", payload["seq"], events,
                     oldest_unanchored_at=first_after(payload["seq"]))


def require_fresh(db: Session, folder: str, max_age_seconds: int,
                  now: datetime | None = None) -> None:
    """Raise if anchoring is broken, or events have waited too long for it."""
    state = anchoring(db, folder)
    if state.status == "invalid":
        raise CheckpointStale(state.detail or "invalid")
    if state.oldest_unanchored_at:
        waited = (now or datetime.utcnow()) - datetime.fromisoformat(state.oldest_unanchored_at)
        if waited.total_seconds() > max_age_seconds:
            raise CheckpointStale("events have waited too long for a checkpoint")
