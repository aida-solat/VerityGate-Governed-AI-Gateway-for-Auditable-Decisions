"""Shared singletons and the authorization dependency every route goes through."""
import logging
from collections.abc import Generator
from dataclasses import dataclass
from typing import Callable

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from ..cache_redis import create_cache
from ..config import get_settings
from ..db import SessionLocal, bind_identity, bind_tenant
from ..governance.policy import load_policies
from ..limits import create_limits
from ..providers.router import ProviderRouter
from ..providers.runner import Runner
from ..rag import create_store
from ..security import directory
from ..security.access import Identity, Permission, Principal
from ..security.demo_issuer import ISSUER, DemoIssuer
from ..security.tokens import InvalidToken, StaticKeys, TokenVerifier, build_verifier
from ..service import Gateway

logger = logging.getLogger(__name__)

settings = get_settings()
demo_issuer = DemoIssuer(settings.auth_audience) if settings.uses_demo_issuer else None
verifier = (
    TokenVerifier(ISSUER, settings.auth_audience, ["ES256"], StaticKeys(demo_issuer.jwks()))
    if demo_issuer else build_verifier(settings)
)
store = create_store(settings)
policies = load_policies(settings)
breaker, rates, admission = create_limits(settings)
gateway = Gateway(settings, ProviderRouter(settings), store, create_cache(settings), policies,
                  Runner(settings, breaker), rates, admission)


@dataclass(frozen=True)
class RequestContext:
    """Who is asking, and a database session bound to their tenant."""
    principal: Principal
    db: Session


def get_gateway() -> Gateway:
    return gateway


def get_session() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_identity(request: Request) -> Identity:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    try:
        if scheme.lower() != "bearer" or not token:
            raise InvalidToken("no bearer token")
        return verifier.verify(token.strip())
    except InvalidToken as exc:
        logger.info("authentication refused: %s", exc)
        raise HTTPException(status_code=401, detail="authentication required",
                            headers={"WWW-Authenticate": "Bearer"}) from None


def authorize(permission: Permission) -> Callable[..., RequestContext]:
    """Dependency: verified token, active membership, and `permission` in the
    selected tenant. The header only selects among the caller's memberships."""

    def dependency(
        identity: Identity = Depends(get_identity),
        db: Session = Depends(get_session),
        tenant: str | None = Header(None, alias="X-VerityGate-Tenant", max_length=64),
    ) -> RequestContext:
        bind_identity(db, identity.issuer, identity.subject)
        principal = directory.resolve(db, identity, tenant)
        if permission not in principal.permissions:
            raise directory.AccessDenied("permission_denied")
        bind_tenant(db, principal.tenant_id)
        return RequestContext(principal, db)

    dependency.permission = permission  # type: ignore[attr-defined]  # read by tests
    return dependency
