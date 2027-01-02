"""A new revision never widens who may see a document.

Until 1.3.0-dev a revision without a classification became `internal` with no
groups, and the dashboard never sent either. Publishing a correction to a
restricted document therefore showed it to the whole company.
"""
import json
import threading

import pytest
from sqlalchemy.orm import Session

from app import demo_data
from app.db import ledger_write
from app.demo_data import ACME
from app.rag.base import DocumentInput, EvidenceRejected, ProtectionReduced, settle_access
from app.rag.store import ReferenceStore
from app.security.access import Classification
from app.security.demo_issuer import ISSUER
from tests.test_retrieval import pg, publish, scope, search, store  # noqa: F401  (fixtures)
from tests.test_retrieval import document as full_document

SECRET = "Zephyr waiver: the board may approve zephyr loans up to nine million."
QUESTION = {"prompt": "Who may approve zephyr loans, and up to what amount?",
            "domain": "underwriting"}


@pytest.fixture
def adam(as_user):
    return as_user("adam")


@pytest.fixture
def restricted(adam, request):
    """A restricted document for one group, under an ID of its own."""
    doc_id = f"zephyr-{abs(hash(request.node.name)) % 10**8}"
    r = adam.put(f"/evidence/{doc_id}", json={
        "title": "Zephyr", "source": "board_minutes", "domain": "underwriting",
        "classification": 2, "groups": ["credit-risk"], "text": SECRET})
    assert r.status_code == 200
    yield doc_id
    adam.delete(f"/evidence/{doc_id}")


def revise(adam, doc_id, **change):
    # Exactly what the dashboard sent: no classification and no groups.
    return adam.put(f"/evidence/{doc_id}", json={
        "title": "Zephyr", "source": "board_minutes", "domain": "underwriting",
        "text": SECRET + " Corrected.", **change})


def access(adam, doc_id):
    found, = [d for d in adam.get("/evidence").json() if d["doc_id"] == doc_id]
    return found["domain"], found["classification"], found["groups"]


KEPT = ("underwriting", 2, ["credit-risk"])


# --- Over HTTP -------------------------------------------------------------

def test_a_revision_keeps_the_access_rules_it_does_not_mention(adam, as_user, restricted):
    r = revise(adam, restricted)
    assert r.status_code == 200 and r.json()["revision"] == 2
    assert (r.json()["domain"], r.json()["classification"], r.json()["groups"]) == KEPT
    assert access(adam, restricted) == KEPT
    for body in (QUESTION, {**QUESTION, "domain": "default"}, {**QUESTION, "risk_level": "high"}):
        assert "nine million" not in as_user("olivia").post("/ai/complete", json=body).text
    event = json.loads(as_user("ana").get("/ledger/events", params={
        "event_type": "evidence_published"}).json()[0]["envelope"])
    assert event["actor"]["subject"] == "adam"
    assert (event["body"]["classification"], event["body"]["groups"]) == (2, ["credit-risk"])


def test_domain_may_be_left_out_as_well(adam, restricted):
    r = adam.put(f"/evidence/{restricted}", json={
        "title": "Zephyr", "source": "s", "text": "Only the text changes."})
    assert r.status_code == 200 and access(adam, restricted) == KEPT


@pytest.mark.parametrize("change,field", [
    ({"classification": 1}, "classification"), ({"classification": 0}, "classification"),
    ({"groups": []}, "groups"), ({"groups": ["credit-risk", "everyone"]}, "groups"),
    ({"groups": ["others"]}, "groups"), ({"domain": "logistics"}, "domain"),
])
def test_asking_for_wider_access_is_refused(adam, as_user, restricted, change, field):
    before = as_user("ana").get("/ledger/verify").json()["events"]
    r = revise(adam, restricted, **change)
    assert (r.status_code, r.json()["detail"]["error"]) == (409, "protection_reduced")
    assert r.json()["detail"]["fields"] == [field]
    assert access(adam, restricted) == KEPT
    assert as_user("ana").get("/ledger/verify").json()["events"] == before


