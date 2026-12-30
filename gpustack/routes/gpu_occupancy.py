"""Read-only view of occupied student GPUs on clusters visible to the caller."""

import asyncio
from datetime import datetime, timezone
from time import monotonic
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

from cachetools import TTLCache
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import JSON, and_, type_coerce
from sqlalchemy.engine import Row
from sqlmodel import select

from gpustack.api.exceptions import ForbiddenException
from gpustack.api.tenant import TenantContext, cluster_visibility_conditions
from gpustack.gpu_instances.occupancy_metrics import CardReading, read_metrics
from gpustack.gpu_instances.occupancy_worker import read_worker, trusted_exporter
from gpustack.schemas.clusters import (
    Cluster,
    ClusterProvider,
    is_gpu_service_k8s_options,
)
from gpustack.schemas.common import pydantic_camel_case_generator
from gpustack.schemas.gpu_instance_types import GPUInstanceType
from gpustack.schemas.gpu_instances import GPUInstance, GPUInstancePhase
from gpustack.schemas.principals import Principal, PrincipalType
from gpustack.schemas.workers import Worker, WorkerStateEnum
from gpustack.server.db import async_session
from gpustack.server.deps import TenantContextDep

router = APIRouter()


class OccupiedCard(BaseModel):
    model_config = ConfigDict(
        alias_generator=pydantic_camel_case_generator, populate_by_name=True
    )

    index: int
    model: Optional[str]
    utilization: Optional[float]
    sampled_at: Optional[datetime]


class OccupiedInstance(BaseModel):
    model_config = ConfigDict(
        alias_generator=pydantic_camel_case_generator, populate_by_name=True
    )

    instance_id: int
    instance_name: str
    owner: Optional[str]
    cluster: str
    node: Optional[str]
    cards: List[OccupiedCard]


class GPUOccupancy(BaseModel):
    instances: List[OccupiedInstance]


async def _running(ctx: TenantContext) -> Tuple[List[Row], Dict[tuple, Row]]:
    # This is a deliberately narrow cross-user projection. Never select the
    # instance spec (credentials, command, volumes) or use a caller-supplied
    # namespace, cluster, owner or address to determine the scope.
    query = (
        select(
            GPUInstance.id,
            GPUInstance.name,
            GPUInstance.display_name,
            GPUInstance.owner_principal_id,
            GPUInstance.status,
            GPUInstance.cluster_id,
            Principal.display_name.label("owner"),
            Cluster.name.label("cluster"),
            Cluster.k8s_options,
            Cluster.registration_token,
            GPUInstanceType.status.label("type_status"),
        )
        .select_from(GPUInstance)
        .join(Principal, Principal.id == GPUInstance.owner_principal_id)
        .join(Cluster, Cluster.id == GPUInstance.cluster_id)
        .outerjoin(
            GPUInstanceType,
            and_(
                GPUInstanceType.snapshot == GPUInstance.type_snapshot,
                GPUInstanceType.cluster_id == GPUInstance.cluster_id,
            ),
        )
        .where(
            *cluster_visibility_conditions(ctx, Cluster),
            Cluster.provider == ClusterProvider.Kubernetes,
            Cluster.deleted_at.is_(None),
            Principal.kind == PrincipalType.USER,
            Principal.deleted_at.is_(None),
            Principal.is_admin.is_(False),
            GPUInstance.deleted_at.is_(None),
            type_coerce(GPUInstance.status, JSON)["phase"].as_string()
            == GPUInstancePhase.READY.value,
        )
        .order_by(Cluster.name, GPUInstance.id)
    )
    async with async_session() as session:
        rows = [
            row
            for row in (await session.exec(query)).all()
            if is_gpu_service_k8s_options(row.k8s_options)
            and row.status.namespace == f"gpustack-user-{row.owner_principal_id}"
            and any(g.accelerators for g in row.status.allocations or [])
        ]
        if not rows:
            return [], {}
        workers = await session.exec(
            select(
                Worker.id,
                Worker.name,
                Worker.ip,
                Worker.metrics_port,
                Worker.status,
                Worker.cluster_id,
            ).where(
                Worker.cluster_id.in_({r.cluster_id for r in rows}),
                Worker.name.in_({r.status.node_name for r in rows}),
                Worker.deleted_at.is_(None),
                Worker.state == WorkerStateEnum.READY,
            )
        )
        return rows, {(w.cluster_id, w.name): w for w in workers.all()}


