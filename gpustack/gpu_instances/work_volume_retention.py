"""Retention checks shared by API requests and asynchronous cleanup."""

from typing import Optional, Set

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack import envs
from gpustack.api.exceptions import ForbiddenException
from gpustack.api.tenant import _accessible_clusters, _user_group_principal_ids
from gpustack.schemas.gpu_instance_persistent_volumes import (
    GPUInstancePersistentVolume as Volume,
    PersonalVolumeBinding as Binding,
)
from gpustack.schemas.gpu_instances import GPUInstance, GPUInstanceSpec
from gpustack.schemas.principals import Principal, PrincipalType


async def is_bound(session: AsyncSession, volume_id: Optional[int]) -> bool:
    if volume_id is None:
        return False
    stmt = select(Binding.owner_principal_id).where(
        Binding.persistent_volume_id == volume_id
    )
    return (await session.exec(stmt.with_for_update(read=True))).first() is not None


async def ensure_active_owner(session: AsyncSession, volume_id: Optional[int]) -> None:
    """Recheck deactivation before a new mount, restart or live SSH edit."""
    if not await is_bound(session, volume_id):
        return
    owner = (
        select(Principal.id)
        .join(Binding, Binding.owner_principal_id == Principal.id)
        .where(
            Binding.persistent_volume_id == volume_id,
            Principal.kind == PrincipalType.USER,
            Principal.is_active.is_(True),
            Principal.deleted_at.is_(None),
        )
        .with_for_update(read=True)
    )
    if (await session.exec(owner)).first() is None:
        raise ForbiddenException(message="Active work volume owner required")


async def _granted_types(session: AsyncSession, uid: int) -> Set[int]:
    # A storage type alone does not prove its owner uses a managed cluster.
    groups = await _user_group_principal_ids(session, uid)
    clusters, _ = await _accessible_clusters(session, uid, None, groups)
    managed = envs.PERSONAL_WORK_VOLUME_TYPES
    return {managed[cid] for cid in clusters & managed.keys()}


async def needs_inventory_review(session: AsyncSession, uid: int) -> bool:
    """Serialize account removal against registration, including failed jobs."""
    await session.exec(
        select(Principal.id).where(Principal.id == uid).with_for_update()
    )
    jobs = select(Binding.cluster_id).where(Binding.owner_principal_id == uid)
    if (await session.exec(jobs.with_for_update(read=True))).first() is not None:
        return True
    managed = envs.PERSONAL_WORK_VOLUME_TYPES
    if not managed:
        return False
    # A mismatched owner must not bypass review on either side of a mount.
    mounts = (
        select(GPUInstance.id)
        .outerjoin(Volume, GPUInstance.persistent_volume_id == Volume.id)
        .where(
            (GPUInstance.owner_principal_id == uid)
            | (Volume.owner_principal_id == uid),
            GPUInstance.cluster_id.in_(managed.keys()),
            GPUInstance.persistent_volume_id.is_not(None),
        )
    )
    if (await session.exec(mounts.limit(1))).first() is not None:
        return True
    types = await _granted_types(session, uid)
    attached = select(GPUInstance.id).where(
        GPUInstance.persistent_volume_id == Volume.id
    )
    volumes = select(Volume.id).where(
        Volume.owner_principal_id == uid,
        Volume.persistent_volume_type_id.in_(types),
        ~attached.exists(),
    )
    return (await session.exec(volumes.limit(1))).first() is not None


async def is_personal_candidate(session: AsyncSession, pv: Volume) -> bool:
    """Protect unconfirmed and secondary PVs, not unrelated legacy mounts."""
    managed = envs.PERSONAL_WORK_VOLUME_TYPES
    if not managed:
        return False
    uid = pv.owner_principal_id
    owner = await session.get(Principal, uid)
    if not owner or owner.kind != PrincipalType.USER:
        return False
    holders = select(GPUInstance.cluster_id).where(
        GPUInstance.persistent_volume_id == pv.id
    )
    placements = (await session.exec(holders)).all()
    if placements:
        return any(cid in managed for cid in placements)
    # A completed selection must not freeze unrelated legacy storage types.
    jobs = select(Binding.cluster_id, Binding.persistent_volume_id).where(
        Binding.owner_principal_id == uid
    )
    for cid, vid in await session.exec(jobs):
        if cid in managed and (
            vid is None or managed[cid] == pv.persistent_volume_type_id
        ):
            return True
    return pv.persistent_volume_type_id in await _granted_types(session, uid)


def releases_volume(spec: GPUInstanceSpec) -> bool:
    template = spec.volume and spec.volume.persistent_template
    return bool(template and template.release_with_instance)


def only_disables_release(old: GPUInstanceSpec, new: GPUInstanceSpec) -> bool:
    if not releases_volume(old):
        return False
    retained = old.model_copy(deep=True)
    retained.volume.persistent_template.release_with_instance = False
    return new == retained


async def unsafe_release(session: AsyncSession, instance: GPUInstance) -> bool:
    if not releases_volume(instance.spec):
        return False
    if instance.cluster_id in envs.PERSONAL_WORK_VOLUME_TYPES:
        owner = await session.get(Principal, instance.owner_principal_id)
        if not owner or owner.kind == PrincipalType.USER:
            return True
    if await is_bound(session, instance.persistent_volume_id):
        return True
    # The controller resolves by owner and template name even on rows whose
    # FK is absent or stale. Check the actual target as well as the FK.
    target = select(Volume).where(
        Volume.owner_principal_id == instance.owner_principal_id,
        Volume.name == instance.spec.volume.persistent_template.name,
    )
    pv = (await session.exec(target)).first()
    if not pv:
        return False
    return await is_bound(session, pv.id) or await is_personal_candidate(session, pv)
