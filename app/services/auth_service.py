from __future__ import annotations

from typing import Any, Dict, List

from app.core.config import Settings
from app.core.exceptions import ConflictError, ForbiddenError, UnauthorizedError
from app.core.security import create_access_token, decode_access_token, hash_password, verify_password
from app.domain.schemas import LoginRequest, RegisterRequest, TokenResponse
from app.repositories.base import IncidentRepository


DEMO_USERS = (
    ("admin", "admin123", "default", "admin"),
    ("operator", "operator123", "default", "operator"),
    ("viewer", "viewer123", "default", "viewer"),
)


class AuthService:
    """Handles user registration, PBKDF2 password verification, and HS256 JWT issuance."""

    def __init__(self, settings: Settings, repo: IncidentRepository) -> None:
        self.settings = settings
        self.repo = repo

    async def ensure_demo_users(self) -> None:
        if not self.settings.enable_demo_auth:
            return
        for username, password, tenant_id, role in DEMO_USERS:
            existing = await self.repo.get_user_by_username(username)
            if not existing:
                await self.repo.create_user(
                    username=username,
                    password_hash=hash_password(password),
                    tenant_id=tenant_id,
                    role=role,
                )

    def list_demo_accounts(self) -> List[Dict[str, str]]:
        if not self.settings.enable_demo_auth:
            return []
        return [
            {"username": u, "password": p, "tenant_id": t, "role": r}
            for u, p, t, r in DEMO_USERS
        ]

    async def register(self, req: RegisterRequest) -> TokenResponse:
        if not self.settings.enable_demo_auth or self.settings.env == "production" or req.role != "viewer":
            raise ForbiddenError("Only demo viewer registration is allowed")
        if await self.repo.get_user_by_username(req.username):
            raise ConflictError(f"Username '{req.username}' is already taken")
        user = await self.repo.create_user(
            username=req.username,
            password_hash=hash_password(req.password),
            tenant_id=req.tenant_id,
            role=req.role,
        )
        return self._issue_token(user)

    async def login(self, req: LoginRequest) -> TokenResponse:
        user = await self.repo.get_user_by_username(req.username)
        if not user or not verify_password(req.password, user["password_hash"]):
            raise UnauthorizedError("Invalid username or password")
        safe_user = {k: v for k, v in user.items() if k != "password_hash"}
        return self._issue_token(safe_user)

    def authenticate_token(self, token: str) -> Dict[str, Any]:
        claims = decode_access_token(token, self.settings.jwt_secret)
        return {
            "id": claims["sub"],
            "username": claims.get("username", claims["sub"]),
            "tenant_id": claims["tenant_id"],
            "role": claims["role"],
        }

    def _issue_token(self, user: Dict[str, Any]) -> TokenResponse:
        token = create_access_token(
            subject=user["id"],
            tenant_id=user["tenant_id"],
            role=user["role"],
            username=user["username"],
            secret=self.settings.jwt_secret,
            expires_minutes=self.settings.jwt_expire_minutes,
        )
        return TokenResponse(
            access_token=token,
            expires_in=self.settings.jwt_expire_minutes * 60,
            user=user,
        )
