"""Whole-card API validation, tenant boundaries and live main-container readback."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack.api import exceptions as errors
from gpustack.api.tenant import TenantContext
from gpustack.gpu_instances.resources import validate_resources
from gpustack.routes import gpu_instances as routes
from gpustack.schemas.clusters import GpuInstanceOptions, K8sOptions
from gpustack.schemas.gpu_instance_types import GPUInstanceType, GPUInstanceTypeSpec
from gpustack.schemas import gpu_instances as gi
from gpustack.schemas.principals import PrincipalType

POOL = GPUInstanceTypeSpec(
    acceleratable=True, unitResources={"cpu": "12000m", "ram": "48Gi"}
)
DESIRED = {"accelerator": "2", "cpu": "16", "ram": "64Gi"}


def personal(uid):
    return TenantContext(
        user=SimpleNamespace(id=uid, kind=PrincipalType.USER),
        current_principal_id=uid,
        current_is_personal_scope=True,
        is_platform_admin=False,
        org_role=None,
        accessible_cluster_ids={2},
    )


@pytest_asyncio.fixture
async def session(monkeypatch):
    cluster = SimpleNamespace(
        id=2,
        deleted_at=None,
        owner_principal_id=9,
        registration_token="test",
        k8s_options=K8sOptions(gpu_instance_options=GpuInstanceOptions()),
    )
    monkeypatch.setattr(routes.Cluster, "one_by_id", AsyncMock(return_value=cluster))
    monkeypatch.setattr(
        routes.Principal, "one_by_id", AsyncMock(return_value=personal(1).user)
    )
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(gi.GPUInstance.__table__.create)
        await conn.run_sync(GPUInstanceType.__table__.create)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        s.add(
            GPUInstanceType(cluster_id=2, name="pool", spec=POOL, snapshot="sha1:pool")
        )
        await s.commit()
        yield s
    await engine.dispose()


def create_input(**overrides):
    spec = gi.GPUInstanceSpec(
        type_="pool",
        image="busybox",
        resources={**DESIRED, **overrides},
        volume={"ephemeral": {}},
    )
    return gi.GPUInstanceCreate(name="work", cluster_id=2, spec=spec)


@pytest.mark.parametrize(
    "field,values",
    [
        ("accelerator", ("0", "1.5", "-1", "9999999999")),
        ("acceleratorSlicedMemoryPercentage", (100,)),
        ("acceleratorPartitionedProfile", ("profile",)),
        ("cpu", ("25", "500m")),
        ("ram", ("0Gi", "64G", "97Gi", "1.5Gi")),
    ],
)
def test_validate_resources(field, values):
    for value in values:
        with pytest.raises(errors.InvalidException):
            validate_resources(create_input(**{field: value}).spec.resources, POOL)


def test_independent_defaults():
    for field in ("cpu", "ram"):
        validate_resources(create_input(**{field: None}).spec.resources, POOL)
    with pytest.raises(ValidationError):
        gi.GPUInstanceResources(memory="4Gi")
    with pytest.raises(errors.InvalidException):
        validate_resources(create_input().spec.resources, GPUInstanceTypeSpec())


@pytest.mark.asyncio
async def test_entitlements_on_create_and_edit(session):
    with pytest.raises(errors.InvalidException) as exc:
        await routes.create_gpu_instance(session, personal(1), create_input(ram="97Gi"))
    assert "ram" in exc.value.message
    saved = await routes.create_gpu_instance(session, personal(1), create_input())
    row = await gi.GPUInstance.one_by_id(session, saved.id)
    assert row.convert_to_kuberes()["spec"]["resources"] == DESIRED
    row.status = gi.GPUInstanceStatus(phase="Stopped")
    await session.commit()
    edit = gi.GPUInstanceUpdate(spec=create_input(cpu="25").spec)
    with pytest.raises(errors.ForbiddenException):
        await routes.update_gpu_instance(session, personal(2), saved.id, edit)
    with pytest.raises(errors.InvalidException) as exc:
        await routes.update_gpu_instance(session, personal(1), saved.id, edit)
    assert "cpu" in exc.value.message


def workload(row, phase="Pending"):
    cr = row.convert_to_kuberes()
    cr["metadata"]["uid"] = "instance"
    cr["status"] = {"phase": phase}
    limits = {"cpu": "16", "memory": "64Gi", "nvidia.com/gpu": "2"}
    main = {
        "name": "main",
        "resources": {"limits": limits, "requests": limits.copy()},
        "env": cr["spec"].get("env", []),
    }
    pod = {
        "metadata": {
            "uid": "pod",
            "ownerReferences": [{"controller": True, "uid": "instance"}],
        },
        "spec": {"containers": [{"name": "sshd"}, main]},
        "status": {"phase": phase},
    }
    ops = AsyncMock()
    ops.__aenter__.return_value = ops
    ops.read_instance.return_value = cr
    ops.read_instance_pod.return_value = pod
    return ops, pod, main


@pytest.mark.asyncio
@pytest.mark.parametrize("overcommit", [True, False])
async def test_readback(session, monkeypatch, overcommit):
    await routes.create_gpu_instance(session, personal(1), create_input())
    row = await gi.GPUInstance.one_by_id(session, 1)
    ops, pod, main = workload(row)
    factory = Mock(return_value=ops)
    monkeypatch.setattr(routes, "ClusterOps", factory)
    if overcommit:
        main["resources"]["requests"].update(cpu="1600m", memory="8Gi")
    with pytest.raises(errors.NotFoundException):
        await routes.get_instance_resources(Mock(), session, personal(2), 1)
    factory.assert_not_called()
    report = await routes.get_instance_resources(Mock(), session, personal(1), 1)
    assert factory.call_args.kwargs["cluster_owner_principal_identifier"] == "user-1"
    assert (report.state, report.pod_uid, report.run_id) == (
        "waiting",
        "pod",
        row.run_id,
    )
    assert report.limits.model_dump() == DESIRED
    expected = dict(DESIRED, cpu="1600m", ram="8Gi") if overcommit else DESIRED
    assert report.requests.model_dump() == expected
    pod["status"]["phase"] = "Running"
    main["resources"]["limits"]["cpu"] = "24"
    report = await routes.get_instance_resources(Mock(), session, personal(1), 1)
    assert report.state == "observed" and report.reason
    main["env"] = []
    report = await routes.get_instance_resources(Mock(), session, personal(1), 1)
    assert report.state == "unavailable" and report.limits is None
    report = await routes.get_instance_resources(Mock(), session, personal(1), 1)
    assert report.state == "unavailable" and report.limits is None
