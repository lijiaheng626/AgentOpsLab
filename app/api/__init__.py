from __future__ import annotations

from app.api.deps import AppContainer, get_container, get_current_user
from app.api.v1_approvals import router as approvals_router
from app.api.v1_auth import router as auth_router
from app.api.v1_incidents import router as incidents_router
from app.api.v1_knowledge import router as knowledge_router
from app.api.v1_ops import router as ops_router

__all__ = [
    "AppContainer",
    "approvals_router",
    "auth_router",
    "get_container",
    "get_current_user",
    "incidents_router",
    "knowledge_router",
    "ops_router",
]
