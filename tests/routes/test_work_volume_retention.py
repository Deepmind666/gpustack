from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack import envs
from gpustack.api import tenant
from gpustack.api.exceptions import ConflictException, register_handlers
from gpustack.gpu_instances.controllers import GPUInstanceController
from gpustack.gpu_instances.personal_volumes import register
from gpustack.routes import gpu_instance_persistent_volumes as volumes
from gpustack.routes import gpu_instances as instances, users
from gpustack.schemas.clusters import Cluster, GpuInstanceOptions, K8sOptions
from gpustack.schemas.gpu_instance_persistent_volumes import (
    GPUInstancePersistentVolume as Volume,
    PersonalVolumeBinding as Binding,
)
from gpustack.schemas.gpu_instance_types import GPUInstanceType, GPUInstanceTypeSpec
from gpustack.schemas.gpu_instances import GPUInstance, GPUInstanceStatus
from gpustack.schemas.principals import Principal
from gpustack.server.db import get_session

VOLUMES = "/v2/gpu-instance-persistent-volumes"
INSTANCES = "/v2/gpu-instances"
SPEC = {"type": "gpu", "image": "busybox", "volume": {"persistent": {"name": "work"}}}


def personal(uid=1):
    return tenant.TenantContext(
        Principal(id=uid), False, uid, None, {10}, current_is_personal_scope=True
    )


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        models = Principal, Cluster, GPUInstanceType, Volume, Binding, GPUInstance
        for model in models:
            await conn.run_sync(model.__table__.create)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add_all(
            [
                Principal(id=1, name="first"),
                Principal(id=2, name="peer"),
                Cluster(
                    id=10,
                    name="cluster",
                    owner_principal_id=3,
                    k8s_options=K8sOptions(gpu_instance_options=GpuInstanceOptions()),
                ),
                GPUInstanceType(
                    cluster_id=10, name="gpu", spec=GPUInstanceTypeSpec(), snapshot="v1"
                ),
            ]
        )
        for vid, name in enumerate(["work", "extra"], 1):
            session.add(
                Volume(
                    id=vid,
                    name=name,
                    owner_principal_id=1,
                    creator_id=1,
                    persistent_volume_type_id=5,
                    spec={"type": "storage"},
                )
            )
        await session.commit()
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def api(db):
    app = FastAPI()
    register_handlers(app)
    app.include_router(volumes.router, prefix=VOLUMES)
    app.include_router(instances.router, prefix=INSTANCES)

    async def transaction():
        async with AsyncSession(db.bind, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_session] = transaction
    app.dependency_overrides[tenant.get_tenant_context] = personal
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.asyncio
async def test_bound_volume_survives_stop_delete_and_rebuild(api, db):
    await register(db, personal(), 10, 1)
    await db.commit()
    volume = VOLUMES + "/1"
    assert (await api.delete(volume + "?uid=2")).status_code == 403
    assert (await api.put(volume, json={"owner_principal_id": 2})).status_code == 422
    assert (await api.delete(volume)).status_code == 409
    request = {"name": "test", "clusterId": 10, "spec": SPEC}
    created = await api.post(INSTANCES, json=request)
    assert created.status_code == 200, created.text
    row = await db.get(GPUInstance, created.json()["id"])
    assert row.persistent_volume_id == 1
    row.status = GPUInstanceStatus(phase="Ready")
    await db.commit()
    path = f"{INSTANCES}/{row.id}"
    assert (await api.delete(path + "?uid=2")).status_code == 403
    assert (await api.put(path + "/stop")).status_code == 202
    await db.refresh(row)
    assert row.status.phase == "Stopping"
    row.status = GPUInstanceStatus(phase="Stopped")
    await db.commit()
    assert (await api.delete(path)).status_code == 202
    await db.refresh(row)
    assert row.is_deleting()
    controller = GPUInstanceController(SimpleNamespace(get_api_port=lambda: 80))
    await controller._release_row(db, row)
    assert await GPUInstance.count(db) == 0
    assert (await api.delete(volume)).status_code == 409
    rebuilt = await api.post(INSTANCES, json=request)
    assert rebuilt.status_code == 200, rebuilt.text
    assert (await db.get(GPUInstance, rebuilt.json()["id"])).persistent_volume_id == 1
    assert (await db.get(Binding, (1, 10))).persistent_volume_id == 1
    assert await Volume.count(db) == 2 and not (await db.get(Volume, 1)).is_deleting()


@pytest.mark.asyncio
async def test_review_detached_candidates_and_clear_legacy_policy(api, db, monkeypatch):
    monkeypatch.setattr(envs, "PERSONAL_WORK_VOLUME_TYPES", {10: 5})
    template = dict(name="work", spec={"type": "storage"}, releaseWithInstance=True)
    spec = {**SPEC, "volume": {"persistentTemplate": template}}
    row = GPUInstance(
        id=8,
        name="old",
        owner_principal_id=1,
        creator_id=1,
        cluster_id=10,
        persistent_volume_id=1,
        spec=spec,
        status={"phase": "Stopped"},
    )
    db.add(row)
    await db.commit()
    await register(db, personal(), 10, 1)
    await db.commit()
    assert (await api.delete(VOLUMES + "/2")).status_code == 409
    path = INSTANCES + "/8"
    rejected = await api.delete(path)
    assert rejected.status_code == 409
    assert rejected.json()["details"]["code"] == "legacy_release_policy"
    template["releaseWithInstance"] = False
    assert (await api.put(path, json={"spec": spec})).status_code == 200
    await db.refresh(row)
    assert not row.spec.volume.persistent_template.release_with_instance
    assert row.persistent_volume_id == 1 and row.is_stopped()
    assert (await api.delete(path)).status_code == 202
    assert (await api.delete(VOLUMES + "/1")).status_code == 409


@pytest.mark.asyncio
async def test_deactivation_freezes_new_access_and_account_removal(
    api, db, monkeypatch
):
    await register(db, personal(), 10, 1)
    request = {"name": "new", "clusterId": 10, "spec": SPEC}
    created = await api.post(INSTANCES, json=request)
    row = await db.get(GPUInstance, created.json()["id"])
    user = await db.get(Principal, 1)
    row.status = GPUInstanceStatus(phase="Stopped")
    user.is_active = False
    await db.commit()
    assert (await api.put(f"{INSTANCES}/{row.id}/start")).status_code == 403
    assert (await api.post(INSTANCES, json=request)).status_code == 403
    assert await GPUInstance.count(db) == 1
    row.status = GPUInstanceStatus(phase="Ready")
    await db.commit()
    edit = {**SPEC, "sshPublicKeys": [{"name": "test"}]}
    assert (
        await api.put(f"{INSTANCES}/{row.id}", json={"spec": edit})
    ).status_code == 403
    monkeypatch.setattr(users.UserService, "get_by_id", AsyncMock(return_value=user))
    remove = AsyncMock()
    monkeypatch.setattr(users.UserService, "delete", remove)
    with pytest.raises(ConflictException):
        await users.delete_user(db, 1)
    remove.assert_not_awaited()
    assert await db.get(Binding, (1, 10))
    assert (await api.delete(VOLUMES + "/1")).status_code == 409
