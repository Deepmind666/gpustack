from typing import Annotated, List, Optional
from fastapi import Depends, Header
from sqlmodel.ext.asyncio.session import AsyncSession
from gpustack.schemas.users import User
from gpustack.api.auth import get_admin_user, get_current_user
from gpustack.api.exceptions import PreconditionFailedException
from gpustack.api.tenant import (
    TenantContext,
    get_tenant_context,
    require_platform_admin,
)
from gpustack.server.db import get_session
from gpustack.schemas.common import ListParams

SessionDep = Annotated[AsyncSession, Depends(get_session)]
ListParamsDep = Annotated[ListParams, Depends(ListParams)]
CurrentUserDep = Annotated[User, Depends(get_current_user)]
CurrentAdminUserDep = Annotated[User, Depends(get_admin_user)]
TenantContextDep = Annotated[TenantContext, Depends(get_tenant_context)]
PlatformAdminDep = Annotated[TenantContext, Depends(require_platform_admin)]

EXPECTED_ACTOR_HEADER = "X-GPUStack-Expected-Actor"
ExpectedActor = Annotated[Optional[List[str]], Header(alias=EXPECTED_ACTOR_HEADER)]


async def require_expected_actor(
    ctx: TenantContextDep,
    actor: ExpectedActor = None,
) -> None:
    """Apply the caller's precondition to the authenticated personal context."""
    if actor is not None and (
        actor != [str(ctx.user.id)]
        or ctx.current_principal_id != ctx.user.id
        or not ctx.current_is_personal_scope
        or ctx.user.is_admin
    ):
        raise PreconditionFailedException(message="The authenticated actor has changed")
