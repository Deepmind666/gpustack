"""Opt-in personal storage. The binding is the durable allocation job."""

import asyncio
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from gpustack.api.tenant import personal_cluster_ids
from gpustack.gpu_instances.cluster_apis import ClusterOps
from gpustack.gpu_instances.cluster_apis_util import (
    get_namespace_name,
    get_persistent_volume_type_name,
    spec_persistent_volume,
    spec_persistent_volume_type,
)
from gpustack.gpu_instances.personal_volumes import _users, preview
from gpustack.schemas.clusters import Cluster, is_gpu_service_cluster
from gpustack.schemas.gpu_instance_persistent_volume_types import (
    GPUInstancePersistentVolumeType as Storage,
)
from gpustack.schemas.gpu_instance_persistent_volumes import (
    GPUInstancePersistentVolume as Volume,
    GPUInstancePersistentVolumeSpec as Spec,
    GPUInstancePersistentVolumeStatus as Status,
    PersonalVolumeBinding as Binding,
)
from gpustack.schemas.principals import Principal, PrincipalType
from gpustack.server.db import async_session

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Policy:
    cluster_id: int
    type_id: int
    limit: int
    directory: Path


def configured():
    # A partial configuration must never opt back into user-selected storage.
    prefix = "GPUSTACK_PERSONAL_WORK_"
    if not any(key.startswith(prefix) for key in os.environ):
        return None
    policy = Policy(
        int(os.getenv(prefix + "CLUSTER_ID", "0")),
        int(os.getenv(prefix + "TYPE_ID", "0")),
        int(os.getenv(prefix + "LIMIT_BYTES", "300000000000")),
        Path(os.getenv(prefix + "EVIDENCE_DIR", "")),
    )
    if (
        min(policy.cluster_id, policy.type_id, policy.limit) < 1
        or not policy.directory.is_absolute()
        or policy.limit >= 2**53
    ):
        raise ValueError("Invalid personal workspace configuration")
    return policy


class Choice(BaseModel):
    """Administrator's confirmation of an existing, inspected claim."""

    model_config = ConfigDict(extra="forbid", strict=True)
    cluster_id: int
    owner_principal_id: int
    volume_id: int
    volume_name: str
    volume_type_id: int
    pvc_uid: str

    @classmethod
    def load(cls, path):
        # Both directories and evidence are installed by the operator.
        # Check the descriptors actually read, including after atomic replacement.
        def trusted(info):
            return info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022

        flags = os.O_RDONLY | os.O_NOFOLLOW
        try:
            folder = os.open(path.parent, flags | os.O_DIRECTORY)
            try:
                if not trusted(os.fstat(folder)):
                    return None
                fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=folder)
                try:
                    info = os.fstat(fd)
                    if not trusted(info) or not stat.S_ISREG(info.st_mode):
                        return None
                    data = os.read(fd, 4097)
                    if len(data) > 4096 or len(data) != info.st_size:
                        return None
                    return cls.model_validate_json(data)
                finally:
                    os.close(fd)
            finally:
                os.close(folder)
        except (OSError, ValidationError):
            return None

    def matches(self, policy, pv, uid):
        return (
            self.cluster_id == policy.cluster_id
            and self.owner_principal_id == pv.owner_principal_id
            and self.volume_id == pv.id
            and self.volume_name == pv.name
            and self.volume_type_id == policy.type_id == pv.persistent_volume_type_id
            and bool(uid)
            and self.pvc_uid == uid
        )


async def reserve_on_signup(session, user):
    policy = configured()
    if (
        policy
        and user.is_active
        and user.kind == PrincipalType.USER
        and not user.deleted_at
    ):
        if policy.cluster_id in await personal_cluster_ids(session, user.id):
            session.add(
                Binding(owner_principal_id=user.id, cluster_id=policy.cluster_id)
            )


async def storage_for(session, policy):
    cluster = await session.get(Cluster, policy.cluster_id)
    storage = await session.get(Storage, policy.type_id)
    if (
        not cluster
        or cluster.deleted_at
        or not is_gpu_service_cluster(cluster)
        or not storage
        or storage.deleted_at
        or storage.is_deleting()
        or cluster.owner_principal_id != storage.owner_principal_id
        or not storage.spec.nfs
        or storage.spec.s3
    ):
        raise ValueError("Storage unavailable")
    return cluster, storage


