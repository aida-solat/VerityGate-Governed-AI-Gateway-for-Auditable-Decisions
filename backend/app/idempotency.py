"""Safe client retries: the same key and request give the same decision.

A key belongs to one member of one tenant. Only its digest is stored. While the
first request runs, others with the key get 409. Afterwards they get the stored
decision for 24 hours. The same key with another request, or after the member's
access changed, is a conflict.

This prevents duplicate decisions here. It cannot prevent duplicate billing at
a model vendor: if the process dies after the vendor answered, a retry asks
again. Requests that failed or were blocked free their key.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from .core.hashing import stable_hash
from .db import IdempotencyKey, ledger_write, tenant_of
from .schemas import CompletionRequest
from .security.access import Principal

KEEP = timedelta(hours=24)


class IdempotencyConflict(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason  # "key_reused" | "in_progress"


class Claim:
    """One request's hold on its key."""

    def __init__(self, principal: Principal, key: str, req: CompletionRequest,
                 lease_seconds: float) -> None:
        self._identity = (
            principal.tenant_id,
            stable_hash([principal.identity.issuer, principal.identity.subject]),
            stable_hash(key))
        self._fingerprint = stable_hash([req.model_dump(mode="json"), principal.authz_version])
        self._lease = timedelta(seconds=lease_seconds)

    def _row(self, db: Session) -> IdempotencyKey | None:
        assert self._identity[0] == tenant_of(db)
        return db.get(IdempotencyKey, self._identity, populate_existing=True)

    def begin(self, db: Session) -> str | None:
        """Claim the key. Returns the decision ID if it is already done."""
        now = datetime.utcnow()
        with ledger_write(db):
            row = self._row(db)
            if row and row.expires_at > now:
                if row.fingerprint != self._fingerprint:
                    raise IdempotencyConflict("key_reused")
                if row.decision_id is None:
                    raise IdempotencyConflict("in_progress")
                return row.decision_id
            if row is None:
                row = IdempotencyKey(tenant_id=self._identity[0], subject_hash=self._identity[1],
                                     key_hash=self._identity[2])
                db.add(row)
            # If this process dies, the key frees itself when the lease ends.
            row.fingerprint, row.decision_id = self._fingerprint, None
            row.expires_at = now + self._lease
        return None

    def finish(self, db: Session, decision_id: str) -> None:
        """Call inside the transaction that records the decision."""
        row = self._row(db)
        if row is not None:
            row.decision_id = decision_id
            row.expires_at = datetime.utcnow() + KEEP

    def abandon(self, db: Session) -> None:
        with ledger_write(db):
            row = self._row(db)
            if row is not None and row.decision_id is None:
                db.delete(row)
