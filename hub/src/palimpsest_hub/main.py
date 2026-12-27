from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException

from palimpsest_hub.api.base_migrations import router as base_migration_router
from palimpsest_hub.api.builds import router as build_router
from palimpsest_hub.api.catalog import router as catalog_router
from palimpsest_hub.api.git_links import router as git_router
from palimpsest_hub.api.hub import configure_blocking_operations
from palimpsest_hub.api.hub import router as hub_router
from palimpsest_hub.api.image_admin import router as image_admin_router
from palimpsest_hub.api.image_jobs import router as image_job_router
from palimpsest_hub.api.image_keys import router as image_key_router
from palimpsest_hub.api.instances import router as instance_router
from palimpsest_hub.api.layer_compositions import router as layer_composition_router
from palimpsest_hub.api.native_instances import router as native_instance_router
from palimpsest_hub.api.packages import router as package_router
from palimpsest_hub.api.policy import router as policy_router
from palimpsest_hub.api.published_images import router as published_image_router
from palimpsest_hub.cache import close_redis, get_redis
from palimpsest_hub.config import get_settings
from palimpsest_hub.database import close_db, get_session_factory, init_db
from palimpsest_hub.logging import configure_logging, failure_fields
from palimpsest_hub.rate_limit import limiter
from palimpsest_hub.services.hub_store import get_blob_store
from palimpsest_hub.services.worker_leases import MutexBusy

logger = logging.getLogger(__name__)
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_READINESS_TIMEOUT_SECONDS = 2.0
# Retain timed-out work: cancelling an await cannot stop a filesystem syscall.
# Repeated probes must not queue more threads or SQL/Redis checkouts behind it.
_readiness_tasks: dict[str, asyncio.Task[bool]] = {}
# One line per stuck probe, not one per request that waits on it.
_readiness_timeouts_logged: dict[str, asyncio.Task[bool]] = {}


class VersionLink(BaseModel):
    href: str
    rel: str = "self"


class VersionDocument(BaseModel):
    id: str = "v1.0"
    status: str = "CURRENT"
    updated: str = "2026-08-01T00:00:00Z"
    links: list[VersionLink]


class RootDiscoveryResponse(BaseModel):
    versions: list[VersionDocument]


class VersionDiscoveryResponse(BaseModel):
    version: VersionDocument


class HealthResponse(BaseModel):
    status: str = "ok"


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, Literal["ok", "error", "timeout"]]
    # Present only when enabled, so the build-worker scaler can ask every replica.
    build_capacity_scheduling: Literal[True] | None = None


@asynccontextmanager
async def lifespan(application: FastAPI):
    configure_logging()
    settings = get_settings()
    application.state.build_capacity_scheduling = settings.palimpsest_hub_build_capacity_scheduling
    configure_blocking_operations(settings.palimpsest_hub_max_blocking_operations)
    init_db(
        settings.database_url,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        connect_timeout=settings.database_connect_timeout,
        read_timeout=settings.database_read_timeout,
        pool_timeout=settings.database_pool_timeout,
        unhealthy_seconds=settings.database_unhealthy_seconds,
    )
    try:
        yield
    finally:
        tasks = tuple(_readiness_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        _readiness_tasks.clear()
        _readiness_timeouts_logged.clear()
        await close_redis()
        await close_db()


app = FastAPI(title="Palimpsest Hub", version="1.0.0", lifespan=lifespan)
app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)
app.include_router(hub_router, prefix="/v1", tags=["hub"])
app.include_router(build_router, prefix="/v1", tags=["builds"])
app.include_router(package_router, prefix="/v1", tags=["packages"])
app.include_router(policy_router, prefix="/v1")
app.include_router(catalog_router, prefix="/v1")
app.include_router(image_job_router, prefix="/v1", tags=["image-jobs"])
app.include_router(git_router, prefix="/v1", tags=["git"])
app.include_router(instance_router, prefix="/v1", tags=["instances"])
app.include_router(published_image_router, prefix="/v1", tags=["published-images"])
app.include_router(base_migration_router, prefix="/v1", tags=["base-migrations"])
app.include_router(layer_composition_router, prefix="/v1", tags=["layer-compositions"])
app.include_router(native_instance_router, prefix="/v1", tags=["native-instances"])
app.include_router(image_admin_router, prefix="/v1", tags=["image-quota"])
app.include_router(image_key_router, prefix="/v1", tags=["image-keys"])


def _package_path(request: Request) -> bool:
    path = request.scope.get("path", "")
    return path in {"/v1/auth/me", "/v1/policy/capabilities", "/v1/projects"} or path.startswith("/v1/projects/")