async def inspect_claim(ops, pv, storage, create=False):
    """Read through the worker API. Only a new pending job may create a claim."""
    if pv.spec.type_ != storage.name or pv.persistent_volume_type_id != storage.id:
        return None
    owner = f"user-{pv.owner_principal_id}"
    name = get_persistent_volume_type_name(storage.name, owner)
    spec = spec_persistent_volume_type(storage, owner)
    if create:
        actual = await ops.create_persistent_volume_type(name=name, spec=spec)
    else:
        actual = await ops.read_persistent_volume_type(name)
    # Worker exposes a cluster-scoped StorageClass and a namespaced PVC.
    type_meta = (actual or {}).get("metadata", {})
    nfs = (actual or {}).get("spec", {}).get("nfs") or {}
    if (
        type_meta.get("name") != name
        or type_meta.get("namespace")
        or type_meta.get("deletionTimestamp")
        or any(
            nfs.get(k) != spec["nfs"].get(k)
            for k in ("server", "share", "subDirectory")
        )
    ):
        return None
    if create:
        await ops.create_persistent_volume(
            name=pv.name,
            spec={
                **spec_persistent_volume(pv),
                "type": name,
                "accessMode": "ReadWriteMany",
            },
        )
    claim = await ops.read_persistent_volume(pv.name) or {}
    meta = claim.get("metadata", {})
    if (
        meta.get("name") == pv.name
        and meta.get("namespace") == get_namespace_name(owner)
        and not meta.get("deletionTimestamp")
        and claim.get("spec", {}).get("type") == name
        and claim.get("status", {}).get("phase") == "Available"
        and meta.get("uid")
    ):
        return claim
    return None


def client(port, cluster, owner):
    return ClusterOps(port, cluster.id, cluster.registration_token, f"user-{owner}")


async def _allocate(session, owner, policy, storage):
    """Commit a unique intent before issuing any worker writes."""
    cid = policy.cluster_id
    slot = await session.get(Binding, (owner, cid), with_for_update=True)
    if slot and slot.persistent_volume_id:
        pv = await session.get(Volume, slot.persistent_volume_id)
        if (
            pv
            and pv.owner_principal_id == owner
            and pv.status
            and pv.status.phase == "Pending"
        ):
            return pv, None
        return None, None
    inventory = await preview(session, owner, cid)
    if inventory["status"] == "conflict":
        return None, None
    if inventory["volumes"]:
        choice = Choice.load(policy.directory / f"choice-{cid}-{owner}.json")
        if not choice:
            return None, None
        chosen = next(
            (v for v in inventory["volumes"] if v["id"] == choice.volume_id), None
        )
        if not chosen or any(m["release_with_instance"] for m in chosen["mounts"]):
            return None, None
        pv = await session.get(Volume, choice.volume_id)
        if not pv or not choice.matches(policy, pv, choice.pvc_uid):
            return None, None
        return pv, choice

    if not slot:
        slot = Binding(owner_principal_id=owner, cluster_id=cid)
        session.add(slot)
        await session.flush()
    pv = await Volume.create(
        session,
        Volume(
            name=f"kb310-c{cid}-u{owner}",
            owner_principal_id=owner,
            creator_id=owner,
            persistent_volume_type_id=storage.id,
            spec=Spec(type_=storage.name, capacity=str(policy.limit)),
            status=Status(phase="Pending"),
        ),
        auto_commit=False,
    )
    slot.persistent_volume_id = pv.id
    await session.commit()
    return pv, None


async def provision(session, owner, policy, port):
    if (await session.scalar(_users().where(Principal.id == owner))) is None:
        return
    if policy.cluster_id not in await personal_cluster_ids(session, owner):
        return
    cluster, storage = await storage_for(session, policy)
    pv, choice = await _allocate(session, owner, policy, storage)
    if not pv or pv.deleted_at or pv.is_deleting():
        return
    async with client(port, cluster, owner) as ops:
        claim = await inspect_claim(ops, pv, storage, create=choice is None)
    if not claim:
        return
    if choice:
        if not choice.matches(policy, pv, claim["metadata"]["uid"]):
            return
        key = (owner, policy.cluster_id)
        slot = await session.get(Binding, key, with_for_update=True)
        if not slot:
            slot = Binding(owner_principal_id=owner, cluster_id=policy.cluster_id)
            session.add(slot)
        if not slot.persistent_volume_id:
            slot.persistent_volume_id = pv.id
        await session.commit()
    else:
        await pv.update(session, {"status": Status(phase="Ready")})


class WorkspaceController:
    """Leader-only backfill and retry loop for active personal accounts."""

    def __init__(self, config):
        self.port = config.get_api_port()

    async def start(self):
        policy = configured()
        while policy:
            async with async_session() as session:
                owners = (await session.exec(_users().order_by(Principal.id))).all()
            for owner in owners:
                try:
                    async with async_session() as session:
                        await asyncio.wait_for(
                            provision(session, owner, policy, self.port), 15
                        )
                except Exception as exc:
                    logger.warning(
                        "Workspace provisioning for %d deferred (%s)",
                        owner,
                        type(exc).__name__,
                    )
            await asyncio.sleep(30)
