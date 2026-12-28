"""Reserve one personal volume per user and cluster without changing existing mounts."""

import logging
from typing import Annotated, List, Literal, Optional

from fastapi import APIRouter, Header
from pydantic import BaseModel, ConfigDict, Field, PositiveInt
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack import envs
from gpustack.api.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    PreconditionFailedException,
    ServiceUnavailableException,
)
from gpustack.api.tenant import (
    TenantContext,
    _accessible_clusters,
    _user_group_principal_ids,
)
from gpustack.gpu_instances.personal_volumes import preview
from gpustack.routes.gpu_instance_persistent_volumes import _build_create_source
from gpustack.schemas.clusters import Cluster
from gpustack.schemas.gpu_instance_persistent_volume_types import (
    GPUInstancePersistentVolumeType as VolumeType,
)
from gpustack.schemas.gpu_instance_persistent_volumes import (
    GPUInstancePersistentVolume as Volume,
    GPUInstancePersistentVolumeCreate,
    GPUInstancePersistentVolumeSpec,
    PersonalVolumeBinding as Binding,
)
from gpustack.schemas.principals import Principal, PrincipalType
from gpustack.server.deps import SessionDep, TenantContextDep

logger = logging.getLogger(__name__)
router = APIRouter()


class WorkVolumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    volume_id: Optional[PositiveInt] = None


class WorkVolumeStatus(BaseModel):
    cluster_id: int
    volume_id: Optional[int]
    state: Literal["pending", "failed", "bound"]
    error_code: Optional[str] = None
    candidates: List[int] = Field(default_factory=list)


def personal_user_id(ctx: TenantContext, cid: int) -> int:
    user = ctx.user
    if (
        not ctx.current_is_personal_scope
        or ctx.current_principal_id != user.id
        or not user.id
        or user.kind != PrincipalType.USER
        or not user.is_active
        or user.deleted_at
    ):
        raise ForbiddenException(message="Active personal account required")
    if cid not in ctx.accessible_cluster_ids:
        raise NotFoundException(message="Cluster not found")
    return user.id


async def _status(session, uid, cid):
    try:
        report = await preview(session, uid, cid)
    except ValueError as exc:
        raise ForbiddenException(message="Inactive account or cluster") from exc
    vid = report["bound_volume_id"]
    ids = [v["id"] for v in report["volumes"]]
    status = WorkVolumeStatus(cluster_id=cid, volume_id=vid, state="pending")
    if report["status"] == "conflict" or (vid is not None and vid not in ids):
        status.volume_id = None
        status.error_code = "ownership_conflict"
    elif vid is not None:
        status.state = "bound"
    else:
        status.candidates = ids
        # A detached volume has no intrinsic cluster. Do not guess on login.
        if len(ids) > 1 or (ids and not report["volumes"][0]["cluster_known"]):
            status.error_code = "confirmation_required"
    if status.error_code:
        status.state = "failed"
    return status, report["reserved"]


@router.get("/{cluster_id}")
async def get_work_volume(
    session: SessionDep, ctx: TenantContextDep, cluster_id: int
) -> WorkVolumeStatus:
    status, reserved = await _status(
        session, personal_user_id(ctx, cluster_id), cluster_id
    )
    if not reserved:
        raise NotFoundException(message="Work volume not registered")
    return status


async def _reserve(session, uid, cid):
    # A null id is the durable pending task, also used by the offline registrar.
    if not await session.get(Binding, (uid, cid)):
        session.add(Binding(owner_principal_id=uid, cluster_id=cid))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if not await session.get(Binding, (uid, cid)):
            raise
        await session.commit()