def _execution_path(request: Request) -> bool:
    path = request.scope.get("path", "")
    roots = (
        "/v1/build-contexts",
        "/v1/registry-imports",
        "/v1/dockerfile-builds",
        "/v1/git-builds",
        "/v1/git-repositories",
        "/v1/git-credentials",
        "/v1/image-jobs",
        "/v1/image-worker",
        "/v1/instances",
        "/v1/instance-bootstrap",
        "/v1/published-images",
        "/v1/base-migrations",
        "/v1/layer-nodes",
        "/v1/native-instances",
        "/v1/admin/image-quota",
    )
    return any(path == root or path.startswith(root + "/") for root in roots)


def _package_error(
    status: int, code: str, message: str, headers=None, *, request_id: str | None = None
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "request_id": request_id or uuid4().hex}},
        status_code=status,
        headers={**(headers or {}), "Cache-Control": "no-store"},
    )


@app.exception_handler(StarletteHTTPException)
async def handle_http_error(request: Request, exc: StarletteHTTPException):
    if not _package_path(request):
        return await http_exception_handler(request, exc)
    fallback = {
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        412: "TAG_CONFLICT",
        413: "LIMIT_EXCEEDED",
        422: "INVALID_REQUEST",
        429: "RATE_LIMITED",
        503: "IDENTITY_UNAVAILABLE",
    }
    detail = exc.detail
    if isinstance(detail, dict):
        code = detail.get("code", fallback.get(exc.status_code, "REQUEST_FAILED"))
        message = detail.get("message", "Package request failed")
    else:
        code, message = fallback.get(exc.status_code, "REQUEST_FAILED"), str(detail)
    return _package_error(exc.status_code, code, message, exc.headers, request_id=request.state.request_id)


@app.exception_handler(MutexBusy)
async def handle_mutex_busy(request: Request, exc: MutexBusy):
    return await handle_http_error(
        request,
        HTTPException(503, "Resource is busy with another operation; retry shortly", headers={"Retry-After": "1"}),
    )


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError):
    if _execution_path(request):
        # Dockerfile/context/runtime inputs may contain secrets; never echo them.
        return JSONResponse(
            {"detail": "Invalid execution request"},
            status_code=422,
            headers={"Cache-Control": "no-store", "X-Request-Id": request.state.request_id},
        )
    if not _package_path(request):
        return await request_validation_exception_handler(request, exc)
    # Validation inputs can contain credentials/provenance; never echo them.
    return _package_error(
        422, "INVALID_REQUEST", "Package request validation failed", request_id=request.state.request_id
    )


@app.exception_handler(RateLimitExceeded)
async def handle_rate_limit(request: Request, exc: RateLimitExceeded):
    response = _rate_limit_exceeded_handler(request, exc)
    if not _package_path(request):
        return response
    headers = {
        key: value for key, value in response.headers.items() if key.lower() not in {"content-type", "content-length"}
    }
    return _package_error(
        429, "RATE_LIMITED", "Package request rate limit exceeded", headers, request_id=request.state.request_id
    )


@app.middleware("http")
async def log_request(request: Request, call_next):
    request.state.request_id = uuid4().hex
    start = perf_counter()
    method = request.method if request.method in _METHODS else "OTHER"
    try:
        response = await call_next(request)
    except Exception as exc:
        # Never expose exception text or traceback (SQL binds, paths or remote
        # credentials). Legacy routes keep plain text; package routes get an envelope.
        logger.error(
            "hub request failed method=%s route=%s request_id=%s %s",
            method,
            getattr(request.scope.get("route"), "path", "<unmatched>"),
            request.state.request_id,
            failure_fields(exc),
        )
        response = (
            _package_error(500, "INTERNAL_ERROR", "Package request failed", request_id=request.state.request_id)
            if _package_path(request)
            else PlainTextResponse("Internal Server Error", status_code=500)
        )
    if request.scope.get("path") == "/v1/me" or _execution_path(request):
        response.headers["Cache-Control"] = "no-store"
    if _package_path(request):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Request-Id"] = request.state.request_id
    route = request.scope.get("route")
    template = getattr(route, "path", "<unmatched>")
    logger.info(
        "hub request method=%s route=%s status=%d duration_ms=%.1f",
        method,
        template,
        response.status_code,
        (perf_counter() - start) * 1000,
    )
    if logger.isEnabledFor(logging.DEBUG):
        query = request.scope.get("query_string", b"")
        logger.debug("hub request query_present=%s query_bytes_bounded=%d", bool(query), min(len(query), 4096))
    return response


_APP_FILES = Path(__file__).parent / "static"
_APP_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


@app.get("/app", include_in_schema=False)
async def hub_console() -> FileResponse:
    return FileResponse(_APP_FILES / "hub.html", media_type="text/html", headers=_APP_HEADERS)


