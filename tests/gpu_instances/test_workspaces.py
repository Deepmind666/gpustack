"""Local SQL fixture with a worker boundary that can lose its create response."""

import json
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack.gpu_instances import workspaces as ws
from gpustack.schemas.gpu_instances import GPUInstance
from gpustack.schemas.principals import Principal, PrincipalType


@pytest_asyncio.fixture
async def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("GPUSTACK_PERSONAL_WORK_CLUSTER_ID", "7")
    monkeypatch.setenv("GPUSTACK_PERSONAL_WORK_TYPE_ID", "4")
    monkeypatch.setenv("GPUSTACK_PERSONAL_WORK_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr(ws, "personal_cluster_ids", AsyncMock(return_value={7}))
    ops = AsyncMock()
    ops.__aenter__.return_value = ops
    monkeypatch.setattr(ws, "client", lambda *args: ops)
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        for model in (
            Principal,
            ws.Cluster,
            ws.Storage,
            ws.Volume,
            ws.Binding,
            GPUInstance,
        ):
            await conn.run_sync(model.__table__.create)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add_all(
            [
                Principal(id=i, name=f"student-{i}", kind=PrincipalType.USER)
                for i in [1, 2]
            ]
        )
        session.add(
            ws.Cluster(
                id=7,
                owner_principal_id=3,
                name="test",
                k8s_options={"gpuInstanceOptions": {}},
            )
        )
        storage = ws.Storage(
            id=4,
            name="nfs",
            owner_principal_id=3,
            spec={"nfs": {"server": "storage", "share": "/personal"}},
        )
        session.add(storage)
        await session.commit()
        await session.refresh(storage)
        actual = {"spec": ws.spec_persistent_volume_type(storage, "user-1")}
        ops.create_persistent_volume_type.return_value = actual
        ops.read_persistent_volume_type.return_value = actual
        ops.read_persistent_volume.return_value = dict(
            metadata=dict(
                uid="claim-1", name="kb310-c7-u1", namespace="gpustack-user-1"
            ),
            spec=dict(type="gpustack.user-1.nfs", accessMode="ReadWriteMany"),
            status=dict(phase="Available"),
        )
        yield session, ws.configured(), ops
    await engine.dispose()


@pytest.mark.asyncio
async def test_allocation_retries_same_volume_after_lost_response(workspace):
    s, policy, ops = workspace
    await ws.reserve_on_signup(s, await s.get(Principal, 1))
    await s.commit()
    ops.create_persistent_volume.side_effect = [TimeoutError, {}]
    with pytest.raises(TimeoutError):
        await ws.provision(s, 1, policy, 80)
    before = (await s.exec(select(ws.Volume))).one()
    assert before.status.phase == "Pending"
    s.expunge_all()
    for _ in range(2):
        await ws.provision(s, 1, policy, 80)
    after = (await s.exec(select(ws.Volume))).one()
    assert (
        before.id == after.id == (await s.get(ws.Binding, (1, 7))).persistent_volume_id
    )
    assert after.status.phase == "Ready"
    assert ops.create_persistent_volume.await_count == 2
    assert (
        ops.create_persistent_volume.await_args.kwargs["spec"]["accessMode"]
        == "ReadWriteMany"
    )


@pytest.mark.asyncio
async def test_explicit_legacy_choice_checks_owner_and_worker_uid(workspace):
    s, policy, ops = workspace
    for vid, owner in [(10, 1), (11, 1), (20, 2)]:
        s.add(
            ws.Volume(
                id=vid,
                owner_principal_id=owner,
                name=f"old-{vid}",
                persistent_volume_type_id=4,
                spec=ws.Spec(type_="nfs"),
            )
        )
    await s.commit()
    ops.read_persistent_volume.return_value["metadata"]["name"] = "old-11"
    path = policy.directory / "choice-7-1.json"
    await ws.provision(s, 1, policy, 80)
    assert not await s.get(ws.Binding, (1, 7))
    for vid, uid in [(20, "claim-1"), (11, "old"), (11, "claim-1")]:
        path.write_text(
            json.dumps(
                dict(
                    cluster_id=7,
                    owner_principal_id=1,
                    volume_id=vid,
                    volume_name=f"old-{vid}",
                    volume_type_id=4,
                    pvc_uid=uid,
                )
            )
        )
        await ws.provision(s, 1, policy, 80)
        slot = await s.get(ws.Binding, (1, 7))
        if vid != 11 or uid != "claim-1":
            assert not slot
    assert slot.persistent_volume_id == 11
    assert len((await s.exec(select(ws.Volume))).all()) == 3
    ops.create_persistent_volume.assert_not_called()


@pytest.mark.asyncio
async def test_inactive_or_ungranted_account_is_skipped(workspace):
    s, policy, ops = workspace
    student = await s.get(Principal, 1)
    student.is_active = False
    await s.commit()
    await ws.provision(s, 1, policy, 80)
    ws.personal_cluster_ids.return_value = set()
    await ws.provision(s, 2, policy, 80)
    assert not (await s.exec(select(ws.Binding))).all()
    ops.create_persistent_volume.assert_not_called()
