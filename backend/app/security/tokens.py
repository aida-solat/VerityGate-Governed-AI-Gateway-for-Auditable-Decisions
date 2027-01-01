"""Bearer token verification.

Accepts only asymmetric signatures from one configured issuer, for this API's
audience, with keys from a configured source. `alg`, `jku`, `x5u` and embedded
keys in the token header are never trusted to choose a key or its location.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

import jwt

from ..config import ASYMMETRIC_ALGORITHMS, Settings
from .access import Identity

MAX_TOKEN_LENGTH = 8192


class InvalidToken(Exception):
    """The token is unusable. The reason is logged, not returned."""


class KeySource(Protocol):
    def key(self, kid: str) -> jwt.PyJWK: ...


class StaticKeys:
    """Keys from a JWKS document supplied by the operator or the demo issuer."""

    def __init__(self, jwks: dict) -> None:
        self._keys = {k.key_id: k for k in jwt.PyJWKSet.from_dict(jwks).keys}

    def key(self, kid: str) -> jwt.PyJWK:
        try:
            return self._keys[kid]
        except KeyError:
            raise InvalidToken("unknown key id") from None


class RemoteKeys:
    """Keys from the issuer's JWKS endpoint, cached. The URL is configuration."""

    def __init__(self, url: str) -> None:
        self._client = jwt.PyJWKClient(url, cache_keys=True, lifespan=300, timeout=5)

    def key(self, kid: str) -> jwt.PyJWK:
        try:
            return self._client.get_signing_key(kid)
        except jwt.PyJWKClientError as exc:
            raise InvalidToken("signing key unavailable") from exc


class TokenVerifier:
    def __init__(self, issuer: str, audience: str, algorithms: list[str],
                 keys: KeySource) -> None:
        if not issuer or not audience or not algorithms:
            raise ValueError("issuer, audience and algorithms are required")
        if set(algorithms) - ASYMMETRIC_ALGORITHMS:
            raise ValueError("only asymmetric algorithms are allowed")
        self.issuer = issuer
        self.audience = audience
        self.algorithms = algorithms
        self.keys = keys

    def verify(self, token: str) -> Identity:
        if len(token) > MAX_TOKEN_LENGTH:
            raise InvalidToken("token too long")
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("alg") not in self.algorithms or not isinstance(kid, str):
                raise InvalidToken("algorithm or key id not accepted")
            # Passing the PyJWK also makes PyJWT refuse an `alg` that does not
            # belong to this key's type.
            claims = jwt.decode(
                token, self.keys.key(kid), algorithms=self.algorithms,
                audience=self.audience, issuer=self.issuer, leeway=30,
                options={"require": ["exp", "iat", "iss", "aud", "sub"], "strict_aud": True},
            )
        except jwt.PyJWTError as exc:
            raise InvalidToken(type(exc).__name__) from exc
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
            raise InvalidToken("bad subject")
        return Identity(issuer=self.issuer, subject=subject)


def build_verifier(settings: Settings) -> TokenVerifier:
    keys: KeySource
    if settings.auth_jwks_file:
        keys = StaticKeys(json.loads(Path(settings.auth_jwks_file).read_text()))
    else:
        keys = RemoteKeys(settings.auth_jwks_url)
    return TokenVerifier(settings.auth_issuer, settings.auth_audience,
                         settings.algorithms, keys)
