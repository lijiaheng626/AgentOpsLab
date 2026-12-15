from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query

from app.api.deps import AppContainer, get_container, get_current_user
from app.core.exceptions import ValidationError
from app.domain.schemas import ApprovalDecisionRequest


router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])


@router.get("")
async def list_approvals(
    status: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> List[Dict[str, Any]]:
    if status and status not in {"pending", "approved", "rejected"}:
        raise ValidationError("Invalid approval status filter")
    return await container.approval_service.list_approvals(user=user, status=status)


@router.post("/{approval_id}/decision")
async def decide_approval(
    approval_id: str,
    req: ApprovalDecisionRequest,
    user: Dict[str, Any] = Depends(get_current_user),
    container: AppContainer = Depends(get_container),
) -> Dict[str, Any]:
    return await container.approval_service.decide_approval(user=user, approval_id=approval_id, req=req)
