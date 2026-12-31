"""Policy-as-code loading + resolution."""
import pytest

from app.config import get_settings
from app.governance.policy import PolicyError, load_policies
from app.schemas import DomainPolicy


def _registry():
    return load_policies(get_settings())


def test_ships_domain_policies():
    reg = _registry()
    assert {"default", "underwriting", "logistics"} <= {p.domain for p in reg.all()}


def test_unknown_domain_falls_back_to_default():
    reg = _registry()
    assert reg.resolve("does-not-exist").domain == "default"
    assert reg.resolve(None).domain == "default"


def test_underwriting_is_stricter_than_default():
    reg = _registry()
    default = reg.resolve(None)
    uw = reg.resolve("underwriting")
    assert uw.min_faithfulness > default.min_faithfulness
    assert uw.require_citations is True
    assert "guaranteed approval" in uw.banned_claims


def test_default_first_in_listing():
    assert _registry().all()[0].domain == "default"


@pytest.mark.parametrize("text", [
    "domain: x\nmin_faithfulness: .nan",       # v1.2.1: NaN disabled the check
    "domain: x\nmin_faithfulness: .inf",
    "domain: x\nmin_policy_score: -5",
    "domain: x\nmin_citation_coverage: 1.01",
    "domain: x\nmin_faithfullness: 0.95",      # v1.2.1: typo ignored, default used
    "domain: x\nbanned_claims: ['']",          # would match every answer
    "min_faithfulness: 0.5",                   # v1.2.1: replaced the default policy
    "- a list",
    "",
])
def test_invalid_policy_file_stops_startup(tmp_path, text):
    (tmp_path / "x.yaml").write_text(text)
    with pytest.raises(PolicyError, match="x.yaml"):
        load_policies(get_settings(), tmp_path)


def test_duplicate_domain_stops_startup(tmp_path):
    for name in ("a", "b"):
        (tmp_path / f"{name}.yaml").write_text("domain: x")
    with pytest.raises(PolicyError, match="duplicate"):
        load_policies(get_settings(), tmp_path)


def test_version_follows_content():
    a, b = DomainPolicy(domain="x"), DomainPolicy(domain="x")
    assert a.version == b.version
    assert a.version != DomainPolicy(domain="x", banned_claims=["y"]).version
    assert a.version != DomainPolicy(domain="x", min_faithfulness=0.61).version
