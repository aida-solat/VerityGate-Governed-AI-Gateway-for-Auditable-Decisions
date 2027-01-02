"""Only verified tokens identify a caller, and every route declares its permission."""
import base64
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.routing import iter_route_contexts

from app.api.deps import demo_issuer, verifier
from app.main import app
from app.security.access import ROLE_PERMISSIONS, Permission, Role
from app.security.demo_issuer import ISSUER
from app.security.tokens import InvalidToken, StaticKeys, TokenVerifier

AUD = "veritygate-api"
KEY = demo_issuer._key
KID = demo_issuer._kid


def token(key=KEY, alg="ES256", headers=None, drop=(), **claims):
    now = int(time.time())
    body = {"iss": ISSUER, "aud": AUD, "sub": "olivia", "iat": now, "nbf": now,
            "exp": now + 300, **claims}
    return jwt.encode({k: v for k, v in body.items() if k not in drop}, key, algorithm=alg,
                      headers={"kid": KID, **(headers or {})})


def public_pem():
    return KEY.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo)


def unsigned(alg):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
    good = jwt.decode(token(), options={"verify_signature": False})
    return f"{part({'alg': alg, 'kid': KID, 'typ': 'JWT'})}.{part(good)}."


def hmac_with_public_key():
    """Classic algorithm confusion: sign with HS256, using the public key as secret."""
    import hashlib
    import hmac
    head, body, _ = unsigned("HS256").split(".")
    mac = hmac.new(public_pem(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"


past, future = int(time.time()) - 3600, int(time.time()) + 3600
other_key = ec.generate_private_key(ec.SECP256R1())
BAD = {
    "garbage": "not-a-token",
    "expired": token(exp=past),
    "not yet valid": token(nbf=future),
    "issued in the future": token(iat=future),
    "wrong issuer": token(iss="https://evil.example"),
    "wrong audience": token(aud="another-api"),
    "several audiences": token(aud=[AUD, "another-api"]),
    "no expiry": token(drop=["exp"]),
    "no issue time": token(drop=["iat"]),
    "no subject": token(drop=["sub"]),
    "blank subject": token(sub="  "),
    "long subject": token(sub="x" * 256),
    "other key, same id": token(key=other_key),
    "unknown key id": token(headers={"kid": "nope"}),
    "key embedded in header": token(key=other_key, headers={
        "kid": "mine", "jwk": jwt.algorithms.ECAlgorithm.to_jwk(other_key.public_key(), True)}),
    "key url in header": token(key=other_key, headers={"kid": "mine",
                                                       "jku": "https://evil.example/jwks"}),
    "other algorithm": token(key=rsa.generate_private_key(65537, 2048), alg="RS256"),
    "unsigned": unsigned("none"),
    "hmac with public key": hmac_with_public_key(),
    "tampered": token()[:-6] + "AAAAAA",
    "too long": token(pad="x" * 9000),
}


def test_a_good_token_is_accepted():
    identity = verifier.verify(token())
    assert (identity.issuer, identity.subject) == (ISSUER, "olivia")


@pytest.mark.parametrize("name", BAD)
def test_bad_tokens_are_refused(client, name):
    with pytest.raises(InvalidToken):
        verifier.verify(BAD[name])
    r = client.get("/me", headers={"Authorization": f"Bearer {BAD[name]}"})
    assert r.status_code == 401
    assert r.json() == {"detail": "authentication required"}  # does not say why
    assert r.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("header", [None, "", "Basic b2xpdmlhOng=", "Bearer", "Bearer  "])
def test_missing_credentials_are_refused(client, header):
    headers = {} if header is None else {"Authorization": header}
    assert client.get("/me", headers=headers).status_code == 401


def test_claims_cannot_grant_anything(client):
    """Roles and tenants in a validly signed token are ignored."""
    boosted = token(sub="stranger", roles=["admin"], tenant="acme-lending", tenant_id="*")
    headers = {"Authorization": f"Bearer {boosted}"}
    assert client.get("/me", headers=headers).json()["tenants"] == []
    assert client.get("/ledger", headers=headers).status_code == 403
    headers = {"Authorization": f"Bearer {token(roles=['auditor'])}"}
    assert client.get("/ledger", headers=headers).status_code == 403


def test_verifier_refuses_symmetric_algorithms():
    with pytest.raises(ValueError, match="asymmetric"):
        TokenVerifier(ISSUER, AUD, ["ES256", "HS256"], StaticKeys(demo_issuer.jwks()))


# --- Route inventory -------------------------------------------------------

PUBLIC = {("GET", "/health"), ("GET", "/ready"), ("GET", "/metrics"), ("GET", "/demo/people"),
          ("POST", "/demo/token"), ("GET", "/openapi.json"), ("GET", "/docs"),
          ("GET", "/docs/oauth2-redirect")}
IDENTITY_ONLY = {("GET", "/me")}
# The documented permission of every other route.
ROUTES = {
    ("POST", "/ai/complete"): Permission.complete,
    ("GET", "/decisions"): Permission.own_decisions,
    ("GET", "/decisions/{decision_id}"): Permission.own_decisions,
    ("GET", "/review/queue"): Permission.review,
    ("GET", "/review/decided"): Permission.review,
    ("POST", "/review/{decision_id}/open"): Permission.review,
    ("POST", "/review/{decision_id}/note"): Permission.review_notes,
    ("POST", "/review/{decision_id}"): Permission.review,
    ("GET", "/ledger"): Permission.ledger,
    ("GET", "/ledger/verify"): Permission.ledger,
    ("GET", "/ledger/events"): Permission.ledger,
    ("GET", "/ledger/anchoring"): Permission.ledger,
    ("GET", "/ledger/{decision_id}"): Permission.ledger,
    ("GET", "/ledger/{decision_id}/events"): Permission.ledger,
    ("GET", "/policies"): Permission.policies,
    ("GET", "/policies/{domain}"): Permission.policies,
    ("GET", "/members"): Permission.members_manage,
    ("PUT", "/members/{subject}"): Permission.members_manage,
    ("GET", "/evidence"): Permission.evidence_read,
    ("PUT", "/evidence/{doc_id}"): Permission.evidence_manage,
    ("DELETE", "/evidence/{doc_id}"): Permission.evidence_manage,
}


def enforced():
    """What each route's dependencies actually check."""
    def permissions(dependant):
        own = getattr(dependant.call, "permission", None)
        return ([own] if own else []) + [p for d in dependant.dependencies for p in permissions(d)]

    found = {}
    for route in iter_route_contexts(app.routes):
        for method in route.methods - {"HEAD"}:
            # Plain Starlette routes (the API docs) have no dependencies.
            dependant = getattr(route, "dependant", None)
            found[(method, route.path)] = permissions(dependant) if dependant else []
    return found


def test_every_route_is_listed_with_the_permission_it_enforces():
    actual = enforced()
    assert set(actual) == PUBLIC | IDENTITY_ONLY | set(ROUTES)
    for key, permission in ROUTES.items():
        assert actual[key] == [permission], key
    assert all(actual[key] == [] for key in PUBLIC | IDENTITY_ONLY)


def test_the_inventory_notices_an_unprotected_route():
    """Guards the guard: it depends on framework internals."""
    from fastapi import APIRouter
    router = APIRouter(prefix="/temporary")
    router.get("/open")(lambda: {})
    before = len(app.router.routes)
    app.include_router(router)
    try:
        assert enforced()[("GET", "/temporary/open")] == []
    finally:
        del app.router.routes[before:]


BODIES = {"/ai/complete": {"prompt": "x"}, "/review/{decision_id}": {"decision": "reject"},
          "/members/{subject}": {"roles": ["admin"]},
          "/evidence/{doc_id}": {"title": "t", "source": "s", "domain": "default", "text": "x",
                                 "classification": 1}}
HOLDERS = {Role.operator: "olivia", Role.reviewer: "ravi", Role.auditor: "ana", Role.admin: "adam"}


@pytest.mark.parametrize("method,path", list(ROUTES) + list(IDENTITY_ONLY))
def test_every_protected_route_needs_a_token(client, method, path):
    url = path.format(decision_id="x", domain="default", subject="x", doc_id="x")
    assert client.request(method, url, json=BODIES.get(path)).status_code == 401


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize("method,path", list(ROUTES))
def test_role_matrix_over_http(as_user, role, method, path):
    url = path.format(decision_id="missing", domain="default", subject="new-member",
                      doc_id="matrix-doc")
    r = as_user(HOLDERS[role]).request(method, url, json=BODIES.get(path))
    allowed = ROUTES[(method, path)] in ROLE_PERMISSIONS[role]
    assert (r.status_code != 403) is allowed, r.text
    if allowed:
        assert r.status_code in (200, 204, 404)


def test_metrics_need_their_own_token(client, as_user):
    assert client.get("/metrics").status_code == 404
    assert as_user("adam").get("/metrics").status_code == 404
    ok = client.get("/metrics", headers={"Authorization": "Bearer test-metrics-token-0123456789"})
    assert ok.status_code == 200 and "veritygate_requests_total" in ok.text


def test_health_reveals_nothing(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/ready").json() == {"status": "ready"}


def test_demo_tokens_are_for_synthetic_users_only(client):
    assert client.post("/demo/token", json={"subject": "root"}).status_code == 404
    given = client.post("/demo/token", json={"subject": "ana"}).json()
    me = client.get("/me", headers={"Authorization": f"Bearer {given['access_token']}"}).json()
    assert me["subject"] == "ana" and given["expires_in"] <= 900


def test_allowlist_applies_even_to_the_issuers_own_keys():
    """A key set may hold key types this API does not accept."""
    key = rsa.generate_private_key(65537, 2048)
    jwk = {**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), True), "kid": "rsa",
           "alg": "RS256"}
    signed = token(key=key, alg="RS256", headers={"kid": "rsa"})
    assert TokenVerifier(ISSUER, AUD, ["RS256"], StaticKeys({"keys": [jwk]})).verify(signed)
    with pytest.raises(InvalidToken):
        TokenVerifier(ISSUER, AUD, ["ES256"], StaticKeys({"keys": [jwk]})).verify(signed)
