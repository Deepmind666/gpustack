from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from importlib import import_module
import json
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import Response
import pytest
import pytest_asyncio
from sqlalchemy import inspect, update
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack.api.exceptions import NotFoundException
from gpustack.api.tenant import TenantContext
from gpustack.gpu_instances import versions as v
from gpustack.routes.gpu_instances import get_environment_version
from gpustack.schemas.gpu_instances import GPUInstance, GPUInstanceVersion
from gpustack.schemas.principals import Principal, PrincipalType
from tests.routes import test_gpu_instances as instances

engine = instances.engine


RUN = v.Run(
    owner_principal_id=7,
    instance_id=12,
    environment_id="11111111111141118111111111111111",
    run_id="22222222222242228222222222222222",
)
IMAGE = dict(base_digest="sha256:" + "a" * 64, architecture="amd64")


async def read(db, ctx, instance_id):
    return await get_environment_version(db, ctx, instance_id, Response())


def _personal(user_id):
    return TenantContext(
        Principal(id=user_id, name=f"student-{user_id}", kind=PrincipalType.USER),
        False,
        user_id,
        None,
        current_is_personal_scope=True,
    )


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
async def test_verified_chain_and_private_summary(db, monkeypatch):
    user = _personal(7)
    assert (await read(db, user, 12)).save_state == "none"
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
    row = await db.get(GPUInstanceVersion, 12, populate_existing=True)
    assert row.head == receipt.data and row.confirmed_at
    saved = await read(db, user, 12)
    assert saved.confirmed_at and saved.version == 1
    keys = saved.model_dump(by_alias=True).keys()
    assert keys == {"saveState", "version", "confirmedAt", "errorCode"}
    admin = replace(_personal(9), is_platform_admin=True, current_principal_id=None)
    assert await read(db, admin, 12) == saved
    service = _personal(7)
    service.user.kind = PrincipalType.SYSTEM
    peer = replace(admin, current_principal_id=7, current_is_personal_scope=False)
    for ctx in (_personal(9), service, peer, replace(peer, is_platform_admin=False)):
        with pytest.raises(NotFoundException):
            await read(db, ctx, 12)
    with pytest.raises(ValueError):
        await v.confirm_save(db, req, Receipt(req, fail=True))
    run = RUN.model_copy(update={"run_id": uuid4().hex})
    await db.exec(update(GPUInstance).values(run_id=run.run_id))
    await db.commit()
    assert (await read(db, user, 12)).save_state == "none"
    child = await v.begin_save(db, run, **IMAGE)
    assert child.version == 2 and child.parent_digest == receipt.data["manifest_digest"]
    forged = child.model_copy(update={"parent_digest": IMAGE["base_digest"]})
    with pytest.raises(ValueError):
        await v.confirm_save(db, child, Receipt(forged))
    assert await v.confirm_save(db, child, Receipt(child, fail=True)) == "failed"
    await db.commit()
    row = await db.get(GPUInstanceVersion, 12, populate_existing=True)
    assert row.head == receipt.data
    assert (row.save_state, row.error_code) == ("failed", "unavailable")
    failure = await read(db, user, 12)
    assert failure == saved.model_copy(
        update={"save_state": "failed", "error_code": "unavailable"}
    )
    retry = await v.begin_save(db, run, **IMAGE)
    assert retry.request_id != child.request_id and retry.version == 2
    with pytest.raises(ValueError):
        await v.confirm_save(db, child, Receipt(child))
    assert await v.confirm_save(db, retry, Receipt(retry)) == "ready"
    assert (await db.get(GPUInstanceVersion, 12, populate_existing=True)).version == 2
    assert (await read(db, user, 12)).version == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_run", [False, True], ids=["current", "previous"])
@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("parent_digest", IMAGE["base_digest"]),
        ("version", 3),
        ("head", None),
        ("save_state", "exploded"),
        ("error_code", "boom"),
    ],
)
async def test_damaged_version_is_unavailable(db, previous_run, field, bad_value):
    owner = _personal(7)
    admin = replace(_personal(9), is_platform_admin=True, current_principal_id=None)
    request = await v.begin_save(db, RUN, **IMAGE)
    assert await v.confirm_save(db, request, Receipt(request)) == "ready"
    if previous_run:
        await db.exec(update(GPUInstance).values(run_id=uuid4().hex))
    await db.commit()
    saved = await read(db, owner, 12)
    assert saved.version == 1 and saved.confirmed_at
    assert saved.save_state == ("none" if previous_run else "ready")

    await db.exec(
        update(GPUInstanceVersion)
        .where(GPUInstanceVersion.instance_id == 12)
        .values({field: bad_value})
    )
    await db.commit()
    row = await db.get(GPUInstanceVersion, 12, populate_existing=True)
    damaged = row.model_dump()
    assert damaged[field] == bad_value
    for ctx in (owner, admin):
        assert await read(db, ctx, 12) == v.VersionSummary()
    row = await db.get(GPUInstanceVersion, 12, populate_existing=True)
    assert row.model_dump() == damaged
    with pytest.raises(ValueError):
        await v.confirm_save(db, request, Receipt(request))


@pytest.mark.asyncio
async def test_a_deleted_instance_hides_the_ledger_from_every_caller(db):
    user = _personal(7)
    admin = replace(_personal(9), is_platform_admin=True, current_principal_id=None)
    req = await v.begin_save(db, RUN, **IMAGE)
    assert await v.confirm_save(db, req, Receipt(req)) == "ready"
    await db.commit()
    await db.exec(
        update(GPUInstance)
        .where(GPUInstance.id == 12)
        .values(deleted_at=datetime.now(timezone.utc))
    )
    await db.commit()
    for ctx in (user, admin, _personal(9)):
        with pytest.raises(NotFoundException):
            await read(db, ctx, 12)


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
    assert (await read(db, _personal(7), 12)).save_state == "pending"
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
