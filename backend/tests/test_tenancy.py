"""One tenant can never see, use or affect another's data.

The HTTP half runs on SQLite. The row-level security half connects to a real
PostgreSQL as the role the API uses and tries to get around the application.
"""
import asyncio
import json
import threading

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app import migrate
from app.cache import DecisionCache
from app.db import MissingTenant, bind_tenant, ledger_snapshot, ledger_write, make_engine
from app.demo_data import ACME, BOREALIS
from app.governance import ledger
from app.schemas import CompletionRequest, ReviewRequest
from app.security import directory
from app.security.access import Classification, Identity, Role
from app.security.demo_issuer import ISSUER
from tests.conftest import GROUNDED, LedgerDb, ScriptedProvider, seeded_store, run_gateway
from tests.test_ledger import record

QUESTION = {"prompt": GROUNDED, "domain": "underwriting"}


# --- Over HTTP -------------------------------------------------------------

def test_same_question_same_document_id_different_tenants(as_user):
    a = as_user("olivia").post("/ai/complete", json=QUESTION).json()
    b = as_user("omar").post("/ai/complete", json=QUESTION).json()
    assert "620" in a["output"] and "580" not in a["output"]
    assert "580" in b["output"] and "620" not in b["output"]
    assert not b["cached"]  # Acme's identical request is no cache hit here
    assert [c["source"] for c in b["citations"]] == ["borealis_handbook"]
    assert a["receipt"]["tenant_id"] == ACME and b["receipt"]["tenant_id"] == BOREALIS


def test_guessed_ids_and_spoofed_headers_fail(as_user):
    held = as_user("olivia").post("/ai/complete", json={**QUESTION, "risk_level": "high"}).json()
    decision_id = held["decision_id"]
    assert held["status"] == "needs_review"

    casey = as_user("casey", BOREALIS)  # auditor of both, acting for Borealis
    assert casey.get(f"/ledger/{decision_id}").status_code == 404
    assert casey.get(f"/ledger/{decision_id}/events").status_code == 404
    assert decision_id not in casey.get("/ledger").text
    assert decision_id not in casey.get("/ledger/events").text
    rita, omar = as_user("rita"), as_user("omar")
    assert rita.post(f"/review/{decision_id}/open").status_code == 404
    assert rita.post(f"/review/{decision_id}", json={"decision": "approve"}).status_code == 404
    assert decision_id not in rita.get("/review/queue").text
    assert omar.get(f"/decisions/{decision_id}").status_code == 404

    for person in ("omar", "rita"):
        for tenant in (ACME, "no-such-tenant"):
            r = as_user(person, tenant).post("/ai/complete", json=QUESTION)
            assert (r.status_code, r.json()["detail"]["error"]) == (403, "not_a_member")
    # The body has no tenant, role or reviewer to spoof.
    assert as_user("omar").post("/ai/complete", json={
        **QUESTION, "tenant_id": ACME}).status_code == 422


def test_another_tenants_receipt_reveals_nothing(as_user):
    receipt = as_user("olivia").post("/ai/complete", json=QUESTION).json()["receipt"]
    params = {"seq": receipt["seq"], "event_hash": receipt["event_hash"]}
    assert as_user("ana").get("/ledger/verify", params=params).json()["checkpoint_found"]
    foreign = as_user("casey", BOREALIS).get("/ledger/verify", params=params).json()
    assert foreign["checkpoint_found"] is False


def test_members_of_several_tenants_must_choose(as_user):
    r = as_user("casey").get("/ledger")
    assert (r.status_code, r.json()["detail"]["error"]) == (400, "tenant_required")
    assert as_user("casey", ACME).get("/ledger").status_code == 200


def test_policies_are_limited_to_the_tenants_domains(as_user):
    assert {p["domain"] for p in as_user("olivia").get("/policies").json()} == {
        "default", "logistics", "underwriting"}
    assert {p["domain"] for p in as_user("omar").get("/policies").json()} == {"underwriting"}
    assert as_user("omar").get("/policies/logistics").status_code == 404