def test_withdrawing_first_does_not_help(adam, restricted):
    assert adam.delete(f"/evidence/{restricted}").status_code == 204
    assert revise(adam, restricted, classification=1).status_code == 409
    assert revise(adam, restricted).status_code == 200
    assert access(adam, restricted) == KEPT


def test_access_can_be_narrowed(adam):
    body = {"title": "t", "source": "s", "domain": "underwriting", "text": "Narrowing."}
    for change, expected in [({"classification": 0}, (0, [])), ({"classification": 1}, (1, [])),
                             ({"groups": ["a", "b"]}, (1, ["a", "b"])), ({"groups": ["b"]}, (1, ["b"])),
                             ({"classification": 2}, (2, ["b"]))]:
        r = adam.put("/evidence/narrowing", json={**body, **change})
        assert r.status_code == 200
        assert (r.json()["classification"], r.json()["groups"]) == expected
    adam.delete("/evidence/narrowing")


@pytest.mark.parametrize("missing", ["domain", "classification"])
def test_a_new_document_states_who_may_see_it(adam, missing):
    body = {"title": "t", "source": "s", "domain": "underwriting", "classification": 1, "text": "x"}
    del body[missing]
    r = adam.put("/evidence/undeclared", json=body)
    assert r.status_code == 422 and missing in r.json()["detail"]
    assert "undeclared" not in adam.get("/evidence").text


def test_an_admin_removed_meanwhile_publishes_nothing(as_user, client, monkeypatch):
    """Embedding takes time. The right to publish is checked again at the end."""
    from app.api.deps import demo_issuer, gateway
    adam, headers = as_user("adam"), {"Authorization": f"Bearer {demo_issuer.token('tess')}"}
    adam.put("/members/tess", json={"roles": ["admin"], "clearance": 2})
    original = gateway.store.prepare

    def prepare(document):
        adam.put("/members/tess", json={"roles": ["admin"], "clearance": 2, "active": False})
        return original(document)

    monkeypatch.setattr(gateway.store, "prepare", prepare)
    r = client.put("/evidence/late", headers=headers, json={
        "title": "t", "source": "s", "domain": "underwriting", "classification": 0, "text": "x"})
    assert (r.status_code, r.json()["detail"]["error"]) == (403, "authorization_changed")
    assert "late" not in adam.get("/evidence").text


def test_withdrawing_and_member_changes_are_rechecked_too(as_user, client, monkeypatch):
    from app.api.deps import demo_issuer
    from app.security import directory
    adam, headers = as_user("adam"), {"Authorization": f"Bearer {demo_issuer.token('tess')}"}
    adam.put("/members/tess", json={"roles": ["admin"], "clearance": 2})
    monkeypatch.setattr(directory, "still_authorized", lambda *a: False)
    for method, path, body in (("DELETE", "/evidence/policy-001", None),
                               ("PUT", "/members/new-friend", {"roles": ["admin"]})):
        r = client.request(method, path, headers=headers, json=body)
        assert (r.status_code, r.json()["detail"]["error"]) == (403, "authorization_changed")
    monkeypatch.undo()
    assert "new-friend" not in adam.get("/members").text
    assert access(adam, "policy-001")[0] == "underwriting"


def test_reclassifying_covers_answers_that_were_given_before(adam, as_user):
    """The answer repeats the document, so it follows the document's new rules."""
    body = {"title": "t", "source": "s", "domain": "underwriting", "classification": 1,
            "text": "Quokka collateral is valued at seven percent by the marsupial desk."}
    adam.put("/evidence/quokka", json=body)
    question = {"prompt": "At what percent is quokka collateral valued?", "domain": "underwriting"}
    olivia = as_user("olivia")
    headers = {"Idempotency-Key": "quokka-question"}
    given = olivia.post("/ai/complete", json=question, headers=headers).json()
    assert "seven percent" in given["output"]
    path = f"/decisions/{given['decision_id']}"
    assert "seven percent" in olivia.get(path).json()["output"]
    held = olivia.post("/ai/complete", json={**question, "risk_level": "high"}).json()
    assert held["status"] == "needs_review"

    assert adam.put("/evidence/quokka", json={**body, "classification": 2,
                                              "groups": ["marsupials"]}).status_code == 200
    assert olivia.get(path).status_code == 403
    r = olivia.post("/ai/complete", json=question, headers=headers)
    assert r.json()["detail"]["error"] == "idempotency_evidence_changed"
    assert "seven percent" not in olivia.post("/ai/complete", json=question).text  # nor the cache
    r = as_user("ravi").post(f"/review/{held['decision_id']}/open")
    assert r.json()["detail"]["error"] == "above_your_clearance"
    adam.delete("/evidence/quokka")


