"""External checkpoints: what they catch, what they cannot, and who can sign."""
import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.hashing import canonical_json
from app.governance import checkpoints, ledger
from tests.conftest import ACME, BOREALIS, GROUNDED, ScriptedProvider, run_gateway
from tests.test_ledger import add, record, verify

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("vgcheckpoint", ROOT / "checkpointer/vgcheckpoint.py")
vg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vg)


def export(ledger_db, tenant=ACME):
    with ledger_db.session(tenant) as db:
        return [{"envelope": e.envelope, "event_hash": e.event_hash}
                for e in ledger.list_events(db, after_seq=0, limit=1000)]


@pytest.fixture
def signer(tmp_path):
    folder = tmp_path / "signer"
    vg.keygen(folder)
    return folder


def trust(folder):
    return json.loads((folder / "trust.json").read_text())


def signed(folder, tenant=ACME):
    return vg.read_lines(folder / f"{tenant}.checkpoints.jsonl")


def check(ledger_db, folder, tenant=ACME, **kw):
    return vg.verify(signed(folder, tenant), export(ledger_db, tenant), trust(folder), tenant, **kw)


def rebuild_chain(ledger_db, change, upto=None):
    """What an attacker with full database access can do: change history and
    recompute every hash, so that the database verifies itself again."""
    events = export(ledger_db)
    previous = "GENESIS"
    for seq, event in enumerate(events, start=1):
        envelope = json.loads(event["envelope"])
        envelope["prev_hash"] = previous
        change(envelope)
        text = canonical_json(envelope)
        previous_old, previous = previous, ledger.hash_envelope(text)
        ledger_db.tamper("UPDATE tenant_events SET envelope = :e, prev_hash = :p, event_hash = :h "
                         "WHERE tenant_id = :t AND seq = :s",
                         e=text, p=previous_old, h=previous, t=ACME, s=seq)


def forge_requester(envelope):
    if envelope["type"] == "decision" and envelope["seq"] == 2:
        envelope["actor"]["subject"] = "someone-else"


def test_signing_follows_the_chain_and_leaves_a_visible_tail(ledger_db, signer):
    add(ledger_db, 2)
    assert vg.sign(signer, ACME, export(ledger_db))["payload"]["seq"] == 3
    assert vg.sign(signer, ACME, export(ledger_db)) is None  # nothing new
    with ledger_db.session() as db:
        record(db, ledger_db.principal(), 9)
    state = check(ledger_db, signer)
    assert (state["anchored_through"], state["unanchored_tail"]) == (3, 1)
    vg.sign(signer, ACME, export(ledger_db))
    # The age is in whole seconds, so it may differ between the two calls.
    after = check(ledger_db, signer)
    assert 0 <= after["age_seconds"] < 60
    assert after == {**state, "checkpoints": 2, "anchored_through": 4, "unanchored_tail": 0,
                     "age_seconds": after["age_seconds"]}


def test_a_rebuilt_chain_fools_the_database_but_not_the_checkpoint(ledger_db, signer):
    add(ledger_db, 2)
    vg.sign(signer, ACME, export(ledger_db))
    rebuild_chain(ledger_db, forge_requester)
    ledger_db.tamper("UPDATE tenant_decisions SET requester_subject = 'someone-else' "
                     "WHERE decision_id = 'd1'")
    assert verify(ledger_db)["valid"]  # the limit of hashes stored beside the data
    with pytest.raises(vg.CheckFailed, match="rewritten"):
        check(ledger_db, signer)
    with pytest.raises(vg.CheckFailed, match="rewritten"):
        vg.sign(signer, ACME, export(ledger_db))  # and the signer will not bless it


def test_truncation_before_a_checkpoint_is_caught(ledger_db, signer):
    add(ledger_db, 2)
    vg.sign(signer, ACME, export(ledger_db))
    for table in ("decision_content", "tenant_decisions", "tenant_events"):
        ledger_db.tamper(f"DELETE FROM {table} WHERE decision_id = 'd2'")
    assert verify(ledger_db)["valid"]
    with pytest.raises(vg.CheckFailed, match="truncated"):
        check(ledger_db, signer)


