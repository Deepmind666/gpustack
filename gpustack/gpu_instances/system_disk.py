"""Admission for private image changes on managed personal instances."""

import os
import re
from typing import Optional

from sqlmodel import select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack.api.exceptions import ConflictException, InvalidException
from gpustack.schemas.gpu_instance_persistent_volumes import PersonalVolumeBinding
from gpustack.schemas.gpu_instances import (
    GPUInstance,
    GPUInstanceResources,
    GPUInstanceSpec,
)

_MAX_INSTANCES = 2

_PINNED = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_ID = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")


def enabled() -> bool:
    return os.getenv("GPUSTACK_SYSTEM_DISK_ENABLED") == "true"


def creation_paused() -> bool:
    return enabled() and os.getenv("GPUSTACK_SYSTEM_DISK_ALLOW_NEW", "true") != "true"


def platform_storage(
    spec: GPUInstanceSpec, original: Optional[GPUInstanceSpec] = None
) -> None:
    """Let the Operator default local storage and preserve existing allocations."""
    previous = (
        original.resources.local_storage if original and original.resources else None
    )
    if spec.resources is not None:
        spec.resources.local_storage = previous
    elif previous is not None:
        spec.resources = GPUInstanceResources(local_storage=previous)


async def admit_new(
    session: AsyncSession, owner: int, cluster_id: int, volume_id: int
) -> None:
    """Serialize allocation on the verified personal binding until insert commits."""
    if creation_paused():
        raise ConflictException(
            message="New persistent instances are paused. Existing instances can restart.",
            details={"code": "system_disk_creation_paused"},
        )

    binding = PersonalVolumeBinding
    match = (
        binding.owner_principal_id == owner,
        binding.cluster_id == cluster_id,
        binding.persistent_volume_id == volume_id,
    )
    # SQLite ignores FOR UPDATE. Take its writer lock before reading the count.
    if session.get_bind().dialect.name == "sqlite":
        await session.exec(
            update(binding).where(*match).values(persistent_volume_id=volume_id)
        )
    locked = await session.scalar(
        select(binding.persistent_volume_id).where(*match).with_for_update()
    )
    if locked is None:
        raise ConflictException(message="Personal workspace binding changed")

    # A locking read also observes the preceding creator's commit under MySQL's
    # REPEATABLE READ. Stopped and deleting instances own slots until cleanup.
    occupied = await session.exec(
        select(GPUInstance.id)
        .where(
            GPUInstance.owner_principal_id == owner,
            GPUInstance.cluster_id == cluster_id,
            GPUInstance.system_disk_origin.is_not(None),
        )
        .limit(_MAX_INSTANCES)
        .with_for_update()
    )
    if len(occupied.all()) >= _MAX_INSTANCES:
        raise ConflictException(
            message=(
                f"Up to {_MAX_INSTANCES} persistent instances per cluster, including "
                "stopped instances. Delete an unused instance and wait for cleanup."
            ),
            details={"code": "system_disk_limit_exceeded"},
        )


def validate_base(spec: GPUInstanceSpec) -> None:
    if not _PINNED.fullmatch(spec.image):
        raise InvalidException(
            message="A persistent system disk requires an image pinned by @sha256 digest"
        )


def check_existing(instance, policy, edit=None) -> None:
    """An existing disk must never be launched without its original policy."""
    origin = getattr(instance, "system_disk_origin", None)
    if origin is None:
        return
    if (
        not policy
        or instance.cluster_id != policy.cluster_id
        or not enabled()
        or not _ID.fullmatch(origin)
    ):
        raise ConflictException(message="Persistent system disk policy unavailable")
    validate_base(instance.spec)
    if edit and (
        edit.image != instance.spec.image
        or edit.volume != instance.spec.volume
        or edit.volume_mount != instance.spec.volume_mount
    ):
        raise InvalidException(
            message="Cannot change the base image or workspace of a persistent system disk"
        )
    if edit:
        platform_storage(edit, instance.spec)