# --- In PostgreSQL ---------------------------------------------------------

def bare(body, **kw):
    return DocumentInput(title="Rules", source="manual", text=body, **kw)


def test_both_search_channels_keep_a_revised_document_hidden(pg, store):  # noqa: F811
    protected = dict(classification=Classification.restricted, groups=["credit-risk"])
    publish(pg, store, "z", full_document("Zephyr loans need the board.", **protected))
    done = publish(pg, store, "z", bare("Zephyr loans need the whole board."))
    assert (done.info.revision, done.info.classification, done.info.groups) == (
        2, Classification.restricted, ["credit-risk"])
    for hidden in ("_lexical", "_dense"):  # each channel alone
        alone = type(store)(store.embedder, None, store.options)
        setattr(alone, hidden, lambda *a: [])
        for low in (scope(), scope(clearance=2), scope(groups=("credit-risk",))):
            assert search(pg, alone, "zephyr loans board", low).citations == []
            assert search(pg, alone, "zephyr loans board", low, None).citations == []
        cleared = scope(clearance=2, groups=("credit-risk",))
        assert [c.revision for c in search(pg, alone, "zephyr loans board", cleared).citations
                if c.doc_id == "z"] == [2]


def test_hidden_evidence_does_not_show_in_the_matching_domains(pg, store):  # noqa: F811
    """Otherwise the added rules would reveal that something is there."""
    publish(pg, store, "z", full_document("Zephyr shipments.", domain="logistics",
                                          classification=Classification.restricted))
    publish(pg, store, "y", full_document("Something about zephyr."))
    assert search(pg, store, "zephyr shipments", scope()).domains == ["underwriting"]
    assert search(pg, store, "zephyr shipments", scope(clearance=2)).domains == [
        "logistics", "underwriting"]


def test_concurrent_revisions_never_widen_access(pg, store):  # noqa: F811
    """One admin restricts the document while others publish corrections that
    do not mention access. Whatever the order, the restriction stays."""
    publish(pg, store, "z", full_document("Zephyr 0."))
    start, errors = threading.Barrier(6), []

    def work(n):
        try:
            start.wait()
            publish(pg, store, "z", full_document("Zephyr restricted.", groups=["board"],
                                                  classification=Classification.restricted)
                    if n == 0 else bare(f"Zephyr {n}."))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    with pg.session() as db:
        info, = [d for d in store.documents(db, ACME) if d.doc_id == "z"]
    assert (info.revision, info.classification, info.groups) == (
        7, Classification.restricted, ["board"])
    assert search(pg, store, "zephyr").citations == []


def test_past_citations_need_the_old_and_the_new_clearance(pg, store):  # noqa: F811
    publish(pg, store, "z", full_document("Zephyr one."))
    cited = search(pg, store, "zephyr").citations
    publish(pg, store, "z", bare("Zephyr two.", classification=Classification.restricted))
    with pg.session() as db:
        assert not store.may_read(db, scope(), cited)
        assert store.may_read(db, scope(clearance=2), cited)


def test_unchanged_documents_are_still_recognized(pg, store):  # noqa: F811
    """Seeding runs at every upgrade and must not make new revisions."""
    first = publish(pg, store, "z", full_document("Zephyr.", groups=["board"]))
    assert not publish(pg, store, "z", full_document("Zephyr.", groups=["board"])).changed
    assert not publish(pg, store, "z", bare("Zephyr.")).changed
    assert first.changed


# --- Rules and seeding -----------------------------------------------------

def test_settle_access_without_a_current_revision():
    with pytest.raises(EvidenceRejected, match="domain and classification"):
        settle_access(bare("x"), None)
    made = settle_access(bare("x", domain="d", classification=Classification.public), None)
    assert made.groups == []