@pytest.mark.parametrize("person,domain", [
    ("olivia", "underwritting"), ("olivia", "healthcare"), ("omar", "logistics"),
    ("omar", "default")])
def test_domains_outside_the_tenant_are_refused(as_user, person, domain):
    # Until 1.3.0-dev an unknown domain got the laxer default policy.
    r = as_user(person).post("/ai/complete", json={"prompt": "x", "domain": domain})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "domain_not_authorized")


def test_risk_can_be_raised_but_not_lowered(as_user):
    r = as_user("omar").post("/ai/complete", json={**QUESTION, "risk_level": "low"}).json()
    assert (r["requested_risk"], r["risk_level"]) == ("low", "medium")
    r = as_user("omar").post("/ai/complete", json={**QUESTION, "risk_level": "high"}).json()
    assert r["risk_level"] == "high" and r["status"] == "needs_review"


def test_requesters_see_only_their_own_decisions(as_user):
    adam = as_user("adam")
    assert adam.put("/members/oscar", json={"roles": ["operator"]}).status_code == 200
    from app.api.deps import demo_issuer
    oscar = {"Authorization": f"Bearer {demo_issuer.token('oscar')}"}
    mine = as_user("olivia").post("/ai/complete", json=QUESTION).json()["decision_id"]
    client = as_user("olivia")._client
    assert client.get(f"/decisions/{mine}", headers=oscar).status_code == 404
    assert client.get("/decisions", headers=oscar).json() == []
    assert as_user("olivia").get(f"/decisions/{mine}").status_code == 200


def test_restricted_evidence_follows_clearance_and_groups(as_user, client):
    """policy-090 is restricted to group credit-risk. An operator without them
    never gets it, whatever they ask; one with both does."""
    question = {"prompt": "Who may waive the escalation rule with verified collateral above "
                          "200 percent?", "domain": "underwriting"}
    assert "policy-090" not in as_user("olivia").post("/ai/complete", json=question).text
    from app.api.deps import demo_issuer
    headers = {"Authorization": f"Bearer {demo_issuer.token('erin')}"}
    for clearance, groups, visible in [(2, [], False), (1, ["credit-risk"], False),
                                       (2, ["credit-risk"], True), (1, [], False)]:
        as_user("adam").put("/members/erin", json={
            "roles": ["operator"], "clearance": clearance, "groups": groups})
        r = client.post("/ai/complete", json=question, headers=headers)
        # The last case repeats the third request after access was withdrawn:
        # the cached answer with restricted text must not come back.
        assert ("policy-090" in r.text) is visible, (clearance, groups)
        assert ("exception committee may waive" in r.text) is visible


def test_admins_cannot_promote_themselves(as_user):
    r = as_user("adam").put("/members/adam", json={"roles": ["admin", "auditor", "reviewer"]})
    assert r.status_code == 409


def test_deactivated_members_lose_access_at_once(as_user, client):
    from app.api.deps import demo_issuer
    headers = {"Authorization": f"Bearer {demo_issuer.token('temp')}"}
    adam = as_user("adam")
    adam.put("/members/temp", json={"roles": ["auditor"]})
    assert client.get("/ledger", headers=headers).status_code == 200
    adam.put("/members/temp", json={"roles": ["auditor"], "active": False})
    assert client.get("/ledger", headers=headers).status_code == 403
    changes = as_user("ana").get("/ledger/events",
                                 params={"event_type": "membership_changed"}).json()
    newest = json.loads(changes[0]["envelope"])
    assert newest["actor"]["subject"] == "adam"
    assert newest["body"]["subject"] == "temp" and newest["body"]["active"] is False


# --- Changes while an answer is being produced -----------------------------

