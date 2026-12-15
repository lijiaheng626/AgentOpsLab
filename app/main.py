from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from app.api import (
    AppContainer,
    approvals_router,
    auth_router,
    incidents_router,
    knowledge_router,
    ops_router,
)
from app.core.config import Settings, load_settings
from app.core.exceptions import AppError
from app.core.logging import configure_logging, request_id_var, tenant_id_var, trace_id_var, user_id_var
from app.core.metrics import metrics


STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(custom_settings: Optional[Settings] = None) -> FastAPI:
    configure_logging()
    cfg = custom_settings or load_settings()
    container = AppContainer.build(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await container.startup()
        try:
            yield
        finally:
            await container.shutdown()

    application = FastAPI(
        title="AgentOpsLab",
        version=cfg.version,
        description="Distributed AIOps Diagnostic ReAct Agent Platform (FastAPI + Dual SQLite/PostgreSQL & InMemory/Redis).",
        lifespan=lifespan,
    )
    application.state.container = container

    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(cfg.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.middleware("http")
    async def observability_and_rate_limit(request: Request, call_next):
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        tr_id = request.headers.get("X-Trace-ID") or req_id
        request.state.request_id = req_id
        request.state.trace_id = tr_id

        r_tok = request_id_var.set(req_id)
        t_tok = trace_id_var.set(tr_id)
        ten_tok = tenant_id_var.set("-")
        usr_tok = user_id_var.set("-")

        try:
            rl_headers = {}
            if request.url.path.startswith("/api/"):
                client_ip = request.client.host if request.client else "unknown"
                rl_key = f"{client_ip}:{request.url.path.split('/')[3] if len(request.url.path.split('/')) > 3 else 'api'}"
                allowed, remaining, retry_after = await container.rate_limiter.allow(rl_key, cfg.rate_limit_rpm)
                rl_headers["X-RateLimit-Limit"] = str(cfg.rate_limit_rpm)
                rl_headers["X-RateLimit-Remaining"] = str(remaining)
                if not allowed:
                    metrics.inc("agentops_http_requests_total", method=request.method, status="429")
                    return JSONResponse(
                        status_code=429,
                        headers={"Retry-After": str(retry_after), "X-Request-ID": req_id, "X-Trace-ID": tr_id, **rl_headers},
                        content={"error": {"code": "rate_limit_exceeded", "message": "Too many requests"}, "trace_id": tr_id},
                    )

            response = await call_next(request)
            response.headers["X-Request-ID"] = req_id
            response.headers["X-Trace-ID"] = tr_id
            for k, v in rl_headers.items():
                response.headers[k] = v
            metrics.inc("agentops_http_requests_total", method=request.method, status=str(response.status_code))
            return response
        finally:
            request_id_var.reset(r_tok)
            trace_id_var.reset(t_tok)
            tenant_id_var.reset(ten_tok)
            user_id_var.reset(usr_tok)

    @application.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        tr_id = getattr(request.state, "trace_id", trace_id_var.get())
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message, "detail": exc.detail}, "trace_id": tr_id},
        )

    @application.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    application.include_router(ops_router)
    application.include_router(auth_router)
    application.include_router(incidents_router)
    application.include_router(approvals_router)
    application.include_router(knowledge_router)
    return application


app = create_app()
