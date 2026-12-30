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

### Automatic quota requests for new workspaces

To request storage-side setup, set `GPUSTACK_PERSONAL_WORK_REQUEST_DIR` on
every server to a dedicated absolute path outside the evidence directory
and all user mounts. Keep the directories separate, with neither inside
the other. Create the request directory first, owned by the server user
with mode `0700`. Use a durable filesystem that supports hard links and
directory sync. Give the storage administrator's consumer read access.
Keep evidence read-only for the server. Leaving the variable unset keeps
the manual workflow.

Only volumes newly allocated by the controller with this option enabled
qualify. Complete existing pending jobs before enabling it. The controller
records the UID returned by a successful new claim creation, then waits for
an available claim with that UID, the expected capacity and access mode,
and the bound volume name `pvc-<uid>`. A name conflict, a lost create
response followed by a conflict, or a changed UID needs administrator
inspection. Existing volumes, including explicit choices, keep their
manual enrollment process.

The controller publishes `<cluster_id>-<owner_principal_id>-<volume_id>.json`
atomically. The object has the six choice fields plus `limit_bytes`,
`nfs_server`, `nfs_share`, `nfs_subdirectory`, and `requested_at` (Unix
seconds). The subdirectory includes the owner and the literal placeholder
`${pvc.metadata.name}`. Failed writes leave the volume pending for retry.
Conflicting files are never replaced. The consumer must durably retain
enrollment by volume and UID, handle duplicate deliveries, independently
verify the storage mapping, and refresh evidence. Once recorded as ready,
the controller stops issuing requests for that volume. Launch still
requires fresh evidence.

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
For `releaseWithInstance: false`, stop the instance and verify the binding,
quota, original claim UID and mount path. Starting the instance converts a
matching template to a direct reference in the same transaction. Verify
the original files after restart. Removing policy does not unbind a volume.
Deactivated accounts cannot enroll or start an instance. Access revocation
for existing SSH sessions must be handled separately during offboarding.

### Optional persistent system disk

Leave `GPUSTACK_SYSTEM_DISK_ENABLED` unset until the operator and node
runtime support persistent system disks and their deletion. The server
checks admission and supplies trusted launch identities. The runtime
saves and restores the filesystem. Apply migration `d88e5f7102a9` before deploying the
new server. Configure the same policy on every server replica.

Set `GPUSTACK_SYSTEM_DISK_ENABLED=true` to enroll new instances when the
server has verified and assigned a managed personal workspace. Existing
instances, organization workloads and other clusters keep their original
behavior. Enrolled instances must use an image pinned by `@sha256:` and
64 lowercase hexadecimal digits. The base image and workspace cannot
change. Privilege requests and additional mounts are rejected.

The read-only `systemDiskPersistent` response flag reflects enrollment.
The first run ID stays in `system_disk_origin` for the instance lifetime.
The operator receives `GPUSTACK_SYSTEM_DISK_ORIGIN` alongside
`GPUSTACK_ENVIRONMENT_ID` and `GPUSTACK_RUN_ID`. These variables and
`GPUSTACK_DISK_DESCRIPTOR` are reserved. The run ID changes on each
accepted restart. Disabling the policy blocks further launches for enrolled
instances. Stop and delete remain available. Downgrade requires that no
enrolled instances remain.

A compatible runtime keeps per-instance changes relative to the pinned
image. Removing the instance discards those changes. Keep files needed
after deletion in the separate personal workspace at `/workspace`.
The server allows two enrolled instances per personal account per cluster.
Stopped instances keep their slots until deletion completes. Restarting
an existing instance reuses its slot. Configure the Operator to request a
50 GiB system volume and enforce two volumes totaling at most 100 GiB per
personal namespace in the cluster. Storage must enforce actual capacity.
The personal workspace has a separate limit. Omit
`spec.resources.localStorage` for enrolled instances. The server ignores
requests to change node-local storage and preserves legacy allocations.

Readiness reports `system_disk_persistent` and `system_disk_creation_paused`.
Keep the policy enabled and set `GPUSTACK_SYSTEM_DISK_ALLOW_NEW=false` to
pause creation while allowing restarts. Creation returns HTTP 409 with
`details.code` set to `system_disk_creation_paused` during a pause or
`system_disk_limit_exceeded` at capacity. Clients may send a single
`X-Expected-System-Disk` header on creation with `persistent` or `temporary`
from the displayed policy. A mismatch returns HTTP 409 with
`system_disk_policy_changed`. Refresh readiness and ask for confirmation
again before retrying.