def change_member(ledger_db, **change):
    with ledger_db.session(subject="adam") as db, ledger_write(db):
        directory.put_member(db, ISSUER, "olivia", **{
            "roles": [Role.operator], "clearance": Classification.internal, "groups": [],
            "active": True, **change})


@pytest.mark.parametrize("change", [
    {"active": False}, {"roles": [Role.auditor]}, {"clearance": Classification.public}])
def test_access_revoked_during_generation_blocks_release(ledger_db, make_gateway, change):
    async def revoke_meanwhile():
        change_member(ledger_db, **change)
        return "An answer that must not be released."

    gateway = make_gateway(ScriptedProvider("openai", revoke_meanwhile))
    with ledger_db.session() as db:
        with pytest.raises(ledger.ReleaseBlocked, match="authorization_changed"):
            run_gateway(gateway.complete(CompletionRequest(**QUESTION), ledger_db.principal(), db))
        assert ledger.list_entries(db) == []
        blocked, = ledger.list_events(db, event_type="release_blocked")
        assert "must not be released" not in blocked.envelope
    assert len(gateway.cache) == 0


def test_evidence_revoked_during_generation_blocks_release(ledger_db, make_gateway):
    store = seeded_store()

    async def revoke_meanwhile():
        store.revoke(None, ACME, "policy-002")
        return "Applicants below 620 must be escalated to a senior underwriter."

    gateway = make_gateway(ScriptedProvider("openai", revoke_meanwhile), store=store)
    with ledger_db.session() as db:
        with pytest.raises(ledger.ReleaseBlocked, match="evidence_changed"):
            run_gateway(gateway.complete(CompletionRequest(**QUESTION), ledger_db.principal(), db))


def test_cached_answers_end_with_the_access_that_produced_them(ledger_db, make_gateway):
    gateway = make_gateway(ScriptedProvider(
        "openai", "Applicants with a credit score below 620 are classified as high risk and "
                  "must be escalated to a senior underwriter."))

    def ask():
        with ledger_db.session() as db:
            return run_gateway(gateway.complete(CompletionRequest(**QUESTION),
                                                ledger_db.principal(), db)).cached

    assert [ask(), ask()] == [False, True]
    change_member(ledger_db, groups=["new-group"])
    assert [ask(), ask()] == [False, True]


def test_provider_lists_of_tenant_and_policy_both_apply(ledger_db, make_gateway):
    principal = ledger_db.principal()
    gateway = make_gateway(ScriptedProvider("openai", "x"))
    policy = gateway.policies.find("underwriting")
    both = gateway.approved_providers
    limited = principal.tenant.model_copy(update={"approved_providers": ["openai", "x"]})
    from dataclasses import replace
    assert both(principal, policy) is None
    assert both(replace(principal, tenant=limited), policy) == ["openai", "x"]
    assert both(replace(principal, tenant=limited),
                policy.model_copy(update={"approved_providers": ["openai", "y"]})) == ["openai"]


def test_unbound_sessions_cannot_read_tenant_data(ledger_db):
    with Session(ledger_db.engine) as db:
        for call in (lambda: ledger.list_entries(db), lambda: ledger.verify_chain(db),
                     lambda: ledger.get_entry(db, "x"), lambda: directory.list_members(db)):
            with pytest.raises(MissingTenant):
                call()


# --- PostgreSQL row-level security, as the API's own role ------------------

@pytest.fixture
def pg(pg_urls):
    made = LedgerDb(pg_urls[1], pg_urls[0])
    for tenant, who in ((ACME, "olivia"), (BOREALIS, "omar")):
        with made.session(tenant, who) as db:
            record(db, made.principal(who, tenant), 1)
    yield made
    made.engine.dispose()
    made.owner.dispose()


TABLES = ("tenant_events", "tenant_decisions", "decision_content", "memberships", "tenants")


def tenants_in(db, table):
    return set(db.execute(text(f"SELECT DISTINCT tenant_id FROM {table}")).scalars())


