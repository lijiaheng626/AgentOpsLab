from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query

from app.api.deps import AppContainer, get_container, get_current_user
from app.domain.schemas import KnowledgeDocUpsertRequest


router = APIRouter(prefix="/api/v1", tags=["knowledge"])


@router.get("/knowledge")
async def knowledge_stats(
    _user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.knowledge_service.stats()


@router.get("/knowledge/documents")
async def list_documents(
    _user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> List[Dict[str, Any]]:
    return await container.knowledge_service.list_documents()


@router.get("/knowledge/search")
async def search_knowledge(
    q: str = Query(min_length=1, max_length=12000),
    limit: int = Query(default=3, ge=1, le=10),
    _user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.knowledge_service.search(q, limit=limit)


@router.post("/knowledge/documents", status_code=201)
async def upsert_document(
    req: KnowledgeDocUpsertRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.knowledge_service.upsert_document(user=user, req=req)


@router.delete("/knowledge/documents/{filename}")
async def delete_document(
    filename: str,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.knowledge_service.delete_document(user=user, filename=filename)


@router.get("/telemetry/summary")
async def telemetry_summary(
    _user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.knowledge_service.telemetry_summary()