async def _volume(session, uid, cid, selected):
    storage = (
        await session.exec(
            select(VolumeType)
            .join(Cluster, Cluster.owner_principal_id == VolumeType.owner_principal_id)
            .where(
                Cluster.id == cid,
                Cluster.deleted_at.is_(None),
                VolumeType.id == envs.PERSONAL_WORK_VOLUME_TYPES[cid],
                VolumeType.deleted_at.is_(None),
            )
            .with_for_update(read=True)
        )
    ).first()
    if not storage or storage.is_deleting():
        raise ConflictException(message="Configured storage unavailable")
    if selected is not None:
        pv = await session.get(
            Volume, selected, with_for_update=True, populate_existing=True
        )
        if (
            not pv
            or pv.owner_principal_id != uid
            or pv.creator_id not in (None, uid)
            or pv.persistent_volume_type_id != storage.id
            or pv.spec.type_ != storage.name
            or pv.deleted_at
            or pv.is_deleting()
        ):
            raise ConflictException(message="Incompatible personal volume")
        return pv
    request = GPUInstancePersistentVolumeCreate(
        owner_principal_id=uid,
        name=f"work-{uid}-{cid}",
        spec=GPUInstancePersistentVolumeSpec(type_=storage.name),
    )
    return await Volume.create(
        session, _build_create_source(request, uid, storage.id), auto_commit=False
    )


async def _allocate(session, uid, cid, selected=None):
    if cid not in envs.PERSONAL_WORK_VOLUME_TYPES:
        raise ConflictException(message="Personal storage not configured")
    before, _ = await _status(session, uid, cid)
    if selected not in (None, before.volume_id) and selected not in before.candidates:
        raise ConflictException(message="Not an eligible work volume")
    await _reserve(session, uid, cid)
    try:
        # Lock the owner across clusters, then serialize retries on the reservation.
        await session.exec(
            select(Principal.id).where(Principal.id == uid).with_for_update()
        )
        claim = update(Binding).where(
            Binding.owner_principal_id == uid,
            Binding.cluster_id == cid,
            Binding.persistent_volume_id.is_(None),
        )
        await session.exec(claim.values(persistent_volume_id=None))
        status, reserved = await _status(session, uid, cid)
        if not reserved or status.error_code == "ownership_conflict":
            raise ConflictException(message="Work volume requires review")
        if status.volume_id is None:
            if selected is not None and selected not in status.candidates:
                raise ConflictException(message="Not an eligible work volume")
            if selected is None and status.error_code == "confirmation_required":
                raise ConflictException(message="Confirm a primary work volume")
            vid = selected or next(iter(status.candidates), None)
            pv = await _volume(session, uid, cid, vid)
            result = await session.exec(claim.values(persistent_volume_id=pv.id))
            if result.rowcount != 1:
                raise ConflictException(message="Work volume reservation changed")
        elif selected not in (None, status.volume_id):
            raise ConflictException(message="Cannot replace an assigned volume")
        await session.commit()
    except (ConflictException, ForbiddenException):
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        # The connection may have failed after the database committed.
        logger.warning("Interrupted personal volume allocation; checking reservation")
    status, _ = await _status(session, uid, cid)
    if status.state != "bound" or selected not in (None, status.volume_id):
        raise ServiceUnavailableException(message="Check registration and retry")
    return status


@router.post("/{cluster_id}")
async def allocate_work_volume(
    session: SessionDep,
    ctx: TenantContextDep,
    cluster_id: int,
    request: WorkVolumeRequest,
    actor: Annotated[List[str], Header(alias="X-GPUStack-Expected-Actor")],
) -> WorkVolumeStatus:
    uid = personal_user_id(ctx, cluster_id)
    if actor != [str(uid)]:
        raise PreconditionFailedException(message="The authenticated actor has changed")
    return await _allocate(session, uid, cluster_id, request.volume_id)


async def initialize_work_volumes(session: AsyncSession, user: Principal) -> None:
    """Keep provisioning outside the account or sign-in transaction."""
    configured = envs.PERSONAL_WORK_VOLUME_TYPES
    if not configured or user.kind != PrincipalType.USER or not user.is_active:
        return
    try:
        async with AsyncSession(session.bind, expire_on_commit=False) as db:
            groups = await _user_group_principal_ids(db, user.id)
            clusters, _ = await _accessible_clusters(db, user.id, None, groups)
            for cid in sorted(clusters & configured.keys()):
                try:
                    job = await db.get(Binding, (user.id, cid))
                    if not job or job.persistent_volume_id is None:
                        await _allocate(db, user.id, cid)
                except Exception:
                    await db.rollback()
                    logger.warning("Personal volume registration needs a retry")
    except Exception:
        logger.warning("Personal storage initialization unavailable")
