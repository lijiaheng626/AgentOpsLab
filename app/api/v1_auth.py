from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends

from app.api.deps import AppContainer, get_container, get_current_user
from app.domain.schemas import LoginRequest, RegisterRequest, TokenResponse


router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@router.get("/demo-accounts")
async def demo_accounts(container: AppContainer = Depends(get_container)) -> Dict[str, Any]:
    return {"enabled": container.settings.enable_demo_auth, "accounts": container.auth_service.list_demo_accounts()}


@router.post("/register", response_model=TokenResponse, status_code=201)
async def register(req: RegisterRequest, container: AppContainer = Depends(get_container)) -> TokenResponse:
    return await container.auth_service.register(req)


@router.post("/login", response_model=TokenResponse)
async def login(req: LoginRequest, container: AppContainer = Depends(get_container)) -> TokenResponse:
    return await container.auth_service.login(req)


@router.get("/me")
async def me(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return user
