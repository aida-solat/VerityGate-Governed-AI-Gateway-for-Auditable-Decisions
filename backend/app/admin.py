"""Operator commands. Run them with the schema owner's DATABASE_URL.

    python -m app.admin tenant NAME --id ID --config config.json
    python -m app.admin member ID SUBJECT --roles admin [--clearance 2]
    python -m app.admin redact ID DECISION_ID --reason "erasure request 41"
    python -m app.admin verify ID
    python -m app.admin widened ID         documents that were better protected before
    python -m app.admin verify-legacy
    python -m app.admin seed-demo          synthetic tenants (not in shared)
    python -m app.admin cache-clear        drop this deployment's Redis entries

The API itself cannot create tenants or redact text: its database role lacks
the rights. A tenant's first admin is created here; admins add the others.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from .config import get_settings
from .db import Tenant, bind_tenant, ledger_write, make_engine
from .governance import ledger, legacy_ledger
from .security.access import Classification, Role, TenantConfig
from .security.directory import list_members, put_member, put_tenant


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("tenant")
    p.add_argument("name")
    p.add_argument("--id", required=True)
    p.add_argument("--config", type=Path, required=True)
    p = sub.add_parser("member")
    p.add_argument("id")
    p.add_argument("subject")
    p.add_argument("--roles", nargs="+", type=Role, required=True)
    p.add_argument("--clearance", type=lambda v: Classification(int(v)),
                   default=Classification.internal)
    p.add_argument("--groups", nargs="*", default=[])
    p = sub.add_parser("redact")
    p.add_argument("id")
    p.add_argument("decision_id")
    p.add_argument("--reason", required=True)
    sub.add_parser("verify").add_argument("id")
    sub.add_parser("widened").add_argument("id")
    for name in ("verify-legacy", "seed-demo", "cache-clear"):
        sub.add_parser(name)
    args = parser.parse_args(argv)
    settings = get_settings()

    if args.command == "cache-clear":
        from .cache_redis import RedisDecisionCache, create_cache
        cache = create_cache(settings)
        if not isinstance(cache, RedisDecisionCache):
            raise SystemExit("REDIS_URL is not set; an in-memory cache is cleared by a restart")
        print(f"removed {cache.clear()} entries")
        return 0

    engine = make_engine(settings.database_url)
    with Session(engine, autoflush=False, expire_on_commit=False) as db:
        if args.command == "verify-legacy":
            return _verify_legacy(db)
        if args.command == "seed-demo":
            if settings.deployment_profile == "shared":
                raise SystemExit("demo data is not allowed in the shared profile")
            from .demo_data import seed
            from .rag import create_store
            from .security.demo_issuer import ISSUER
            seed(db, create_store(settings),
                 ISSUER if settings.uses_demo_issuer else settings.auth_issuer)
            print("demo tenants are ready")
            return 0

        bind_tenant(db, args.id)
        if args.command == "verify":
            result = ledger.verify_chain(db)
            print(json.dumps(result, indent=2))
            return 0 if result["valid"] else 1
        if args.command == "widened":
            found = _widened(db, args.id)
            print(json.dumps(found, indent=2))
            return 1 if found else 0
        if args.command == "redact":
            event = ledger.redact_content(db, args.decision_id, args.reason)
            print(f"redacted; event {event.seq} {event.event_hash}")
            return 0
        with ledger_write(db):
            if args.command == "tenant":
                config = TenantConfig.model_validate_json(args.config.read_text())
                tenant = put_tenant(db, args.name, config)
                change = {"name": args.name, "config": config.model_dump(mode="json"),
                          "version": tenant.version}
                event_type = "tenant_configured"
            else:
                member = put_member(db, settings.auth_issuer, args.subject, roles=args.roles,
                                    clearance=args.clearance, groups=args.groups, active=True)
                change = {"subject": args.subject, "roles": json.loads(member.roles),
                          "clearance": member.clearance, "groups": args.groups,
                          "active": True, "version": member.version}
                event_type = "membership_changed"
            db.flush()
            event = ledger.append(db, event_type, change, principal=None)
        print(f"done; event {event.seq} {event.event_hash}")
        tenant_now = db.get(Tenant, args.id)
        assert tenant_now is not None
        _warn_without_reviewer(db, TenantConfig.model_validate_json(tenant_now.config))
    return 0


def _widened(db: Session, tenant_id: str) -> list[dict]:
    """Documents in use that an earlier revision protected better. Earlier 1.3
    builds widened access when a revision left out its access rules."""
    if db.get_bind().dialect.name != "postgresql":
        raise SystemExit("only PostgreSQL keeps earlier revisions")
    if db.get(Tenant, tenant_id) is None:
        raise SystemExit(f"no such tenant: {tenant_id}")
    revisions: dict[str, list[dict]] = {}
    for row in db.execute(text(
            "SELECT DISTINCT doc_id, revision, domain, classification, groups, active "
            "FROM evidence_chunks WHERE tenant_id = :t ORDER BY doc_id, revision"),
            {"t": tenant_id}).mappings():
        revisions.setdefault(row["doc_id"], []).append(dict(row))
    found = []
    for *earlier, now in revisions.values():
        for old in earlier:
            groups = set(old["groups"])
            if now["active"] and (
                    now["classification"] < old["classification"]
                    or now["domain"] != old["domain"]
                    or groups and not (now["groups"] and set(now["groups"]) <= groups)):
                found.append({"doc_id": now["doc_id"], "before": old, "now": now})
                break
    return found


def _warn_without_reviewer(db: Session, config: TenantConfig) -> None:
    """A question can concern every domain, and its reviewer needs them all."""
    for member in list_members(db):
        groups = set(json.loads(member.groups))
        if (member.active and Role.reviewer.value in json.loads(member.roles)
                and all(not r.groups or groups & set(r.groups) for r in config.domains.values())):
            return
    print("warning: no reviewer may work in every domain. Questions under a general-purpose "
          "domain, or without matching evidence, can then be reviewed by nobody.", file=sys.stderr)


def _verify_legacy(db: Session) -> int:
    if not inspect(db.get_bind()).has_table("ledger_events"):
        raise SystemExit("run `python -m app.migrate` first (it adds tables and alters none)")
    result = legacy_ledger.verify_chain(db)
    print(json.dumps({**result, "archive": legacy_ledger.archive_digest(db)}, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())
