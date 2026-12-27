import asyncio
import re
from decimal import DecimalException
from typing import Literal, Optional, Tuple

from aiohttp import ClientError
from kubernetes.utils.quantity import parse_quantity
from kubernetes_asyncio.client.exceptions import ApiException
from pydantic import BaseModel, Field

from gpustack.api.exceptions import InvalidException
from gpustack.gpu_instances.cluster_apis import ClusterOps
from gpustack.schemas.gpu_instance_types import GPUInstanceTypeSpec
from gpustack.schemas.gpu_instances import (
    KUBERES_INSTANCE_ID_LABEL,
    GPUInstance,
    GPUInstanceResources,
)


def _positive(field: str, value: str, suffix: str = "") -> int:
    if re.fullmatch(r"[1-9][0-9]{0,9}" + suffix, value):
        number = int(value.removesuffix(suffix))
        if number <= (2**33 - 1 if suffix else 2**31 - 1):
            return number
    raise InvalidException(
        message=f"spec.resources.{field} must be a positive integer in range"
        + (" with a Gi suffix" if suffix else "")
    )


def validate_resources(
    resources: Optional[GPUInstanceResources], pool: GPUInstanceTypeSpec
) -> None:
    if resources is None:
        return
    if not pool.acceleratable:
        if resources.accelerator not in (None, "0"):
            raise InvalidException(message="This instance type has no accelerators")
        return
    count = resources.accelerator
    cards = 1 if count is None else _positive("accelerator", count)
    if (
        resources.accelerator_sliced_memory_percentage
        or resources.accelerator_sliced_cores_percentage
        or resources.accelerator_partitioned_profile
    ):
        if cards != 1:
            raise InvalidException(message="Slices and partitions require one card")
        return
    for field, suffix in (("cpu", ""), ("ram", "Gi")):
        value = getattr(resources, field)
        if value is None:
            continue
        _positive(field, value, suffix)
        unit = getattr(pool.unit_resources, field, None)
        try:
            bound = parse_quantity(unit) * cards
            if not bound.is_finite() or bound <= 0:
                raise ValueError
        except (ValueError, DecimalException) as exc:
            raise InvalidException(
                message=f"Invalid instance type {field} unit"
            ) from exc
        if parse_quantity(value) > bound:
            raise InvalidException(
                message=f"spec.resources.{field} exceeds type limit ({cards} x {unit})"
            )


_REJECTED = "Resource request rejected: "


def admission_rejection(error: Exception) -> Optional[str]:
    if not isinstance(error, ApiException) or error.status != 422:
        return None
    body = str(error.body or error.reason)
    if "spec.resources" not in body:
        return None
    if "no single eligible node" in body:
        return _REJECTED + "no single eligible node can fit the cards, CPU and RAM"
    return _REJECTED + "invalid resources or instance type capacity exceeded"


class ContainerResources(BaseModel):
    accelerator: str
    cpu: str
    ram: str


class ResourceReport(BaseModel):
    state: Literal[
        "waiting", "preparing", "observed", "rejected", "stopped", "unavailable"
    ]
    requests: Optional[ContainerResources] = None
    limits: Optional[ContainerResources] = None
    run_id: str = Field(alias="runId", default="")
    pod_uid: Optional[str] = Field(None, alias="podUid")
    reason: Optional[str] = None


# Only known exclusive device keys, never slice credits, partitions or RDMA.
_EXCLUSIVE = frozenset(
    "amd.com/gpu huawei.com/npu cambricon.com/mlu denglinai.com/gpu hygon.com/dcu "
    "iluvatar.com/gpu intel.com/gpu metax-tech.com/gpu mthreads.com/gpu "
    "nvidia.com/gpu alibabacloud.com/ppu".split()
)


async def read_workload(
    ops: ClusterOps, instance: GPUInstance
) -> Tuple[Optional[dict], Optional[dict]]:
    cr = await ops.read_instance(instance.name)
    if cr is None:
        return None, None
    meta = cr["metadata"]
    if (
        meta.get("labels", {}).get(KUBERES_INSTANCE_ID_LABEL) != str(instance.id)
        or not meta.get("uid")
        or not instance.matches_launch(cr)
        or meta.get("deletionTimestamp")
    ):
        raise ValueError("Unverified Instance")
    pod = await ops.read_instance_pod(instance.name)
    if pod is not None:
        metadata = pod["metadata"]
        if not metadata.get("uid") or not any(
            ref.get("controller") and ref.get("uid") == meta["uid"]
            for ref in metadata.get("ownerReferences", [])
        ):
            raise ValueError("Unverified Pod")
        (main,) = (c for c in pod["spec"]["containers"] if c["name"] == "main")
        if not instance.matches_launch({"spec": main}):
            raise ValueError("Unverified Pod launch")
    return cr, pod


def pod_report(instance: GPUInstance, cr: dict, pod: Optional[dict]) -> ResourceReport:
    if cr["spec"].get("stop") or (pod and pod["metadata"].get("deletionTimestamp")):
        return ResourceReport(state="unavailable")
    phase = (cr.get("status") or {}).get("phase")
    if not pod:
        return ResourceReport(
            state="waiting" if phase in ("Scheduling", "Pending") else "preparing"
        )
    main = next(c for c in pod["spec"]["containers"] if c["name"] == "main")
    resources = main["resources"]
    (device,) = _EXCLUSIVE.intersection(resources["limits"])

    def values(data: dict) -> ContainerResources:
        return ContainerResources(
            accelerator=data[device], cpu=data["cpu"], ram=data["memory"]
        )

    limits = values(resources["limits"])
    requested = instance.spec.resources or GPUInstanceResources()
    mismatch = any(
        parse_quantity(value) != parse_quantity(getattr(limits, field))
        for field, value in requested.model_dump(exclude_none=True).items()
        if field in ("cpu", "ram", "accelerator")
    )
    state = "observed"
    reason = None
    if pod["status"]["phase"] == "Pending":
        queued = phase in ("Scheduling", "Pending") or not pod["spec"].get("nodeName")
        state = "waiting" if queued else "preparing"
        reason = "Waiting for scheduling on one node" if queued else None
    return ResourceReport(
        state=state,
        requests=values(resources["requests"]),
        limits=limits,
        podUid=pod["metadata"]["uid"],
        reason="Pod limits differ from the request" if mismatch else reason,
    )


async def resource_report(ops: ClusterOps, instance: GPUInstance) -> ResourceReport:
    if instance.is_stopped():
        reason = instance.status.phase_message or ""
        if reason.startswith(_REJECTED):
            return ResourceReport(state="rejected", reason=reason)
        return ResourceReport(state="stopped")
    try:
        cr, pod = await asyncio.wait_for(read_workload(ops, instance), timeout=10)
        if cr is None:
            return ResourceReport(
                state="preparing" if instance.is_creating() else "unavailable"
            )
        return pod_report(instance, cr, pod)
    except (ApiException, OSError, asyncio.TimeoutError, ClientError):
        return ResourceReport(state="unavailable", reason="Worker unavailable")
    except (ValueError, KeyError, TypeError, StopIteration, DecimalException):
        return ResourceReport(state="unavailable", reason="Cannot verify Pod resources")
