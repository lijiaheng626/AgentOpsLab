from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    password: str = Field(min_length=6, max_length=128)
    tenant_id: str = Field(default="default", min_length=2, max_length=64)
    role: Literal["viewer", "operator", "admin"] = "viewer"


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: Dict[str, Any]


class CreateIncidentRequest(BaseModel):
    prompt: str = Field(min_length=5, max_length=12000)
    service_name: Optional[str] = Field(default=None, max_length=100)
    mode: Literal["react", "plan"] = "react"
    max_steps: int = Field(default=8, ge=1, le=12)
    token_budget: int = Field(default=40000, ge=1000, le=120000)
    require_approval: bool = True


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    reason: str = Field(default="", max_length=500)
    remember_scope: Literal["once", "incident", "tenant"] = "once"


class KnowledgeDocUpsertRequest(BaseModel):
    filename: str = Field(min_length=3, max_length=80, pattern=r"^[a-zA-Z0-9_-]+\.md$")
    content: str = Field(min_length=10, max_length=65536)


class CitedClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    statement: str = Field(min_length=1, max_length=500)
    evidence_ids: List[str] = Field(min_length=1, max_length=5)


class RecommendedStep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: str = Field(min_length=1, max_length=400)
    risk: Literal["read_only", "requires_approval"] = "read_only"
    citation_ids: List[str] = Field(min_length=1, max_length=5)


class DiagnosticReport(BaseModel):
    """Strict structured output from the AIOps agent separating verified facts from hypotheses."""

    model_config = ConfigDict(extra="forbid", strict=True)
    severity: Literal["info", "warning", "critical"]
    categories: List[str] = Field(min_length=1, max_length=5)
    summary: str = Field(min_length=1, max_length=800)
    verified_observations: List[CitedClaim] = Field(default_factory=list, max_length=8)
    unverified_hypotheses: List[CitedClaim] = Field(default_factory=list, max_length=6)
    recommended_steps: List[RecommendedStep] = Field(default_factory=list, max_length=8)
    rollback_conditions: List[str] = Field(default_factory=list, max_length=5)
    abstained: bool = False
    abstention_reason: Optional[str] = Field(default=None, max_length=400)