@app.get("/app/{asset}", include_in_schema=False)
async def hub_console_asset(asset: str) -> FileResponse:
    if asset not in {
        "hub.css",
        "hub.js",
        "hub-packages.js",
        "hub-playbooks.js",
        "hub-image-jobs.js",
        "hub-base-migrations.js",
        "hub-layer-compositions.js",
    }:
        raise HTTPException(status_code=404)
    return FileResponse(_APP_FILES / asset, headers=_APP_HEADERS)


def _version_document(request: Request) -> VersionDocument:
    base_url = str(request.base_url).rstrip("/")
    return VersionDocument(
        id="v1.0",
        status="CURRENT",
        updated="2026-08-01T00:00:00Z",
        links=[VersionLink(href=f"{base_url}/v1/", rel="self")],
    )


@app.get("/", response_model=RootDiscoveryResponse, operation_id="get_root_discovery")
async def root_discovery(request: Request) -> RootDiscoveryResponse:
    return RootDiscoveryResponse(versions=[_version_document(request)])


@app.get("/v1/", response_model=VersionDiscoveryResponse, operation_id="get_version_discovery")
async def version_discovery(request: Request) -> VersionDiscoveryResponse:
    return VersionDiscoveryResponse(version=_version_document(request))


@app.get("/v1/health", response_model=HealthResponse, operation_id="get_v1_health")
async def health_v1() -> HealthResponse:
    return HealthResponse(status="ok")


@app.get("/health", response_model=HealthResponse, include_in_schema=False)
async def health() -> HealthResponse:
    return HealthResponse(status="ok")


async def _check_database() -> None:
    factory = get_session_factory()
    if factory is None:
        raise RuntimeError("database is not initialized")
    async with factory() as session:
        if (await session.execute(text("SELECT 1"))).scalar_one() != 1:
            raise RuntimeError("database probe failed")


async def _check_redis() -> None:
    client = await get_redis()
    if await client.ping() is not True:
        raise RuntimeError("Redis probe failed")


def _check_blob_store_access() -> None:
    store = get_blob_store()
    # Subdirectories are created lazily by the store. Check existing ones, but
    # never create a missing root (which could hide a missing volume mount).
    for directory in (
        store.root,
        store.blobs_dir.parent,
        store.blobs_dir,
        store.uploads_dir,
        store.exports_dir,
        store.locks_dir,
    ):
        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except FileNotFoundError:
            if directory == store.root or os.path.lexists(directory):
                raise
            continue
        try:
            if not os.access(directory, os.R_OK | os.W_OK | os.X_OK, effective_ids=True):
                raise PermissionError("blob store access denied")
        finally:
            os.close(fd)


async def _check_blob_store() -> None:
    await asyncio.to_thread(_check_blob_store_access)


async def _readiness_check(name: str, probe: Callable[[], Awaitable[None]]) -> bool:
    try:
        await probe()
    except Exception as exc:
        # This endpoint is unauthenticated: no paths, URLs, credentials, SQL or
        # remote exception messages belong in its response or logs.
        logger.warning("readiness probe failed check=%s %s", name, failure_fields(exc))
        return False
    return True


@app.get(
    "/v1/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
    operation_id="get_v1_ready",
)
async def ready_v1() -> JSONResponse:
    tasks = {}
    for name, probe in (
        ("database", _check_database),
        ("redis", _check_redis),
        ("blob_store", _check_blob_store),
    ):
        task = _readiness_tasks.get(name)
        if task is None or task.done():
            task = asyncio.create_task(_readiness_check(name, probe))
            _readiness_tasks[name] = task
        tasks[name] = task
    # Unlike wait_for, wait returns at the deadline without waiting for driver
    # cancellation/rollback or a blocked filesystem thread to finish.
    done, _ = await asyncio.wait(tasks.values(), timeout=_READINESS_TIMEOUT_SECONDS)
    checks = {
        name: "timeout" if task not in done else "ok" if not task.cancelled() and task.result() else "error"
        for name, task in tasks.items()
    }
    for name, task in tasks.items():
        if checks[name] == "timeout" and _readiness_timeouts_logged.get(name) is not task:
            _readiness_timeouts_logged[name] = task
            logger.warning("readiness probe timed out check=%s timeout_seconds=%.1f", name, _READINESS_TIMEOUT_SECONDS)
    ready = all(value == "ok" for value in checks.values())
    body = ReadinessResponse(
        status="ready" if ready else "not_ready",
        checks=checks,
        build_capacity_scheduling=getattr(app.state, "build_capacity_scheduling", False) or None,
    )
    return JSONResponse(
        body.model_dump(exclude_none=True), status_code=200 if ready else 503, headers={"Cache-Control": "no-store"}
    )


def run() -> None:
    configure_logging()
    uvicorn.run("palimpsest_hub.main:app", host="0.0.0.0", port=8020, proxy_headers=True, access_log=False)