def test_the_unanchored_tail_is_not_protected(ledger_db, signer):
    """A documented limit, kept as a test so that nobody claims otherwise."""
    add(ledger_db, 1)
    vg.sign(signer, ACME, export(ledger_db))
    with ledger_db.session() as db:
        record(db, ledger_db.principal(), 2)
    for table in ("decision_content", "tenant_decisions", "tenant_events"):
        ledger_db.tamper(f"DELETE FROM {table} WHERE decision_id = 'd2'")
    assert check(ledger_db, signer)["unanchored_tail"] == 0


@pytest.mark.parametrize("field,value", [
    ("seq", 1), ("event_hash", "0" * 64), ("tenant", BOREALIS), ("created_at", "2030-01-01"),
    ("previous", "x"), ("key_id", "other"), ("format", 2)])
def test_altered_checkpoints_are_refused(ledger_db, signer, field, value):
    add(ledger_db, 1)
    vg.sign(signer, ACME, export(ledger_db))
    altered = signed(signer)
    altered[0]["payload"][field] = value
    with pytest.raises(vg.CheckFailed):
        vg.verify(altered, export(ledger_db), trust(signer), ACME)


def test_a_key_shipped_with_the_checkpoint_is_not_trusted(ledger_db, signer, tmp_path):
    add(ledger_db, 1)
    attacker = tmp_path / "attacker"
    vg.keygen(attacker)
    vg.sign(attacker, ACME, export(ledger_db))
    forged = signed(attacker)
    forged[0]["public_key"] = list(trust(attacker)["keys"].values())[0]["public_key"]
    with pytest.raises(vg.CheckFailed, match="not trusted"):
        vg.verify(forged, export(ledger_db), trust(signer), ACME)


def test_checkpoints_of_another_tenant_are_refused(ledger_db, signer):
    add(ledger_db, 1)
    vg.sign(signer, BOREALIS, export(ledger_db, BOREALIS))
    with pytest.raises(vg.CheckFailed, match="another tenant"):
        vg.verify(signed(signer, BOREALIS), export(ledger_db), trust(signer), ACME)
    with pytest.raises(vg.CheckFailed, match="another chain"):
        vg.sign(signer, ACME, export(ledger_db, BOREALIS))


def test_rolled_back_or_gapped_checkpoint_files_are_refused(ledger_db, signer):
    for i in (1, 2, 3):
        with ledger_db.session() as db:
            record(db, ledger_db.principal(), i)
        vg.sign(signer, ACME, export(ledger_db))
    lines, events, keys = signed(signer), export(ledger_db), trust(signer)
    assert vg.verify(lines, events, keys, ACME)["anchored_through"] == 4
    assert vg.verify(lines[:1], events, keys, ACME)["anchored_through"] == 2
    with pytest.raises(vg.CheckFailed, match="rollback"):
        vg.verify(lines[:1], events, keys, ACME, at_least=4)
    for broken in ([lines[0], lines[2]], [lines[1]], [lines[0], lines[0]], lines[::-1]):
        with pytest.raises(vg.CheckFailed, match="does not follow"):
            vg.verify(broken, events, keys, ACME)
    with pytest.raises(vg.CheckFailed, match="no checkpoint"):
        vg.verify([], events, keys, ACME)


def test_key_rotation(ledger_db, signer):
    add(ledger_db, 1)
    before = datetime.now(timezone.utc) - timedelta(minutes=5)
    vg.sign(signer, ACME, export(ledger_db), now=before)
    old_key = (signer / "signing.pem").read_bytes()
    vg.keygen(signer)
    assert (signer / "signing.pem").read_bytes() != old_key
    with ledger_db.session() as db:
        record(db, ledger_db.principal(), 2)
    vg.sign(signer, ACME, export(ledger_db))
    assert check(ledger_db, signer)["checkpoints"] == 2  # both keys still verify
    # A stolen retired key cannot sign anything new.
    (signer / "signing.pem").write_bytes(old_key)
    with ledger_db.session() as db:
        record(db, ledger_db.principal(), 3)
    vg.sign(signer, ACME, export(ledger_db), now=datetime.now(timezone.utc) + timedelta(hours=1))
    with pytest.raises(vg.CheckFailed, match="retired"):
        check(ledger_db, signer)


