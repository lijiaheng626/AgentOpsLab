from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, PlainTextResponse

from app.api.deps import AppContainer, get_container, get_current_user
from app.core.metrics import metrics


router = APIRouter(tags=["ops"])


@router.get("/health")
async def health(container: AppContainer = Depends(get_container)) -> Dict[str, Any]:
    cfg = container.settings
    return {
        "status": "ok",
        "service": cfg.app_name,
        "version": cfg.version,
        "env": cfg.env,
        "db_backend": cfg.db_backend,
        "queue_backend": cfg.queue_backend,
        "llm_provider": cfg.llm_provider,
        "llm_model": cfg.llm_model if cfg.llm_provider != "rules" else "deterministic-react-v3",
        "embedded_worker": cfg.embedded_worker,
    }


@router.get("/ready")
async def ready(container: AppContainer = Depends(get_container)) -> JSONResponse:
    checks: Dict[str, bool] = {}
    for name, probe in (
        ("database", container.repo.ping),
        ("queue", container.queue.ping),
        ("event_bus", container.event_bus.ping),
    ):
        try:
            checks[name] = bool(await probe())
        except Exception:
            checks[name] = False
    ok = all(checks.values())
    return JSONResponse(status_code=200 if ok else 503, content={"ready": ok, "checks": checks})


@router.get("/metrics", response_class=PlainTextResponse)
async def prometheus_metrics() -> PlainTextResponse:
    return PlainTextResponse(metrics.render_prometheus(), media_type="text/plain; version=0.0.4")


@router.get("/api/v1/stats")
async def stats(
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.incident_service.get_stats(user=user)
