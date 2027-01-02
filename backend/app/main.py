import hmac
import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.exc import DataError, SQLAlchemyError

from . import __version__, demo_data, migrate
from .api import admin, complete, ledger, policies, review, session
from .api.deps import demo_issuer, settings, store
from .body_limit import BodyLimit
from .db import LedgerUnavailable, SessionLocal, engine
from .governance.checkpoints import CheckpointStale
from .governance.ledger import ContentErased, ReleaseBlocked
from .governance.policy import PolicyConflict
from .idempotency import IdempotencyConflict
from .limits.admission import Overloaded
from .providers.errors import ProviderSelectionError
from .rag.base import RetrievalUnavailable
from .security.demo_issuer import ISSUER
from .security.directory import AccessDenied
from .service import CompletionFailed, receipt_for
from .telemetry import setup_telemetry

logger = logging.getLogger(__name__)


def prepare_database() -> None:
    """Demo databases are created on the spot. Anywhere else an operator has to
    migrate first, and the API refuses to serve without its guarantees."""
    if settings.deployment_profile == "demo" and engine.dialect.name == "sqlite":
        migrate.upgrade(engine)
        with SessionLocal() as db:
            demo_data.seed(db, store, ISSUER if demo_issuer else settings.auth_issuer)
        return
    if not migrate.schema_is_current(engine):
        raise RuntimeError("database schema is not current; run `python -m app.migrate`")
    migrate.check_runtime_security(engine)


@asynccontextmanager
async def lifespan(application: FastAPI):
    prepare_database()
    store.ready()
    yield


public_docs = settings.deployment_profile != "shared"
app = FastAPI(
    title=settings.app_name,
    version=__version__,
    summary="Governed AI Gateway for Auditable Decisions",
    lifespan=lifespan,
    docs_url="/docs" if public_docs else None,
    redoc_url=None,
    openapi_url="/openapi.json" if public_docs else None,
)

app.add_middleware(BodyLimit, default=64 * 1024, overrides={"/evidence/": 1024 * 1024})
if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-VerityGate-Tenant",
                       "Idempotency-Key"],
        expose_headers=["Retry-After", "Idempotency-Replayed"],
    )

for module in (session, complete, review, ledger, policies, admin):
    app.include_router(module.router)
if demo_issuer:
    app.include_router(session.demo_router)


def _error(status: int, error: str, message: str, headers: dict | None = None,
           **extra) -> JSONResponse:
    return JSONResponse(status_code=status, headers=headers,
                        content={"detail": {"error": error, "message": message, **extra}})


@app.exception_handler(RequestValidationError)
async def invalid_input(_: Request, exc: RequestValidationError) -> Response:
    """FastAPI's list format without the refused values. Echoing them fails if
    they are what JSON or UTF-8 cannot express, such as NaN or half an emoji."""
    problems = [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]
    return Response(json.dumps({"detail": problems}), status_code=422,
                    media_type="application/json")


@app.exception_handler(DataError)
async def unusable_value(_: Request, exc: DataError) -> JSONResponse:
    logger.info("refused a value the database cannot store: %s", type(exc.orig).__name__)
    return _error(422, "invalid_value", "A value cannot be stored. Nothing was done.")


@app.exception_handler(AccessDenied)
async def access_denied(_: Request, exc: AccessDenied) -> JSONResponse:
    if exc.reason in ("tenant_required", "domain_required"):
        field = "X-VerityGate-Tenant header" if exc.reason == "tenant_required" else "domain"
        return _error(400, exc.reason, f"Choose one: set the {field}.")
    return _error(403, exc.reason, "You do not have access to this.")


@app.exception_handler(ProviderSelectionError)
async def provider_selection_error(_: Request, exc: ProviderSelectionError) -> JSONResponse:
    return _error(422, "provider_selection", str(exc))


@app.exception_handler(Overloaded)
async def overloaded(_: Request, exc: Overloaded) -> JSONResponse:
    return _error(exc.status, exc.reason, "Too many requests. Try again later.",
                  headers={"Retry-After": str(exc.retry_after)})


CLAIM_LOST = ("Another request with this key took over, because this one ran too long. "
              "Nothing was released. Retry with the same key to get the other result.")


