# GPU Service Storage

Based on [GPU Service Storage Types](gpuservice-storage-types.md), GPU Service Storage lets you allocate persistent storage and mount it across multiple GPU Service Instances.

This is useful for data, models, and other files that need to be shared between instances.

GPUStack manages multiple Kubernetes clusters and provides a unified interface for sharing GPU Service Storage across them.

Under the hood, each storage item is realized as a Kubernetes `PersistentVolumeClaim` on the target cluster.

## Browse Storage

Navigate to the `GPU Service` > `Storage` page to browse all storage and its details.

![Screenshot: Storage list](../assets/gpuservice/storage/list.png)

You can filter storage by display name or name — either value the `Name` column may show. Sorting the `Name` column orders by the label it displays.

## Adding Storage

On the `Storage` page, click `Add Storage` to open the creation form.

![Screenshot: Add Storage form](../assets/gpuservice/storage/add.png)

Fill in a `Name`, select a `Storage Type` (defined on the [GPU Service Storage Types](gpuservice-storage-types.md) page), and set the `Capacity (GB)`. Then click `Save`.

## Editing Storage

After creation, only the display name can be changed.

!!! note

    Editing more of the storage configuration is planned for a future release.

## Deleting Storage

Click `Delete` on a storage item and confirm. The storage is then removed from the list.

!!! warning

    If the storage is still attached to a GPU Service Instance, its cluster-side `PersistentVolumeClaim` is not removed right away. Because deletion follows a deferred policy, the `PersistentVolumeClaim` is retained until the associated instance is deleted, and only then is it cleaned up.

## Managed personal workspaces

Operators can opt a GPU Service cluster into automatic NFS provisioning.
Set `GPUSTACK_PERSONAL_WORK_CLUSTER_ID`, `GPUSTACK_PERSONAL_WORK_TYPE_ID` (the
cluster owner's NFS type) and `GPUSTACK_PERSONAL_WORK_EVIDENCE_DIR` (absolute,
administrator-writable only) on all servers before startup.
The directory and files must be owned by root or the server's effective
user, with no group or world write bits. The server needs read access.
Use a dedicated directory and regular files without symlinks.
`GPUSTACK_PERSONAL_WORK_LIMIT_BYTES` defaults to 300000000000 decimal bytes.
A partially specified policy fails configuration validation.

Signup reserves a binding for an eligible account. The leader also checks
active users with a personal cluster grant every 30 seconds. It commits one
volume ID before provisioning the worker claim. A pending allocation retries
the same name after timeouts. Claims use namespace `gpustack-user-<user_id>`
and path `<NFS prefix>/user-<user_id>/<volume_name>`.
An allocation request alone cannot prove a quota.

Before enrolling existing users, run the read-only inventory command
`python -m gpustack.gpu_instances.personal_volumes --cluster-id ID`.
Confirm the primary volume, its data and the worker claim with the user.
Put a JSON object in `choice-<cluster_id>-<owner_principal_id>.json` under the
evidence directory with integer `cluster_id`, `owner_principal_id`,
`volume_id`, `volume_type_id`, and strings `volume_name`, `pvc_uid`.
The controller checks the stored references, namespace, type, NFS path and
claim UID before adoption. It leaves unselected volumes and instances in
place. Remove the file after verifying the binding. Missing claims for
existing volumes require operator investigation.

### Readiness before launch

`GET /v2/personal-work-volumes/{cluster_id}/readiness` requires a personal
session and cluster access. A managed workspace needs an available worker
claim and a successful storage-side quota and multi-node write check.
The worker must report a cluster-scoped storage type named
`gpustack.user-<owner_principal_id>.<type_name>` and a matching
`ReadWriteMany` claim in `gpustack-user-<owner_principal_id>`. Take
`pvc_uid` from the claim's `metadata.uid`. The NFS subdirectory ends in
`user-<owner_principal_id>/${pvc.metadata.name}`.
After these checks, atomically install
`<cluster_id>-<owner_principal_id>-<volume_id>.json` in the evidence directory.
Include the six choice fields above and three additional fields. Set
`limit_bytes` to the measured integer limit, `verified_at` to the UTC Unix
timestamp in whole seconds, and `shared_write` to the observed boolean result.
Each verification is valid for 24 hours. Remove evidence immediately when
revoking access or changing storage. Keep the directory outside user mounts.

When ready, omit `spec.volume` and use `spec.volumeMount: /workspace` on
instance creation. The response carries the assigned persistent reference.
Several instances belonging to the same user can share it. Stopped instance
edits and starts must retain this exact reference. The controller checks
the claim again before launch. A missing or changed claim blocks launch.

### Keeping personal files

Stopping or deleting a managed instance keeps its workspace. Direct volume
deletion, automatic release, deletion of the configured storage type and
ordinary account or cluster removal with a binding are blocked. Use a
dedicated storage type. Personal users cannot create additional volumes on
it or attach those volumes to another cluster. Organization storage retains
its normal lifecycle.

For a legacy template with `releaseWithInstance: true`, back up the data and
stop the instance. As its owner, PUT the otherwise unchanged spec replacing
`volume.persistentTemplate` with `volume.persistent` referencing the same
name. Verify the reference before retrying enrollment or instance deletion.
Deactivated accounts cannot enroll or start an instance. Access revocation
for existing SSH sessions must be handled separately during offboarding.
