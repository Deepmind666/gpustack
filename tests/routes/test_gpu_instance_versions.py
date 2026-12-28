from hashlib import sha256
from importlib import import_module
import json
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import pytest_asyncio
from sqlalchemy import inspect, update
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack.gpu_instances import versions as v
from gpustack.schemas.gpu_instances import GPUInstance, GPUInstanceVersion
from tests.routes import test_gpu_instances as instances

engine = instances.engine


RUN = v.Run(
    owner_principal_id=7,
    instance_id=12,
    environment_id="11111111111141118111111111111111",
    run_id="22222222222242228222222222222222",
)
IMAGE = dict(base_digest="sha256:" + "a" * 64, architecture="amd64")


class Receipt(v.AuthenticatedPublisher):
    def __init__(self, request, fail=False, **changes):
        data = request.model_dump(exclude_none=True)
        if fail:
            data.update(status="failed", error_code="unavailable")
        else:
            data["content_digest"] = "sha256:" + sha256(b"").hexdigest()
            blob = json.dumps(data, separators=(",", ":")).encode()
            data.update(
                status="ready", manifest_digest="sha256:" + sha256(blob).hexdigest()
            )
        self.data = {**data, **changes}

    def verified_result(self, cluster_id, request):
        if cluster_id != 2:
            raise PermissionError
        return self.data


def migrate(conn, up):
    migration = import_module(
        "gpustack.migrations.versions.2026_12_28_1300-d75f9d01ce28_gpu_instance_versions"
    )
    with Operations.context(MigrationContext.configure(conn)):
        for _ in range(2):
            (migration.upgrade if up else migration.downgrade)()
        assert inspect(conn).has_table("gpu_instance_versions") == up


@pytest_asyncio.fixture
async def db(engine):
    await instances._seed(engine, phase="Ready")
    async with engine.begin() as conn:
        await conn.execute(
            update(GPUInstance).values(
                id=12,
                owner_principal_id=7,
                creator_id=7,
                environment_id=RUN.environment_id,
                run_id=RUN.run_id,
            )
        )
        await conn.run_sync(migrate, True)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
    async with engine.begin() as conn:
        await conn.run_sync(migrate, False)


@pytest.mark.asyncio
async def test_verified_chain(db, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(v, "uuid4", lambda: UUID("33333333333343338333333333333333"))
        req = await v.begin_save(db, RUN, **IMAGE)
    await db.commit()
    assert await v.begin_save(db, RUN, **IMAGE) == req
    receipt = Receipt(req)
    expected = "sha256:2448cec282e479129b39fe63e13324f46fda945d3faf1fc15fa0ed5411d67d65"
    assert receipt.data["manifest_digest"] == expected
    assert await v.confirm_save(db, req, receipt) == "ready"
    await db.commit()
    saved = await db.get(GPUInstanceVersion, 12, populate_existing=True)
    assert saved.head == receipt.data and saved.confirmed_at
    with pytest.raises(ValueError):
        await v.confirm_save(db, req, Receipt(req, fail=True))
    run = RUN.model_copy(update={"run_id": uuid4().hex})
    await db.exec(update(GPUInstance).values(run_id=run.run_id))
    await db.commit()
    child = await v.begin_save(db, run, **IMAGE)
    assert child.version == 2 and child.parent_digest == receipt.data["manifest_digest"]
    forged = child.model_copy(update={"parent_digest": IMAGE["base_digest"]})
    with pytest.raises(ValueError):
        await v.confirm_save(db, child, Receipt(forged))
    assert await v.confirm_save(db, child, Receipt(child, fail=True)) == "failed"
    await db.commit()
    failure = await db.get(GPUInstanceVersion, 12, populate_existing=True)
    assert failure.head == receipt.data
    assert (failure.save_state, failure.error_code) == ("failed", "unavailable")
    retry = await v.begin_save(db, run, **IMAGE)
    assert retry.request_id != child.request_id and retry.version == 2
    with pytest.raises(ValueError):
        await v.confirm_save(db, child, Receipt(child))
    assert await v.confirm_save(db, retry, Receipt(retry)) == "ready"
    assert (await db.get(GPUInstanceVersion, 12, populate_existing=True)).version == 2


@pytest.mark.asyncio
async def test_only_correlated_authenticated_results_advance(db):
    req = await v.begin_save(db, RUN, **IMAGE)
    await db.commit()
    with pytest.raises(PermissionError):
        await v.confirm_save(db, req, Receipt(req).data)
    for change in (
        dict(owner_principal_id=9),
        dict(instance_id=13),
        dict(environment_id=uuid4().hex),
        dict(run_id=uuid4().hex),
        dict(version=True),
        dict(request_id=uuid4().hex),
        dict(path="private"),
        dict(error_code="unexpected"),
    ):
        with pytest.raises(ValueError):
            await v.confirm_save(db, req, Receipt(req, fail=True, **change))
    with pytest.raises(ValueError):
        await v.confirm_save(db, req, Receipt(req, content_digest=IMAGE["base_digest"]))
    await v.confirm_save(db, req, Receipt(req))
    await db.rollback()
    assert (await db.get(GPUInstanceVersion, 12)).save_state == "pending"
    for change in (
        dict(cluster_id=3),
        dict(owner_principal_id=9),
        dict(run_id=uuid4().hex),
    ):
        await db.exec(update(GPUInstance).values(**change))
        with pytest.raises((PermissionError, ValueError)):
            await v.confirm_save(db, req, Receipt(req))
        await db.rollback()
    assert (await db.get(GPUInstanceVersion, 12)).head is None