def test_rls_hides_other_tenants_from_unfiltered_sql(pg):
    for table in TABLES:
        with pg.session(ACME) as db:
            assert tenants_in(db, table) == {ACME}
        with pg.session(BOREALIS, "omar") as db:
            assert tenants_in(db, table) == {BOREALIS}
            assert db.execute(text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"),
                              {"t": ACME}).scalar() == 0


def test_rls_denies_everything_without_a_tenant(pg):
    with pg.engine.connect() as conn:
        for table in TABLES:
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0


def test_rls_rejects_writes_into_another_tenant(pg):
    with pg.session(BOREALIS, "omar") as db:
        with pytest.raises(DBAPIError, match="row-level security"):
            db.execute(text("INSERT INTO tenant_events VALUES "
                            f"('{ACME}', 99, 'x', NULL, 't', '{{}}', 'p', 'h')"))
        db.rollback()
        assert db.execute(text(
            f"UPDATE tenant_decisions SET status = 'allowed' WHERE tenant_id = '{ACME}'"
        )).rowcount == 0


def test_own_membership_lookup_shows_only_own_rows(pg):
    with pg.session(None, "casey") as db:
        rows = db.execute(text("SELECT tenant_id, subject FROM memberships")).all()
        assert {tuple(r) for r in rows} == {(ACME, "casey"), (BOREALIS, "casey")}
        assert tenants_in(db, "tenants") == {ACME, BOREALIS}
    with pg.session(None, "omar") as db:
        assert tenants_in(db, "tenants") == {BOREALIS}


def test_every_new_transaction_is_bound_again(pg):
    """ledger_write, ledger_snapshot and rollback all start new transactions."""
    with pg.session(ACME) as db:
        for _ in range(3):
            assert tenants_in(db, "tenant_events") == {ACME}
            db.rollback()
            with ledger_write(db):
                assert tenants_in(db, "tenant_events") == {ACME}
            with ledger_snapshot(db):
                assert tenants_in(db, "tenant_events") == {ACME}


def test_pooled_connections_do_not_keep_a_tenant(pg):
    """One physical connection, reused by both tenants, a failure and nobody."""
    engine = make_engine(pg.url, pool_size=1, max_overflow=0)
    single = LedgerDb(pg.url, pg.owner_url)
    single.engine = engine
    for tenant, who in ((ACME, "olivia"), (BOREALIS, "omar"), (ACME, "olivia")):
        with single.session(tenant, who) as db:
            assert tenants_in(db, "tenant_events") == {tenant}
            with pytest.raises(DBAPIError):
                db.execute(text("SELECT * FROM no_such_table"))
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM tenant_events")).scalar() == 0
    engine.dispose()


def test_concurrent_requests_never_mix_tenants(pg):
    engine = make_engine(pg.url, pool_size=4, max_overflow=0)
    shared = LedgerDb(pg.url, pg.owner_url)
    shared.engine = engine
    wrong, errors = [], []

    def work(i):
        tenant, who = ((ACME, "olivia"), (BOREALIS, "omar"))[i % 2]
        try:
            for n in range(10):
                with shared.session(tenant, who) as db:
                    record(db, shared.principal(who, tenant), f"{i}-{n}")
                    if tenants_in(db, "tenant_events") != {tenant}:
                        wrong.append(i)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    engine.dispose()
    assert (wrong, errors) == ([], [])
    for tenant in (ACME, BOREALIS):
        with pg.session(tenant) as db:
            assert ledger.verify_chain(db)["entries"] == 61


def test_startup_refuses_a_role_that_bypasses_rls(pg):
    migrate.check_runtime_security(pg.engine)
    with pytest.raises(migrate.UnsafeDatabase, match="bypasses row-level security"):
        migrate.check_runtime_security(pg.owner)


