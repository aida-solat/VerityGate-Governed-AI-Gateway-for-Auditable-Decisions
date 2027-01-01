#!/usr/bin/env python3
"""Sign and verify checkpoints of a VerityGate tenant ledger, from outside it.

    vgcheckpoint.py keygen --dir DIR
    vgcheckpoint.py sign   --dir DIR --tenant T --events EXPORT.jsonl
    vgcheckpoint.py verify --trust trust.json --checkpoints FILE --tenant T
                           --events EXPORT.jsonl [--max-age SECONDS]
    vgcheckpoint.py export --url URL --tenant T --out EXPORT.jsonl
                           (bearer token of an auditor in VERITYGATE_TOKEN)

Why it is separate: anyone who controls the API's database can rebuild a whole
chain so that it verifies. They cannot sign. This program shares no code with
the API and recomputes every hash itself, so it also does not trust the API's
own "valid" answer. Run `sign` where the API and its database administrators
have no access to DIR.

What a checkpoint proves: the chain up to its sequence number is the one that
was signed. Events after the newest checkpoint are only protected once the next
one is signed. An event that was false when it was written stays false.

Exit status: 0 verified or signed, 1 a check failed, 2 wrong usage.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

FORMAT = 1
CHAIN_SCHEMA = 3
SIGNING_DOMAIN = b"veritygate.checkpoint.v1\n"
EVENT_DOMAIN = b"veritygate.event.v3\n"
FIELDS = {"format", "chain_schema", "tenant", "seq", "event_hash", "created_at", "key_id",
          "previous"}


class CheckFailed(Exception):
    pass


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode()


def key_id(public: Ed25519PublicKey) -> str:
    raw = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()[:16]


# --------------------------------------------------------------------------
# The chain
# --------------------------------------------------------------------------

def check_chain(events: list[dict], tenant: str) -> dict[int, str]:
    """Recompute the chain from its first event. Returns seq -> hash."""
    hashes: dict[int, str] = {}
    previous = "GENESIS"
    for expected, event in enumerate(events, start=1):
        digest = hashlib.sha256(EVENT_DOMAIN + event["envelope"].encode()).hexdigest()
        body = json.loads(event["envelope"])
        if body.get("v") != CHAIN_SCHEMA or body.get("tenant") != tenant:
            raise CheckFailed(f"event {expected} belongs to another chain")
        if body.get("seq") != expected or body.get("prev_hash") != previous:
            raise CheckFailed(f"chain breaks at event {expected}")
        if digest != event["event_hash"]:
            raise CheckFailed(f"event {expected} does not match its hash")
        hashes[expected] = previous = digest
    return hashes


def read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# --------------------------------------------------------------------------
# Checkpoints
# --------------------------------------------------------------------------

def verify_checkpoint(checkpoint: dict, trust: dict, tenant: str) -> dict:
    """Check one signed checkpoint against the trusted keys. The key is looked
    up by ID in the trust file; nothing in the checkpoint supplies a key."""
    payload = checkpoint.get("payload")
    if not isinstance(payload, dict) or set(payload) != FIELDS:
        raise CheckFailed("malformed checkpoint")
    if payload["format"] != FORMAT or payload["chain_schema"] != CHAIN_SCHEMA:
        raise CheckFailed("unsupported checkpoint version")
    trusted = trust["keys"].get(payload["key_id"])
    if trusted is None:
        raise CheckFailed(f"key {payload['key_id']} is not trusted")
    retired = trusted.get("retired_at")
    if retired and payload["created_at"] >= retired:
        raise CheckFailed(f"key {payload['key_id']} was retired before this checkpoint")
    public = Ed25519PublicKey.from_public_bytes(base64.b64decode(trusted["public_key"]))
    try:
        public.verify(base64.b64decode(checkpoint["signature"]),
                      SIGNING_DOMAIN + canonical(payload))
    except (InvalidSignature, KeyError, ValueError):
        raise CheckFailed(f"bad signature on checkpoint {payload['seq']}") from None
    if payload["tenant"] != tenant:
        raise CheckFailed("checkpoint belongs to another tenant")
    return payload


def verify(checkpoints: list[dict], events: list[dict], trust: dict, tenant: str,
           max_age: float | None = None, now: datetime | None = None,
           at_least: int = 0) -> dict:
    """Every checkpoint is genuine and they form one line, and the exported
    chain passes through all of them. `at_least` is the newest sequence number
    the verifier has seen before: an older checkpoint file is a rollback."""
    if not checkpoints:
        raise CheckFailed("no checkpoint")
    hashes = check_chain(events, tenant)
    previous, last_seq = None, 0
    for checkpoint in checkpoints:
        payload = verify_checkpoint(checkpoint, trust, tenant)
        if payload["previous"] != previous or payload["seq"] <= last_seq:
            raise CheckFailed(f"checkpoint {payload['seq']} does not follow the one before it")
        if payload["seq"] not in hashes:
            raise CheckFailed(f"ledger was truncated: event {payload['seq']} is missing")
        if hashes[payload["seq"]] != payload["event_hash"]:
            raise CheckFailed(f"ledger was rewritten at or before event {payload['seq']}")
        previous, last_seq = digest(checkpoint), payload["seq"]
    if last_seq < at_least:
        raise CheckFailed(f"rollback: a checkpoint for event {at_least} was seen before")
    newest = payload
    age = ((now or datetime.now(timezone.utc))
           - datetime.fromisoformat(newest["created_at"])).total_seconds()
    tail = len(events) - last_seq
    if max_age is not None and tail and age > max_age:
        raise CheckFailed(f"newest checkpoint is {age:.0f} seconds old, with {tail} events since")
    return {"tenant": tenant, "checkpoints": len(checkpoints), "anchored_through": last_seq,
            "events": len(events), "unanchored_tail": tail, "age_seconds": round(age)}


def digest(checkpoint: dict) -> str:
    return hashlib.sha256(canonical(checkpoint)).hexdigest()


def sign(folder: Path, tenant: str, events: list[dict],
         now: datetime | None = None) -> dict | None:
    """Extend the signed line to the newest event, or refuse. The signer keeps
    its own history, so it never signs a chain that contradicts an earlier
    signature. Returns None if there is nothing new."""
    private = serialization.load_pem_private_key((folder / "signing.pem").read_bytes(), None)
    assert isinstance(private, Ed25519PrivateKey)
    trust = json.loads((folder / "trust.json").read_text())
    path = folder / f"{tenant}.checkpoints.jsonl"
    existing = read_lines(path)
    if existing:
        state = verify(existing, events, trust, tenant)
        if not state["unanchored_tail"]:
            return None
    hashes = check_chain(events, tenant)
    if not hashes:
        raise CheckFailed("the ledger is empty")
    seq = max(hashes)
    payload = {
        "format": FORMAT, "chain_schema": CHAIN_SCHEMA, "tenant": tenant, "seq": seq,
        "event_hash": hashes[seq],
        "created_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        "key_id": key_id(private.public_key()),
        "previous": digest(existing[-1]) if existing else None,
    }
    checkpoint = {"payload": payload, "signature": base64.b64encode(
        private.sign(SIGNING_DOMAIN + canonical(payload))).decode()}
    with path.open("a") as handle:
        handle.write(canonical(checkpoint).decode() + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return checkpoint


def keygen(folder: Path) -> str:
    """Create a signing key. If one exists, retire it and keep trusting what
    it signed until now."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    trust_path, key_path = folder / "trust.json", folder / "signing.pem"
    trust = json.loads(trust_path.read_text()) if trust_path.exists() else {"keys": {}}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for known in trust["keys"].values():
        known.setdefault("retired_at", now)
    private = Ed25519PrivateKey.generate()
    public = private.public_key()
    new_id = key_id(public)
    trust["keys"][new_id] = {"public_key": base64.b64encode(public.public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode(),
        "created_at": now}
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    partial = folder / "signing.pem.new"
    partial.unlink(missing_ok=True)
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(pem)
    trust_path.write_text(json.dumps(trust, indent=1) + "\n")
    partial.replace(key_path)
    return new_id


def export(url: str, tenant: str, out: Path, token: str) -> int:
    """Copy the event log through the API, as an auditor. It holds digests and
    metadata, not prompts, answers or evidence text."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise CheckFailed("refusing to send a token without TLS")
    after, count = 0, 0
    with out.open("w") as handle:
        while True:
            request = urllib.request.Request(
                f"{url.rstrip('/')}/ledger/events?after_seq={after}&limit=1000",
                headers={"Authorization": f"Bearer {token}", "X-VerityGate-Tenant": tenant})
            with urllib.request.urlopen(request, timeout=30) as response:
                page = json.load(response)
            for event in page:
                handle.write(json.dumps({"envelope": event["envelope"],
                                         "event_hash": event["event_hash"]}) + "\n")
            count += len(page)
            if len(page) < 1000:
                return count
            after = page[-1]["seq"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("keygen")
    p.add_argument("--dir", type=Path, required=True)
    p = sub.add_parser("sign")
    p.add_argument("--dir", type=Path, required=True)
    p.add_argument("--tenant", required=True)
    p.add_argument("--events", type=Path, required=True)
    p = sub.add_parser("verify")
    p.add_argument("--trust", type=Path, required=True)
    p.add_argument("--checkpoints", type=Path, required=True)
    p.add_argument("--tenant", required=True)
    p.add_argument("--events", type=Path, required=True)
    p.add_argument("--max-age", type=float)
    p.add_argument("--at-least", type=int, default=0,
                   help="newest checkpointed event number you have verified before")
    p = sub.add_parser("export")
    p.add_argument("--url", required=True)
    p.add_argument("--tenant", required=True)
    p.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "keygen":
            print(f"signing key {keygen(args.dir)}; give verifiers {args.dir / 'trust.json'}")
        elif args.command == "sign":
            signed = sign(args.dir, args.tenant, read_lines(args.events))
            print(f"signed event {signed['payload']['seq']}" if signed else "nothing new")
        elif args.command == "verify":
            print(json.dumps(verify(
                read_lines(args.checkpoints), read_lines(args.events),
                json.loads(args.trust.read_text()), args.tenant, args.max_age,
                at_least=args.at_least)))
        else:
            token = os.environ.get("VERITYGATE_TOKEN")
            if not token:
                parser.error("set VERITYGATE_TOKEN")
            print(f"exported {export(args.url, args.tenant, args.out, token)} events")
    except CheckFailed as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
