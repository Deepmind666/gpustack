"""Exercise the cross-student projection without using a real cluster."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Response
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack.api.auth import get_current_user
from gpustack.api.exceptions import ForbiddenException
from gpustack.api.tenant import TenantContext, get_tenant_context
from gpustack.gpu_instances.occupancy_metrics import CardReading
from gpustack.routes import gpu_occupancy as board
from gpustack.routes.routes import v1_base_router
from gpustack.schemas.principals import PrincipalType


def student(*clusters):
    return TenantContext(
        user=SimpleNamespace(kind=PrincipalType.USER, id=10),
        current_principal_id=10,
        current_is_personal_scope=True,
        is_platform_admin=False,
        org_role=None,
        accessible_cluster_ids=set(clusters),
    )


def request():
    return SimpleNamespace(
        state=SimpleNamespace(),
        app=SimpleNamespace(
            state=SimpleNamespace(
                server_config=SimpleNamespace(get_api_port=lambda: 30080)
            )
        ),
    )


def status(owner=11, phase="Ready", gpu=True):
    data = {
        "namespace": f"gpustack-user-{owner}",
        "phase": phase,
        "nodeName": "node-a",
        "accessAddresses": ["hidden-address"],
        "phaseMessage": "private details",
    }
    if gpu:
        data["allocations"] = [
            {
                "manufacturer": "nvidia",
                "id": "group-id",
                "accelerators": [
                    {"index": i, "mode": 1, "id": f"GPU-{i}"} for i in (3, 0)
                ],
            }
        ]
    return json.dumps(data)


@pytest_asyncio.fixture
async def db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        sql = conn.exec_driver_sql
        await sql(
            """CREATE TABLE clusters (id INTEGER, name TEXT, owner_principal_id INTEGER,
            provider TEXT, k8s_options JSON, registration_token TEXT, deleted_at TIMESTAMP)"""
        )
        await sql(
            """INSERT INTO clusters VALUES
            (1,'shared',99,'Kubernetes','{"gpu_instance_options":{}}','secret',NULL),
            (2,'other',99,'Kubernetes','{"gpu_instance_options":{}}','foreign',NULL),
            (3,'models',99,'Kubernetes','{}','other',NULL),
            (4,'deleted',99,'Kubernetes','{"gpu_instance_options":{}}','old',CURRENT_TIMESTAMP)"""
        )
        await sql(
            """CREATE TABLE principals (id INTEGER, kind TEXT, name TEXT, display_name TEXT,
            is_admin BOOLEAN, deleted_at TIMESTAMP)"""
        )
        await sql(
            """INSERT INTO principals VALUES
            (11,'USER','private-login','张三',0,NULL),
            (12,'USER','also-private',NULL,0,NULL),
            (13,'ORG','org','Org',0,NULL), (14,'USER','gone','Gone',0,CURRENT_TIMESTAMP),
            (15,'USER','admin','Admin',1,NULL)"""
        )
        await sql(
            """CREATE TABLE gpu_instance_types
            (snapshot TEXT, cluster_id INTEGER, status JSON)"""
        )
        await sql(
            """INSERT INTO gpu_instance_types
            VALUES ('type',1,'{"detail":{"product":"RTX 3090"}}')"""
        )
        await sql(
            """CREATE TABLE gpu_instances (id INTEGER, name TEXT, display_name TEXT,
            owner_principal_id INTEGER, status JSON, cluster_id INTEGER, type_snapshot TEXT,
            deleted_at TIMESTAMP)"""
        )
        for i, (owner, cid, payload) in enumerate(
            [
                (11, 1, status()),
                (12, 2, status(12)),
                (11, 1, status(phase="Stopped")),
                (11, 1, status(gpu=False)),
                (13, 1, status(13)),
                (14, 1, status(14)),
                (11, 3, status()),
                (11, 4, status()),
                (15, 1, status(15)),
                (11, 1, status(12)),
                (11, 1, status(phase="NotReady")),
            ],
            1,
        ):
            await sql(
                "INSERT INTO gpu_instances VALUES (?,?,?,?,?,?,'type',NULL)",
                (i, f"run-{i}", "训练" if i == 1 else None, owner, payload, cid),
            )
        await sql(
            """CREATE TABLE workers (id INTEGER, name TEXT, ip TEXT, metrics_port INTEGER,
            cluster_id INTEGER, state TEXT, status JSON, deleted_at TIMESTAMP)"""
        )
        devices = [{"uuid": f"GPU-{i}", "index": i} for i in (3, 0)]
        await sql(
            "INSERT INTO workers VALUES (7,'node-a','192.0.2.7',10151,1,'READY',?,NULL)",
            (json.dumps({"gpu_devices": devices}),),
        )
    monkeypatch.setattr(board, "async_session", lambda: AsyncSession(engine))
    monkeypatch.setenv("GPUSTACK_OCCUPANCY_EXPORTERS", "192.0.2.7:10151")
    monkeypatch.setattr(board, "read_worker", AsyncMock(return_value={0: 75, 1: 0}))
    monkeypatch.setattr(board, "read_metrics", AsyncMock(return_value={}))
    board._samples.clear()
    yield engine
    board._samples.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_visible_students_only_and_public_fields(db):
    app = FastAPI()
    app.state.server_config = request().app.state.server_config
    app.include_router(v1_base_router, prefix="/v2")
    ctx = student(1, 3, 4)
    app.dependency_overrides[get_current_user] = lambda: ctx.user
    app.dependency_overrides[get_tenant_context] = lambda: ctx
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        res = await client.get("/v2/gpu-occupancy?owner_principal_id=12&cluster_id=2")
        assert res.status_code == 200, res.text
        assert res.headers["cache-control"] == "private, no-store"
        assert (await client.post("/v2/gpu-occupancy")).status_code == 405
    [item] = res.json()["instances"]
    cards = item.pop("cards")
    assert item == dict(
        instanceId=1, instanceName="训练", owner="张三", cluster="shared", node="node-a"
    )
    assert [c["index"] for c in cards] == [0, 3]
    assert [c["utilization"] for c in cards] == [0, 75]
    for card in cards:
        assert set(card) == {"model", "index", "utilization", "sampledAt"}
        assert card["model"] == "RTX 3090"
        assert card["sampledAt"].endswith("Z")
    board.read_worker.assert_awaited_once_with(7, "192.0.2.7", 10151)
    board.read_metrics.assert_not_awaited()


@pytest.mark.asyncio
async def test_cache_never_grants_access_or_retains_deleted_instance(db, monkeypatch):
    monkeypatch.setattr(board, "monotonic", lambda: 10.25)

    async def load(ctx):
        return (await board.get_gpu_occupancy(request(), Response(), ctx)).instances

    assert all(await asyncio.gather(*(load(student(1)) for _ in range(8))))
    board.read_worker.assert_awaited_once()
    assert await load(student()) == []
    async with db.begin() as conn:
        await conn.exec_driver_sql(
            "UPDATE gpu_instances SET deleted_at=CURRENT_TIMESTAMP WHERE id=1"
        )
    assert await load(student(1)) == []


@pytest.mark.asyncio
async def test_other_cluster_same_node_name_no_login_fallback_and_missing_reading(db):
    board.read_metrics.return_value = {
        "GPU-0": CardReading(60),
        "unassigned": CardReading(88),
    }
    [item] = (
        await board.get_gpu_occupancy(request(), Response(), student(2))
    ).instances
    assert item.owner is None
    assert item.instance_name == "run-2"
    assert [card.utilization for card in item.cards] == [60, None]
    assert all(card.model is None and card.sampled_at is None for card in item.cards)
    board.read_worker.assert_not_awaited()
    board.read_metrics.assert_awaited_once_with(
        2,
        "gpustack-user-12",
        "run-2",
        server_api_port=30080,
        cluster_registration_token="foreign",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope", ["org", "system", "admin", "api_key", "wrong_personal_id"]
)
async def test_only_personal_sessions(scope):
    ctx, req = student(1), request()
    if scope == "org":
        ctx.current_is_personal_scope = False
    elif scope == "system":
        ctx.user.kind = PrincipalType.SYSTEM
    elif scope == "admin":
        ctx.is_platform_admin = True
    elif scope == "api_key":
        req.state.api_key = object()
    else:
        ctx.current_principal_id = 11
    with pytest.raises(ForbiddenException):
        await board.get_gpu_occupancy(req, Response(), ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,uid", [(3, "GPU-3"), (1, "wrong")])
async def test_no_whole_device_value_for_slices_or_wrong_device(db, mode, uid):
    rows, workers = await board._running(student(1))
    [row] = rows
    card = row.status.allocations[0].accelerators[0]
    card.mode, card.id = mode, uid
    item = await board._project(row, workers[(1, "node-a")], 30080, tick=1)
    assert all(card.utilization is None for card in item.cards)
    board.read_worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_never_substitutes_old_values_for_failed_sample(db, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(board, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        board, "_samples", board.TTLCache(8, ttl=2, timer=lambda: clock[0])
    )
    original = board._running

    async def cold_start(ctx):
        if clock[0] == 0:
            clock[0] = 0.25
        return await original(ctx)

    monkeypatch.setattr(board, "_running", cold_start)
    board.read_worker.side_effect = [{0: 88, 1: 21}, {}, {1: 0}]
    for second, expected in enumerate([[21, 88], [None, None], [0, None]]):
        clock[0] = float(second)
        [item] = (
            await board.get_gpu_occupancy(request(), Response(), student(1))
        ).instances
        assert [card.utilization for card in item.cards] == expected
        assert [card.sampled_at is None for card in item.cards] == [
            value is None for value in expected
        ]
    assert board.read_worker.await_count == 3