@app.exception_handler(IdempotencyConflict)
async def idempotency_conflict(_: Request, exc: IdempotencyConflict) -> JSONResponse:
    return _error(409, f"idempotency_{exc.reason}", {
        "key_reused": "This key was used for a different request or under other access rights.",
        "in_progress": "The first request with this key is still running.",
        "evidence_changed": "The evidence of this decision changed. Ask again with a new key.",
        "policy_changed": "The rules for this decision changed. Ask again with a new key.",
        "claim_lost": CLAIM_LOST,
    }[exc.reason])


@app.exception_handler(ContentErased)
async def content_erased(_: Request, exc: ContentErased) -> JSONResponse:
    # Gone, not a conflict: no retry will ever bring the text back.
    return _error(410, "content_erased",
                  "The text of this decision was erased. Its record remains. Nothing was asked "
                  "again. Use a new key to ask again.", request_id=exc.decision_id)


@app.exception_handler(PolicyConflict)
async def policy_conflict(_: Request, exc: PolicyConflict) -> JSONResponse:
    return _error(422, "policy_conflict", f"Nothing was released: {exc}.")


@app.exception_handler(CompletionFailed)
async def completion_failed(_: Request, exc: CompletionFailed) -> JSONResponse:
    return _error(exc.http_status, exc.error, "No answer was produced. Nothing was released.",
                  kind=exc.kind, request_id=exc.request_id, attempts=exc.attempts,
                  receipt=exc.receipt.model_dump())


@app.exception_handler(ReleaseBlocked)
async def release_blocked(_: Request, exc: ReleaseBlocked) -> JSONResponse:
    status = 403 if exc.reason == "authorization_changed" else 409
    message = (CLAIM_LOST if exc.reason == "idempotency_claim_lost" else
               "Access or evidence changed while the answer was prepared. Nothing was released.")
    return _error(status, exc.reason, message,
                  request_id=exc.event.decision_id, receipt=receipt_for(exc.event).model_dump())


@app.exception_handler(RetrievalUnavailable)
async def retrieval_unavailable(_: Request, exc: RetrievalUnavailable) -> JSONResponse:
    return _error(503, "retrieval_unavailable", "Evidence cannot be searched right now.")


@app.exception_handler(CheckpointStale)
async def checkpoint_stale(_: Request, exc: CheckpointStale) -> JSONResponse:
    logger.error("completions stopped: %s", exc)
    return _error(503, "checkpoint_stale",
                  "The ledger has not been anchored as required, so nothing is released.")


@app.exception_handler(LedgerUnavailable)
async def ledger_unavailable(_: Request, exc: LedgerUnavailable) -> JSONResponse:
    return _error(503, "ledger_unavailable",
                  "The action could not be recorded, so it was not performed.")


@app.exception_handler(SQLAlchemyError)
async def database_unavailable(_: Request, exc: SQLAlchemyError) -> JSONResponse:
    # Membership is read from the database, so without it nobody is authorized.
    # Driver messages can contain SQL and values: log the type only.
    logger.error("database error: %s", type(exc).__name__)
    return _error(503, "database_unavailable", "The database does not answer. Nothing was done.")


@app.get("/health", tags=["meta"])
def health() -> dict:
    """Liveness: the process answers. Says nothing about dependencies."""
    return {"status": "ok"}


@app.get("/ready", tags=["meta"])
def ready() -> dict:
    """Readiness: database reachable at the current schema, retrieval usable."""
    try:
        if not migrate.schema_is_current(engine):
            raise RuntimeError("schema")
        store.ready()
    except Exception:
        logger.warning("not ready", exc_info=True)
        raise HTTPException(status_code=503, detail="not ready") from None
    return {"status": "ready"}


@app.get("/metrics", tags=["meta"], include_in_schema=False)
def metrics(request: Request) -> Response:
    """For the metrics collector only. Absent unless METRICS_TOKEN is set."""
    expected = f"Bearer {settings.metrics_token}"
    given = request.headers.get("authorization", "")
    if not settings.metrics_token or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(status_code=404)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Middleware instrumentation must be installed before the ASGI app starts.
setup_telemetry(app=app, engine=engine)
