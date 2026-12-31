from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from . import __version__
from .api import complete, ledger, policies, review
from .api.deps import _router, _store
from .config import get_settings
from .db import LedgerUnavailable, engine, init_db
from .providers.errors import ProviderSelectionError
from .service import CompletionFailed
from .telemetry import setup_telemetry

settings = get_settings()


@asynccontextmanager
async def lifespan(application: FastAPI):
    init_db()
    yield


app = FastAPI(
    title=settings.app_name,
    version=__version__,
    summary="Governed AI Gateway for Auditable Decisions",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(complete.router)
app.include_router(ledger.router)
app.include_router(review.router)
app.include_router(policies.router)


@app.exception_handler(ProviderSelectionError)
async def provider_selection_error(_: Request, exc: ProviderSelectionError) -> JSONResponse:
    return JSONResponse(status_code=422, content={
        "detail": {"error": "provider_selection", "message": str(exc)}
    })


@app.exception_handler(CompletionFailed)
async def completion_failed(_: Request, exc: CompletionFailed) -> JSONResponse:
    return JSONResponse(status_code=exc.failure.http_status, content={"detail": {
        "error": "provider_failure",
        "kind": exc.failure.kind.value,
        "message": "No provider returned an answer. Nothing was released.",
        "request_id": exc.request_id,
        "ledger_event_hash": exc.event_hash,
        "attempts": [a.as_dict() for a in exc.failure.attempts],
    }})


@app.exception_handler(LedgerUnavailable)
async def ledger_unavailable(_: Request, exc: LedgerUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": {
        "error": "ledger_unavailable",
        "message": "The decision could not be recorded, so it was not released.",
    }})


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "name": settings.app_name,
        "version": __version__,
        "tagline": "Route models. Verify evidence. Govern decisions.",
        "provider_mode": _router.mode,
        "providers": list(_router.providers.keys()),
        "routing_strategy": settings.routing_strategy,
        "evidence_docs": len(_store),
    }


@app.get("/health", tags=["meta"])
def health() -> dict:
    return {"status": "ok"}


@app.get("/metrics", tags=["meta"])
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Middleware instrumentation must be installed before the ASGI app starts.
setup_telemetry(app=app, engine=engine)