def test_several_reductions_are_all_named():
    made = ReferenceStore()
    made.publish(None, ACME, "z", made.prepare(full_document(
        "x", classification=Classification.restricted, groups=["a"])))
    with pytest.raises(ProtectionReduced) as refused:
        made.publish(None, ACME, "z", made.prepare(full_document(
            "x", classification=Classification.public, groups=[], domain="logistics")))
    assert refused.value.fields == ["domain", "classification", "groups"]
    info, = made.documents(None, ACME)
    assert info.revision == 1


def test_seeding_again_leaves_changed_documents_alone(ledger_db):
    evidence = ReferenceStore()
    with Session(ledger_db.owner, autoflush=False) as db:
        demo_data.seed(db, evidence, ISSUER)
        evidence.publish(None, ACME, "policy-001", evidence.prepare(bare(
            "Edited by an admin.", classification=Classification.restricted)))
        evidence.revoke(None, ACME, "med-001")
        before = evidence.documents(None, ACME)
        demo_data.seed(db, evidence, ISSUER)
    assert evidence.documents(None, ACME) == before


@pytest.mark.parametrize("change", ["publish", "revise", "withdraw"])
def test_an_unrecorded_change_does_not_stay_in_memory(ledger_db, change):
    evidence = ReferenceStore()
    evidence.publish(None, ACME, "z", evidence.prepare(full_document("Old.")))
    before = evidence.documents(None, ACME)

    def apply(db):
        if change == "withdraw":
            return evidence.revoke(db, ACME, "z")
        return evidence.publish(db, ACME, "z" if change == "revise" else "new",
                                evidence.prepare(full_document("New.")))

    with ledger_db.session() as db:
        with pytest.raises(RuntimeError), ledger_write(db):
            apply(db)
            raise RuntimeError("the event cannot be written")
        assert evidence.documents(None, ACME) == before
        with ledger_write(db):
            apply(db)
        after = evidence.documents(None, ACME)
        assert after != before
        with pytest.raises(RuntimeError), ledger_write(db):
            raise RuntimeError("something else fails later")
        assert evidence.documents(None, ACME) == after


def test_operators_can_find_documents_that_were_widened_before(pg, store, monkeypatch, capsys):  # noqa: F811
    """Earlier builds reset the access of a revision. An upgrade cannot know
    which of those were intended, so it lists them."""
    from app import admin
    from app.config import get_settings
    from app.rag import postgres
    protected = dict(classification=Classification.restricted, groups=["board"])
    publish(pg, store, "fine", full_document("One.", groups=["a", "b"]))
    publish(pg, store, "fine", full_document("Two.", groups=["a"]))
    publish(pg, store, "z", full_document("Zephyr.", **protected))
    settings = get_settings().model_copy(update={"database_url": pg.owner_url})
    monkeypatch.setattr(admin, "get_settings", lambda: settings)
    assert admin.main(["widened", ACME]) == 0
    with monkeypatch.context() as m:
        m.setattr(postgres, "settle_access", lambda document, _: document)
        for n, change in enumerate([{"classification": Classification.internal}, {"groups": []},
                                    {"groups": ["board", "all"]}, {"domain": "logistics"}]):
            publish(pg, store, f"z{n}", full_document("Zephyr.", **protected))
            publish(pg, store, f"z{n}", full_document("Zephyr 2.", **{**protected, **change}))
    capsys.readouterr()
    assert admin.main(["widened", ACME]) == 1
    found = json.loads(capsys.readouterr().out)
    assert [(f["doc_id"], f["now"]["revision"]) for f in found] == [
        (f"z{n}", 2) for n in range(4)]
    # As the upgrade notes say: publish again, or withdraw and use a new ID.
    for doc_id in ("z0", "z1"):
        publish(pg, store, doc_id, full_document("Zephyr 3.", **protected))
    with pg.session() as db, ledger_write(db):
        for doc_id in ("z2", "z3"):
            store.revoke(db, ACME, doc_id)
    assert admin.main(["widened", ACME]) == 0
    with pytest.raises(SystemExit, match="no such tenant"):
        admin.main(["widened", "acme"])