@pytest.mark.parametrize("sql,message", [
    ("ALTER TABLE tenant_events NO FORCE ROW LEVEL SECURITY", "not forced on tenant_events"),
    ("ALTER TABLE memberships DISABLE ROW LEVEL SECURITY", "not forced on memberships"),
    ("ALTER TABLE tenant_decisions OWNER TO vg_test_app", "owns tenant_decisions"),
    ("CREATE TABLE extra (tenant_id text)", "not forced on extra"),
])
def test_startup_refuses_a_weakened_database(pg, sql, message):
    with pg.owner.begin() as conn:
        conn.execute(text(sql))
    with pytest.raises(migrate.UnsafeDatabase, match=message):
        migrate.check_runtime_security(pg.engine)


def test_review_flow_as_the_runtime_role(pg):
    ravi = pg.principal("ravi")
    with pg.session(subject="ravi") as db:
        ledger.open_for_review(db, ravi, "d1", lambda *_: True)
        entry = ledger.record_review(db, ravi, "d1", ReviewRequest(decision="reject"),
                                     lambda *_: None)
        assert entry.status.value == "rejected" and ledger.verify_chain(db)["valid"]
    with pg.session(BOREALIS, "omar") as db:
        assert ledger.get_entry(db, "d1").status.value == "needs_review"  # same ID, other tenant


def test_operator_tooling_works_without_a_superuser(empty_postgres, monkeypatch, tmp_path, capsys):
    """Managed databases give the schema owner no superuser rights."""
    from sqlalchemy import make_url

    from app import admin
    from app.config import get_settings

    superuser = make_engine(empty_postgres[0])
    with superuser.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(778)"))
        if not conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname='vg_test_owner'")).scalar():
            conn.execute(text("CREATE ROLE vg_test_owner LOGIN PASSWORD 'test-only-password' "
                              "NOSUPERUSER NOBYPASSRLS"))
        conn.execute(text("GRANT ALL ON SCHEMA public TO vg_test_owner"))
        conn.execute(text("CREATE EXTENSION vector"))
    url = make_url(empty_postgres[0]).set(username="vg_test_owner", password="test-only-password") \
        .render_as_string(hide_password=False)
    owner = make_engine(url)
    with pytest.raises(RuntimeError, match="GRANT USAGE ON SCHEMA"):
        migrate.upgrade(owner)
    with superuser.begin() as conn:
        conn.execute(text("GRANT USAGE ON SCHEMA public TO vg_test_app"))
    migrate.upgrade(owner)
    settings = get_settings().model_copy(update={"database_url": url, "auth_issuer": ISSUER})
    monkeypatch.setattr(admin, "get_settings", lambda: settings)
    config = tmp_path / "tenant.json"
    config.write_text('{"domains": {"underwriting": {"min_risk": "medium"}}}')
    assert admin.main(["tenant", "Example", "--id", "example", "--config", str(config)]) == 0
    assert admin.main(["member", "example", "boss", "--roles", "admin", "operator"]) == 0
    assert "no reviewer may work in every domain" in capsys.readouterr().err

    made = LedgerDb(empty_postgres[1], url)
    boss = made.principal("boss", "example")
    with made.session("example", "boss") as db:
        record(db, boss, 1)
        assert ledger.verify_chain(db)["events"] == 4  # genesis, tenant, member, decision
    capsys.readouterr()
    assert admin.main(["member", "example", "rex", "--roles", "reviewer"]) == 0
    assert capsys.readouterr().err == ""
    assert admin.main(["redact", "example", "d1", "--reason", "test"]) == 0
    assert admin.main(["verify", "example"]) == 0
    assert '"valid": true' in capsys.readouterr().out
    # Even the owner sees nothing without naming a tenant.
    with owner.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM tenant_events")).scalar() == 0
    migrate.check_runtime_security(made.engine)
    for engine in (owner, superuser, made.engine, made.owner):
        engine.dispose()
