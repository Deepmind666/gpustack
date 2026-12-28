import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack import envs
from gpustack.api import tenant
from gpustack.api.exceptions import (
    ConflictException,
    ForbiddenException,
    ServiceUnavailableException,
    register_handlers,
)
from gpustack.routes import personal_work_volumes as routes, users
from gpustack.schemas.cluster_access import ClusterAccess
from gpustack.schemas.clusters import Cluster
from gpustack.schemas.gpu_instance_persistent_volume_types import (
    GPUInstancePersistentVolumeType as VolumeType,
)
from gpustack.schemas.gpu_instance_persistent_volumes import (
    GPUInstancePersistentVolume as Volume,
    GPUInstancePersistentVolumeSpec,
    PersonalVolumeBinding as Binding,
)
from gpustack.schemas.gpu_instances import GPUInstance
from gpustack.schemas.principals import Principal, PrincipalMembership
from gpustack.server.db import get_session


def personal(uid=1):
    return tenant.TenantContext(
        Principal(id=uid, name=f"user-{uid}"),
        False,
        uid,
        None,
        {10},
        current_is_personal_scope=True,
    )


def volume(vid, uid=1):
    return Volume(
        id=vid,
        name=f"vol-{vid}",
        owner_principal_id=uid,
        creator_id=uid,
        persistent_volume_type_id=5,
        spec=GPUInstancePersistentVolumeSpec(type_="storage"),
    )


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    monkeypatch.setattr(envs, "PERSONAL_WORK_VOLUME_TYPES", {10: 5, 20: 5})
    monkeypatch.setattr(
        tenant, "get_authenticated_principal_id", AsyncMock(return_value=30)
    )
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/db")
    async with engine.begin() as conn:
        for model in (
            Principal,
            PrincipalMembership,
            Cluster,
            ClusterAccess,
            VolumeType,
            Volume,
            GPUInstance,
            Binding,
        ):
            await conn.run_sync(model.__table__.create)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add_all(
            [
                personal().user,
                personal(2).user,
                Principal(id=3, kind="org", name="storage-org"),
                Cluster(id=10, owner_principal_id=3, name="cluster"),
                Cluster(id=20, owner_principal_id=3, name="other"),
                ClusterAccess(principal_id=30, cluster_id=10),
                VolumeType(id=5, owner_principal_id=3, name="storage", spec={}),
            ]
        )
        await session.commit()
        yield session
    await engine.dispose()


async def allocate(db, uid=1, vid=None):
    return await routes.allocate_work_volume(
        db, personal(uid), 10, routes.WorkVolumeRequest(volume_id=vid), [str(uid)]
    )


@pytest.mark.asyncio
async def test_signup_and_pending_registration(db, monkeypatch):
    monkeypatch.setattr(
        users, "_default_request_priority_class_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(users, "_to_user_public", AsyncMock())
    await users.create_user(db, users.UserCreate(username="new-user", source="OIDC"))
    job = (await db.exec(select(Binding))).one()
    pv = (await db.exec(select(Volume))).one()
    assert job.cluster_id == 10 and job.persistent_volume_id == pv.id
    assert pv.owner_principal_id == pv.creator_id == job.owner_principal_id
    assert pv.status.phase == "Ready" and pv.persistent_volume_type_id == 5
    db.add(Binding(owner_principal_id=1, cluster_id=10))
    await db.commit()
    for _ in range(2):
        await routes.initialize_work_volumes(db, personal().user)
    assert (await routes.get_work_volume(db, personal(), 10)).state == "bound"
    assert await Volume.count(db) == 2


@pytest.mark.asyncio
async def test_concurrent_registration_and_restart(db):
    async def register():
        async with AsyncSession(db.bind, expire_on_commit=False) as session:
            return await allocate(session)

    results = await asyncio.gather(*(register() for _ in range(4)))
    assert results == [await register()] * 4
    assert await Volume.count(db) == 1
    assert (await allocate(db, 2)).volume_id != results[0].volume_id


@pytest.mark.asyncio
async def test_lost_ack_and_failure_before_commit(db, monkeypatch):
    create, commit = Volume.create, db.commit

    async def interrupt(*args, **kwargs):
        await create(*args, **kwargs)
        raise TimeoutError()

    with monkeypatch.context() as mp:
        mp.setattr(Volume, "create", interrupt)
        with pytest.raises(ServiceUnavailableException):
            await allocate(db)
    assert await Volume.count(db) == 0
    assert (await routes.get_work_volume(db, personal(), 10)).state == "pending"

    async def lost_reply():
        await commit()
        if await Volume.count(db):
            raise TimeoutError()

    with monkeypatch.context() as mp:
        mp.setattr(db, "commit", lost_reply)
        result = await allocate(db)
    assert result == await allocate(db)
    assert result.state == "bound" and await Volume.count(db) == 1


@pytest.mark.asyncio
async def test_confirm_primary_preserves_running_mount_and_other_account(db):
    db.add_all([volume(7), volume(8), volume(9, 2)])
    db.add(
        GPUInstance(
            owner_principal_id=1,
            name="running",
            cluster_id=10,
            persistent_volume_id=7,
            spec={
                "type_": "gpu",
                "image": "test",
                "volume": {"persistent": {"name": "vol-7"}},
            },
            status={"phase": "Ready"},
        )
    )
    await db.commit()
    rows = text("SELECT * FROM gpu_instances")
    before = (await db.exec(rows)).all()
    with pytest.raises(ConflictException):
        await allocate(db)
    pending = await routes.get_work_volume(db, personal(), 10)
    assert (
        pending.candidates == [7, 8] and pending.error_code == "confirmation_required"
    )
    with pytest.raises(ConflictException):
        await allocate(db, vid=9)
    assert (await allocate(db, vid=8)).volume_id == 8
    with pytest.raises(ConflictException):
        await allocate(db, vid=7)
    with pytest.raises(ConflictException):
        await allocate(db, 2)
    assert (await allocate(db, 2, 9)).volume_id == 9
    assert (await db.exec(rows)).all() == before and await Volume.count(db) == 3


@pytest.mark.asyncio
async def test_scope_storage_and_actor(db):
    app = FastAPI()
    register_handlers(app)
    app.include_router(routes.router)
    ctx = personal()
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[tenant.get_tenant_context] = lambda: ctx
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        header = "X-GPUStack-Expected-Actor"
        assert (
            await client.post("/10", json={}, headers={header: "2"})
        ).status_code == 412
        client.headers[header] = "1"
        assert (
            await client.post("/10", json={"owner_principal_id": 2})
        ).status_code == 422
        assert (await client.post("/20", json={})).status_code == 404
        ctx.current_is_personal_scope = False
        assert (await client.post("/10", json={})).status_code == 403
    assert not (await db.exec(select(Binding))).all()
    other = volume(7)
    other.persistent_volume_type_id = 6
    db.add(other)
    await db.commit()
    with pytest.raises(ConflictException):
        await allocate(db, vid=7)
    assert await Volume.count(db) == 1
    (await db.get(Principal, 2)).is_active = False
    await db.commit()
    with pytest.raises(ForbiddenException):
        await allocate(db, 2)
    assert not await db.get(Binding, (2, 10))