def test_signing_key_is_private_and_absent_from_what_verifiers_get(signer):
    assert (signer / "signing.pem").stat().st_mode & 0o077 == 0
    assert "PRIVATE" not in (signer / "trust.json").read_text()
    ignored = subprocess.run(["git", "check-ignore", "-q", ".checkpoints/x/signing.pem"], cwd=ROOT)
    assert ignored.returncode in (0, 128)  # 128: not a git checkout
    # The API never imports the signer or a private key type.
    for path in (ROOT / "backend/app").rglob("*.py"):
        source = path.read_text()
        assert "vgcheckpoint" not in source and "Ed25519PrivateKey" not in source


def test_command_line_end_to_end(ledger_db, tmp_path):
    add(ledger_db, 1)
    events = tmp_path / "events.jsonl"
    events.write_text("\n".join(json.dumps(e) for e in export(ledger_db)))
    folder = tmp_path / "s"

    def run(*args):
        return subprocess.run([sys.executable, ROOT / "checkpointer/vgcheckpoint.py", *args],
                              capture_output=True, text=True)

    assert run("keygen", "--dir", folder).returncode == 0
    assert "signed event 2" in run("sign", "--dir", folder, "--tenant", ACME,
                                   "--events", events).stdout
    args = ("verify", "--trust", folder / "trust.json", "--tenant", ACME, "--events", events,
            "--checkpoints", folder / f"{ACME}.checkpoints.jsonl")
    assert json.loads(run(*args).stdout)["anchored_through"] == 2
    events.write_text(events.read_text().replace("olivia", "mallory"))
    failed = run(*args)
    assert failed.returncode == 1 and "FAILED" in failed.stderr


# --- Inside the API --------------------------------------------------------

def test_the_api_reports_anchoring(ledger_db, signer):
    add(ledger_db, 1)

    def state():
        with ledger_db.session() as db:
            return checkpoints.anchoring(db, str(signer))

    assert state().status == "missing"
    vg.sign(signer, ACME, export(ledger_db))
    assert (state().status, state().unanchored_tail) == ("anchored", 0)
    with ledger_db.session() as db:
        record(db, ledger_db.principal(), 2)
        assert checkpoints.anchoring(db, "").status == "not_configured"
    assert state().unanchored_tail == 1
    rebuild_chain(ledger_db, forge_requester)
    assert (state().status, state().detail) == ("invalid", "ledger does not match checkpoint")


def test_required_anchoring_fails_closed(ledger_db, signer, make_gateway):
    import asyncio

    from app.schemas import CompletionRequest
    gateway = make_gateway(ScriptedProvider("openai", "x"), checkpoint_dir=str(signer),
                           checkpoint_max_age_seconds=3600)

    def ask():
        with ledger_db.session() as db:
            return run_gateway(gateway.complete(
                CompletionRequest(prompt=GROUNDED, domain="underwriting"),
                ledger_db.principal(), db))

    ask()  # young events may wait for their checkpoint
    gateway.settings = gateway.settings.model_copy(update={"checkpoint_max_age_seconds": 0.0001})
    with pytest.raises(checkpoints.CheckpointStale):
        ask()
    vg.sign(signer, ACME, export(ledger_db))
    ask()  # everything anchored
    gateway.settings = gateway.settings.model_copy(update={"checkpoint_max_age_seconds": 3600})
    rebuild_chain(ledger_db, forge_requester)
    with pytest.raises(checkpoints.CheckpointStale, match="does not match"):
        ask()
