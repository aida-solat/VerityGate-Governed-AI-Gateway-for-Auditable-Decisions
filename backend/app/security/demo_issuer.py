"""Token issuer for the offline demo. Never available in the shared profile.

The signing key is generated in memory at startup and is gone when the process
stops, so there is no demo key or token to leak. Anyone who can reach a demo
API can become any synthetic user: that is its purpose, and why it must only
hold synthetic data.
"""
from __future__ import annotations

import time
import uuid

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from .access import Identity

ISSUER = "urn:veritygate:demo-issuer"
TOKEN_SECONDS = 900


class DemoIssuer:
    def __init__(self, audience: str) -> None:
        self._key = ec.generate_private_key(ec.SECP256R1())
        self._kid = uuid.uuid4().hex
        self._audience = audience

    def jwks(self) -> dict:
        public = jwt.algorithms.ECAlgorithm.to_jwk(self._key.public_key(), as_dict=True)
        return {"keys": [{**public, "kid": self._kid, "use": "sig", "alg": "ES256"}]}

    def token(self, subject: str, **claims) -> str:
        now = int(time.time())
        return jwt.encode(
            {"iss": ISSUER, "aud": self._audience, "sub": subject, "iat": now, "nbf": now,
             "exp": now + TOKEN_SECONDS, "jti": uuid.uuid4().hex, **claims},
            self._key, algorithm="ES256", headers={"kid": self._kid},
        )

    def identity(self, subject: str) -> Identity:
        return Identity(ISSUER, subject)
