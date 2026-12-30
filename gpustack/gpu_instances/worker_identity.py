"""Fence retries against the durable database identity and the current launch."""

from gpustack.schemas.gpu_instances import (
    GPUInstance,
    KUBERES_INSTANCE_ID_LABEL,
    KUBERES_RUN_ID_LABEL,
)


def retained(row: GPUInstance) -> bool:
    return bool(row.system_disk_origin or row.persistent_volume_id)


def matches(
    row: GPUInstance, obj: dict, *, stopped_source=False, observing=False
) -> bool:
    """A stopped source may predate run identity or a stopped-only image edit."""
    metadata = obj.get("metadata") or {}
    labels = metadata.get("labels") or {}
    label = labels.get(KUBERES_INSTANCE_ID_LABEL)
    spec = obj.get("spec") or {}
    if label != str(row.id) or metadata.get("name") != row.name:
        return False
    expected = {
        "GPUSTACK_ENVIRONMENT_ID": row.environment_id,
        "GPUSTACK_SYSTEM_DISK_ORIGIN": row.system_disk_origin,
        "GPUSTACK_RUN_ID": row.run_id,
    }
    actual = {}
    for item in spec.get("env") or []:
        key = item.get("name")
        if key in expected:
            if key in actual:
                return False
            actual[key] = item.get("value")
    stopped = stopped_source and spec.get("stop") is True
    mount = spec.get("volume") or {}
    claim = mount.get("persistent") or {}
    if retained(row):
        volume = row.spec.volume
        reference = volume and (volume.persistent or volume.persistent_template)
        if (
            not reference
            or claim.get("name") != reference.name
            or spec.get("volumeMount", "/workspace") != row.spec.volume_mount
        ):
            return False
    else:
        if actual or claim:
            return False
        expected = {"GPUSTACK_RUN_ID": row.run_id}
        if KUBERES_RUN_ID_LABEL in labels:
            actual["GPUSTACK_RUN_ID"] = labels[KUBERES_RUN_ID_LABEL]
    if not stopped or row.system_disk_origin:
        if spec.get("image") != row.spec.image:
            return False
    # Upgrades backfill IDs only on the server. Read-only observation of a
    # known workload still requires the exact image, label, name and mount.
    if not actual and not row.system_disk_origin:
        if observing and not row.is_creating():
            return True
        return stopped_source and (stopped or row.is_stopping() or row.is_deleting())
    if stopped:
        run = actual.get("GPUSTACK_RUN_ID")
        if row.is_starting() and (not run or run == row.run_id):
            return False
        expected.pop("GPUSTACK_RUN_ID")
    return all(actual.get(k) == v for k, v in expected.items())
