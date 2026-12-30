"""Validate an active user's binding, quota evidence and live claim together."""

import asyncio
from time import time
from typing import Optional

from pydantic import BaseModel

from gpustack.api.exceptions import (
    ConflictException,
    ForbiddenException,
    InvalidException,
    NotFoundException,
)
from gpustack.config.config import get_global_config
from gpustack.gpu_instances import system_disk, workspaces as ws
from gpustack.gpu_instances.workspace_retention import protected
from gpustack.schemas.gpu_instances import GPUInstanceVolume
from gpustack.schemas.principals import Principal, PrincipalType


class Evidence(ws.Choice):
    limit_bytes: int
    verified_at: int
    shared_write: bool


class Registration(BaseModel):
    cluster_id: int
    volume_id: Optional[int] = None
    state: str = "pending"
    error_code: Optional[str] = None


class Readiness(BaseModel):
    cluster_id: int
    enabled: bool = True
    system_disk_persistent: bool = False
    system_disk_creation_paused: bool = False
    mount_path: Optional[str] = "/workspace"
    binding: Optional[Registration] = None
    quota_status: str = "unknown"
    limit_bytes: Optional[int] = None
    ready: bool = False
    reason: Optional[str] = None


def require_personal(ctx, owner, cluster_id):
    if (
        not ctx.current_is_personal_scope
        or ctx.current_principal_id != ctx.user.id
        or owner != ctx.user.id
    ):
        raise ForbiddenException(message="Personal scope required")
    if cluster_id not in ctx.accessible_cluster_ids:
        raise NotFoundException(message="Cluster not found")


async def _claim(session, policy, pv, ops):
    cluster, storage = await ws.storage_for(session, policy)
    if ops is not None:
        return await ws.inspect_claim(ops, pv, storage)
    async with ws.client(
        get_global_config().get_api_port(), cluster, pv.owner_principal_id
    ) as worker:
        return await ws.inspect_claim(worker, pv, storage)


async def _verify(session, policy, pv, result, ops):
    try:
        claim = await asyncio.wait_for(_claim(session, policy, pv, ops), 5)
    except Exception:
        return "storage_unavailable"
    if not claim:
        return "storage_mismatch"
    proof = Evidence.load(
        policy.directory / f"{policy.cluster_id}-{pv.owner_principal_id}-{pv.id}.json"
    )
    if (
        not proof
        or not proof.matches(policy, pv, claim["metadata"]["uid"])
        or proof.limit_bytes != policy.limit
        or not 0 <= time() - proof.verified_at < 86400
    ):
        return "quota_unknown"
    result.quota_status = "verified"
    result.limit_bytes = proof.limit_bytes
    if not proof.shared_write or claim["spec"].get("accessMode") != "ReadWriteMany":
        return "shared_write_unavailable"
    return None


async def assess(session, owner, policy, ops=None):
    cid = policy.cluster_id
    result = Readiness(
        cluster_id=cid,
        system_disk_persistent=system_disk.enabled(),
        system_disk_creation_paused=system_disk.creation_paused(),
    )
    try:
        report = await ws.preview(session, owner, cid)
    except ValueError:
        raise ForbiddenException(message="Active personal account required") from None
    vid = report["bound_volume_id"]
    if report["status"] == "conflict":
        result.reason = "ownership_conflict"
    elif not vid and report["volumes"]:
        result.reason = "confirmation_required"
    elif not vid:
        result.reason = "pending" if report["reserved"] else "not_registered"
        if report["reserved"]:
            result.binding = Registration(cluster_id=cid)
    elif vid not in {v["id"] for v in report["volumes"]}:
        result.reason = "ownership_conflict"
    else:
        pv = await session.get(ws.Volume, vid)
        if (
            not pv
            or pv.owner_principal_id != owner
            or pv.deleted_at
            or pv.is_deleting()
        ):
            result.reason = "volume_unavailable"
        elif pv.status and pv.status.phase not in (None, "Ready"):
            result.binding = Registration(cluster_id=cid)
            result.reason = "pending"
        elif pv.persistent_volume_type_id != policy.type_id:
            result.reason = "storage_mismatch"
        else:
            result.binding = Registration(cluster_id=cid, state="bound", volume_id=vid)
            result.reason = await _verify(session, policy, pv, result, ops)
            result.ready = result.reason is None
            return result, pv
    return result, None


async def _guard_unmanaged(session, instance, edit):
    """A binding survives removal or relocation of the provisioning policy."""
    owner = instance.owner_principal_id
    vid = getattr(instance, "persistent_volume_id", None)
    if vid:
        pv = await session.get(ws.Volume, vid)
        if pv and await protected(session, pv):
            raise ConflictException(message="Original workspace policy unavailable")
    volume = (edit or instance.spec).volume
    ref = volume and (volume.persistent or volume.persistent_template)
    if ref:
        pv = await ws.Volume.first_by_fields(
            session, {"owner_principal_id": owner, "name": ref.name}
        )
        if pv and await protected(session, pv):
            raise ConflictException(message="Workspace belongs to a managed cluster")


async def enforce(session, ctx, instance, *, create=False, edit=None, ops=None):
    """Supply the reference on create. Reject swaps on edits and restarts."""
    policy = ws.configured()
    if not create:
        system_disk.check_existing(instance, policy, edit)
    if not policy:
        return await _guard_unmanaged(session, instance, edit)
    owner = instance.owner_principal_id
    principal = await session.get(Principal, owner)
    if principal and principal.kind == PrincipalType.ORG:
        if getattr(instance, "system_disk_origin", None) is not None:
            raise ForbiddenException(
                message="Persistent system disks require personal ownership"
            )
        return None
    if not principal or principal.kind != PrincipalType.USER:
        raise ForbiddenException(message="Invalid instance owner")
    cid = instance.cluster_id
    if policy.cluster_id != cid:
        return await _guard_unmanaged(session, instance, edit)
    if ctx is not None:
        require_personal(ctx, owner, cid)
    elif cid not in await ws.personal_cluster_ids(session, owner):
        raise ForbiddenException(message="Cluster access revoked")
    spec = edit or instance.spec
    if spec.volume_mount != "/workspace" or (create and spec.volume is not None):
        raise InvalidException(
            message="The personal workspace is managed by the server"
        )
    state, pv = await assess(session, owner, policy, ops)
    if not state.ready:
        raise ConflictException(
            message=f"Personal workspace unavailable ({state.reason})"
        )
    expected = GPUInstanceVolume(persistent={"name": pv.name})
    if create:
        spec.volume = expected
    elif instance.persistent_volume_id != pv.id or (
        spec.volume != expected and not _can_adopt(instance, pv, edit)
    ):
        raise InvalidException(message="Instance does not match the personal workspace")
    return pv.id


def _can_adopt(instance, pv, edit):
    """Only the locked start transition may normalize an already verified mount."""
    volume = instance.spec.volume
    template = volume and volume.persistent_template
    return (
        edit is None
        and instance.is_stopped()
        and template is not None
        and not template.release_with_instance
        and template.name == pv.name
        and volume.ephemeral is None
        and volume.persistent is None
    )