# Share in-flight reads and short-lived samples, never authorization or names.
# The request's second determines freshness. TTL only evicts inactive entries.
_samples = TTLCache(maxsize=256, ttl=2)
_EXCLUSIVE = 1  # worker/v1alpha1 DeviceAllocationModeExclusive


async def _sample(tick: int, key: tuple, fetch: Callable[[], Awaitable[dict]]) -> tuple:
    async def collect():
        readings = await fetch()
        return readings, datetime.now(timezone.utc)

    previous, task = _samples.get(key, (-1, None))
    if task is None or task.cancelled() or (task.done() and previous < tick):
        task = asyncio.create_task(collect())
        _samples[key] = (tick, task)
    return await asyncio.shield(task)


def _worker_slots(worker: Optional[Row], cards: list) -> Optional[Dict[str, int]]:
    # The exporter labels each sample by inventory position, which need not
    # equal the physical card index. Require a unique UUID and physical index
    # match on this exact node. A slice must never inherit whole-card usage.
    if worker is None or not worker.status or not worker.metrics_port:
        return None
    if not trusted_exporter(worker.ip, worker.metrics_port):
        return None
    devices = worker.status.gpu_devices or []
    slots = {}
    for card in cards:
        if card.mode != _EXCLUSIVE or not card.id:
            return None
        matches = [i for i, d in enumerate(devices) if d.uuid == card.id]
        if len(matches) != 1 or devices[matches[0]].index != card.index:
            return None
        slots[card.id] = matches[0]
    return slots


async def _read_cards(
    row: Row, worker: Optional[Row], cards: list, port: int, tick: int
) -> Dict[str, CardReading]:
    slots = _worker_slots(worker, cards)
    if slots:
        readings, collected_at = await _sample(
            tick,
            (
                "worker",
                worker.cluster_id,
                worker.id,
                worker.ip,
                worker.metrics_port,
                tuple((d.uuid, d.index) for d in worker.status.gpu_devices),
            ),
            lambda: read_worker(worker.id, worker.ip, worker.metrics_port),
        )
        return {
            uid: CardReading(readings[slot], collected_at)
            for uid, slot in slots.items()
            if slot in readings
        }

    readings, _ = await _sample(
        tick,
        (
            "instance",
            row.cluster_id,
            row.id,
            row.status.namespace,
            row.name,
            tuple((c.id, c.mode) for c in cards),
        ),
        lambda: read_metrics(
            row.cluster_id,
            row.status.namespace,
            row.name,
            server_api_port=port,
            cluster_registration_token=row.registration_token,
        ),
    )
    return readings


async def _project(
    row: Row, worker: Optional[Row], port: int, tick: int
) -> OccupiedInstance:
    cards = sorted(
        (card for group in row.status.allocations for card in group.accelerators or []),
        key=lambda card: card.index,
    )
    readings = await _read_cards(row, worker, cards, port, tick)
    detail = row.type_status and row.type_status.detail
    output = []
    for card in cards:
        reading = readings.get(card.id)
        output.append(
            OccupiedCard(
                index=card.index,
                model=detail.product if detail else None,
                utilization=reading.utilization if reading else None,
                sampled_at=reading.sampled_at if reading else None,
            )
        )
    return OccupiedInstance(
        instance_id=row.id,
        instance_name=(row.display_name or "").strip() or row.name,
        owner=(row.owner or "").strip() or None,
        cluster=row.cluster,
        node=row.status.node_name,
        cards=output,
    )


@router.get("", response_model=GPUOccupancy)
async def get_gpu_occupancy(
    request: Request, response: Response, ctx: TenantContextDep
) -> GPUOccupancy:
    """List only current personal GPU allocations on accessible GPU clusters."""
    if (
        ctx.user.kind != PrincipalType.USER
        or ctx.is_platform_admin
        or not ctx.current_is_personal_scope
        or ctx.current_principal_id != ctx.user.id
        or getattr(request.state, "api_key", None) is not None
    ):
        raise ForbiddenException(message="A personal student session is required")

    response.headers["Cache-Control"] = "private, no-store"
    # A cold database lookup can consume part of the first polling period.
    # Time the request before that work so the next tick gets a fresh reading.
    tick = int(monotonic())
    rows, workers = await _running(ctx)
    port = request.app.state.server_config.get_api_port()
    instances = await asyncio.gather(
        *(
            _project(
                row, workers.get((row.cluster_id, row.status.node_name)), port, tick
            )
            for row in rows
        )
    )
    return GPUOccupancy(instances=instances)
