from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel, select

from gpustack.api.auth import SESSION_COOKIE_NAME
from gpustack.api.exceptions import register_handlers
from gpustack.routes.routes import api_router
from gpustack.schemas.cluster_access import ClusterAccess
from gpustack.schemas.clusters import Cluster, GpuInstanceOptions, K8sOptions
from gpustack.schemas.gpu_instance_ssh_public_keys import GPUInstanceSSHPublicKey
from gpustack.schemas.gpu_instance_templates import GPUInstanceTemplate
from gpustack.schemas.gpu_instance_types import GPUInstanceType, GPUInstanceTypeSpec
from gpustack.schemas.gpu_instances import GPUInstance
from gpustack.schemas import principals
from gpustack.schemas.principals import (
    AUTHENTICATED_PRINCIPAL_NAME,
    Principal,
    PrincipalMembership,
)
from gpustack.schemas.request_priority_classes import RequestPriorityClass
from gpustack.schemas.revoked_sessions import RevokedSession
from gpustack.schemas.user_passwords import UserPassword
from gpustack.schemas.workers import Worker
from gpustack.security import JWTManager, generate_secret_key
from gpustack.server import db


@pytest.mark.asyncio
async def test_personal_creates_check_authenticated_actor_before_writing(monkeypatch):
    models = (
        Principal,
        PrincipalMembership,
        RequestPriorityClass,
        UserPassword,
        RevokedSession,
        Cluster,
        ClusterAccess,
        Worker,
        GPUInstanceType,
        GPUInstance,
        GPUInstanceSSHPublicKey,
        GPUInstanceTemplate,
    )
    engine = create_async_engine("sqlite+aiosqlite://")
    monkeypatch.setattr(db, "engine", engine, raising=False)
    monkeypatch.setattr(principals, "_AUTHENTICATED_PRINCIPAL_ID", None)
    monkeypatch.setattr(principals, "_AUTHENTICATED_PRINCIPAL_ID_INITIALIZED", False)
    app = FastAPI()
    app.state.server_config = SimpleNamespace()
    app.state.jwt_manager = JWTManager(generate_secret_key())
    register_handlers(app)
    app.include_router(api_router)
    header = "X-GPUStack-Expected-Actor"

    def as_user(client, username):
        client.cookies.set(
            SESSION_COOKIE_NAME, app.state.jwt_manager.create_jwt_token(username)
        )

    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                SQLModel.metadata.create_all,
                tables=[model.__table__ for model in models],
            )
        async with db.async_session() as session:
            session.add_all(
                [
                    Principal(id=1, name="student-a", kind="user"),
                    Principal(id=2, name="student-b", kind="user"),
                    Principal(id=3, name="administrator", kind="user", is_admin=True),
                    Principal(id=4, name=AUTHENTICATED_PRINCIPAL_NAME, kind="group"),
                    Cluster(
                        id=1,
                        name="test-cluster",
                        owner_principal_id=1,
                        k8s_options=K8sOptions(
                            gpu_instance_options=GpuInstanceOptions()
                        ),
                    ),
                    GPUInstanceType(
                        cluster_id=1,
                        name="cpu",
                        spec=GPUInstanceTypeSpec(),
                        snapshot="s",
                    ),
                ]
            )
            await session.commit()

        payloads = (
            (
                "gpu-instances",
                GPUInstance,
                {
                    "clusterId": 1,
                    "spec": {
                        "type": "cpu",
                        "image": "example.invalid/cpu",
                        "volume": {"ephemeral": {"capacity": "5Gi"}},
                    },
                },
            ),
            (
                "gpu-instance-ssh-public-keys",
                GPUInstanceSSHPublicKey,
                {"spec": {"data": "test-key"}},
            ),
            (
                "gpu-instance-templates",
                GPUInstanceTemplate,
                {"spec": {"image": "example.invalid/cpu"}},
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test.invalid"
        ) as client:
            as_user(client, "student-a")
            profile = await client.get("/v2/users/me")
            assert profile.status_code == 200 and profile.headers[header] == "supported"
            expected = str(profile.json()["id"])
            for path, model, fields in payloads:
                body = dict(fields, name="workbench", owner_principal_id=1)
                for changed in ("student-b", "administrator"):
                    as_user(client, changed)
                    denied = await client.post(
                        f"/v2/{path}", headers={header: expected}, json=body
                    )
                    assert denied.status_code == 412, denied.text
                async with db.async_session() as session:
                    assert not (await session.exec(select(model))).all()

                as_user(client, "student-a")
                accepted = await client.post(
                    f"/v2/{path}", headers={header: expected}, json=body
                )
                assert accepted.status_code == 200, accepted.text
                native = await client.post(
                    f"/v2/{path}", json={**body, "name": "native"}
                )
                assert native.status_code == 200, native.text
                async with db.async_session() as session:
                    rows = (await session.exec(select(model))).all()
                    assert {row.name for row in rows} == {"workbench", "native"}
                    assert all(
                        row.owner_principal_id == row.creator_id == 1 for row in rows
                    )
    finally:
        await engine.dispose()
