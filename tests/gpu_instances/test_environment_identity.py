from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack.api.exceptions import ForbiddenException, InvalidException
from gpustack.api.tenant import TenantContext
from gpustack.routes.gpu_instances import start_gpu_instance
from gpustack.schemas.gpu_instances import (
    GPUInstance,
    GPUInstanceCreate,
    GPUInstanceSpec,
    GPUInstanceStatus,
    GPUInstanceUpdate,
)
from gpustack.schemas.principals import Principal


def personal(uid):
    return TenantContext(
        Principal(id=uid), False, uid, None, {7}, current_is_personal_scope=True
    )


def instance(name):
    return GPUInstance(
        name=name,
        cluster_id=7,
        owner_principal_id=2,
        spec=GPUInstanceSpec(
            type_="cpu",
            image="common",
            env=[dict(name="LANG", value="C")],
            volume=dict(persistent={"name": "shared"}),
        ),
        status=GPUInstanceStatus(phase="Stopped"),
    )


def test_same_volume_and_same_image_have_independent_environments():
    a, b = instance("a"), instance("b")
    assert a.environment_id != b.environment_id
    for record in a, b:
        env = record.convert_to_kuberes()["spec"]["env"]
        assert env == [
            dict(name="LANG", value="C"),
            dict(name="GPUSTACK_ENVIRONMENT_ID", value=record.environment_id),
            dict(name="GPUSTACK_RUN_ID", value=record.run_id),
        ]
        assert len(record.spec.env) == 1
        assert UUID(record.environment_id).version == UUID(record.run_id).version == 4


@pytest.mark.parametrize("model", [GPUInstanceCreate, GPUInstanceUpdate])
@pytest.mark.parametrize("name", ["environmentId", "runId", "environment_id", "run_id"])
def test_only_server_assigns_ids(model, name):
    spec = dict(type="gpu", image="common")
    for payload in (
        {name: "foreign", "spec": spec},
        {"spec": {name: "foreign", **spec}},
    ):
        with pytest.raises(ValidationError, match="assigned by the server"):
            model.model_validate({"name": "a", **payload})


@pytest.mark.parametrize("name", ["GPUSTACK_ENVIRONMENT_ID", "GPUSTACK_RUN_ID"])
def test_reserved_environment(name):
    spec = dict(type="cpu", image="common", env=[dict(name=name, value="foreign")])
    with pytest.raises(ValidationError, match="reserved"):
        GPUInstanceCreate(name="a", spec=spec)
    legacy = instance("a")
    legacy.spec = GPUInstanceSpec(**spec, volume=dict(persistent={"name": "shared"}))
    assert "foreign" not in str(legacy.convert_to_kuberes()["spec"]["env"])


@pytest.mark.asyncio
async def test_start_rotates_only_the_accepted_run():
    db = create_async_engine("sqlite+aiosqlite://")
    try:
        async with db.begin() as conn:
            await conn.run_sync(GPUInstance.__table__.create)
        async with AsyncSession(db, expire_on_commit=False) as session:
            row = instance("test")
            session.add(row)
            await session.commit()
            identity, launch = row.environment_id, row.run_id
            with pytest.raises(ForbiddenException):
                await start_gpu_instance(session, personal(3), row.id)
            assert row.run_id == launch
            result = await start_gpu_instance(session, personal(2), row.id)
            assert result.model_dump(by_alias=True)["environmentId"] == identity
            assert result.run_id != launch
            with pytest.raises(InvalidException):
                await start_gpu_instance(session, personal(2), row.id)
            assert row.run_id == result.run_id
    finally:
        await db.dispose()


def test_migration_preserves_assigned_ids_and_downgrades(tmp_path):
    config = Config()
    url = f"sqlite:///{tmp_path / 'legacy.db'}"
    config.set_main_option("script_location", "gpustack:migrations")
    config.set_main_option("sqlalchemy.url", url)
    engine = sa.create_engine(url)
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE gpu_instances (id INTEGER PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO gpu_instances VALUES (1), (2)")
    command.stamp(config, "7db18c6f235a")

    def upgrade():
        command.upgrade(config, "bd310daa1874")
        with engine.begin() as db:
            return db.exec_driver_sql(
                "SELECT environment_id, run_id FROM gpu_instances ORDER BY id"
            ).all()

    result = upgrade()
    assert len({v for pair in result for v in pair if UUID(v).version == 4}) == 4
    command.stamp(config, "7db18c6f235a")
    assert result == upgrade()
    command.downgrade(config, "7db18c6f235a")
    assert [c["name"] for c in sa.inspect(engine).get_columns("gpu_instances")] == [
        "id"
    ]
    engine.dispose()
