"""Safe client retries: the same key and request give the same decision.

A key belongs to one member of one tenant. Only its digest is stored. While the
first request runs, others with the key get 409. Afterwards they get the stored
decision for 24 hours. The same key with another request, or after the member's
access, the rules or the evidence changed, is a conflict. If the decision's text was
erased, the key says so. It never causes a second answer.

A claim is a lease. If its worker dies, the key frees itself when the lease
ends. A worker that is only slow may still be running then, so every
acquisition writes a new random owner, and only that owner can complete or
release the claim. A worker that was replaced cannot commit its decision.

This prevents duplicate decisions here. It cannot prevent duplicate billing at
a model vendor: if the process dies after the vendor answered, a retry asks
again. Requests that failed or were blocked free their key.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy.orm import Session

from .core.hashing import stable_hash
from .db import IdempotencyKey, ledger_write, tenant_of
from .schemas import CompletionRequest
from .security.access import Principal

KEEP = timedelta(hours=24)


class IdempotencyConflict(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        # key_reused | in_progress | claim_lost | evidence_changed | policy_changed
        self.reason = reason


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
        self._owner: str | None = None  # set by each acquisition

    def _row(self, db: Session) -> IdempotencyKey | None:
        assert self._identity[0] == tenant_of(db)
        return db.get(IdempotencyKey, self._identity, populate_existing=True)

    def _held(self, db: Session) -> IdempotencyKey | None:
        """The open claim, if this acquisition still holds it. Call under the
        writer lock, which every change of a claim takes."""
        row = self._row(db)
        if (row is None or self._owner is None or row.owner != self._owner
                or row.decision_id is not None):
            return None
        return row

    def is_held(self, db: Session) -> bool:
        return self._held(db) is not None

    def begin(self, db: Session) -> str | None:
        """Claim the key. Returns the decision ID if it is already done."""
        with ledger_write(db):
            now = datetime.utcnow()  # after waiting for the lock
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
            self._owner = row.owner = uuid4().hex
            row.fingerprint, row.decision_id = self._fingerprint, None
            row.expires_at = now + self._lease
        return None

    def finish(self, db: Session, decision_id: str) -> None:
        """Call inside the transaction that records the decision. If another
        worker took the key over, this raises and so rolls the decision back."""
        row = self._held(db)
        if row is None:
            raise IdempotencyConflict("claim_lost")
        row.decision_id = decision_id
        row.expires_at = datetime.utcnow() + KEEP

    def abandon(self, db: Session) -> None:
        """Free the key, unless another worker holds it by now."""
        with ledger_write(db):
            row = self._held(db)
            if row is not None:
                db.delete(row)
