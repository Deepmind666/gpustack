"""Admission for private image changes on managed personal instances."""

import os
import re

from gpustack.api.exceptions import ConflictException, InvalidException
from gpustack.schemas.gpu_instances import GPUInstanceSpec

_PINNED = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_ID = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")


def enabled() -> bool:
    return os.getenv("GPUSTACK_SYSTEM_DISK_ENABLED") == "true"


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
