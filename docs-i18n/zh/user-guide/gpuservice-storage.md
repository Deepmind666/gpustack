---
translation_status: translated
---

# GPU 服务存储 { #gpu-service-storage }

GPU 服务存储基于 [GPU 服务存储类型](gpuservice-storage-types.md)，可分配持久化存储，并在多个 GPU 服务实例中挂载。

它适用于需要在实例间共享的数据、模型和其他文件。

GPUStack 可管理多个 Kubernetes 集群，并提供统一界面，在这些集群中共享 GPU 服务存储。

底层每个存储项都对应目标集群中的 Kubernetes `PersistentVolumeClaim`。

## 浏览存储 { #browse-storage }

进入 `GPU Service` > `Storage` 页面，浏览所有存储及其详情。

![截图：存储列表](../assets/gpuservice/storage/list.png)

可以按显示名称或名称筛选存储，即 `Name` 列可能显示的任意一个值。对 `Name` 列排序时，按实际显示的标签排序。

## 添加存储 { #adding-storage }

在 `Storage` 页面，单击 `Add Storage` 打开创建表单。

![截图：添加存储表单](../assets/gpuservice/storage/add.png)

填写 `Name`，选择 `Storage Type`（在 [GPU 服务存储类型](gpuservice-storage-types.md)页面定义），并设置 `Capacity (GB)`，然后单击 `Save`。

## 编辑存储 { #editing-storage }

创建后只能修改显示名称。

!!! note

    后续版本计划支持编辑更多存储配置。

## 删除存储 { #deleting-storage }

单击存储项上的 `Delete` 并确认，该存储随即从列表中移除。

!!! warning

    如果存储仍挂载在 GPU 服务实例上，集群侧的 `PersistentVolumeClaim` 不会立即移除。由于删除采用延迟策略，`PersistentVolumeClaim` 会保留到关联实例删除后才被清理。

## 托管个人工作目录 { #managed-personal-workspaces }

在所有服务端配置以下参数，指定集群、专用 NFS 类型和仅管理员可写的绝对路径。第四项默认值为 300000000000 字节。

- `GPUSTACK_PERSONAL_WORK_CLUSTER_ID`
- `GPUSTACK_PERSONAL_WORK_TYPE_ID`
- `GPUSTACK_PERSONAL_WORK_EVIDENCE_DIR`
- `GPUSTACK_PERSONAL_WORK_LIMIT_BYTES`

开户时预留绑定，后台每 30 秒复查一次。申请容量后还须实测限额。命名空间和目录如下。

- `gpustack-user-<user_id>`
- `<NFS prefix>/user-<user_id>/<volume_name>`

先盘点已有卷，和用户确认主卷，再写入选择文件。保留其余卷，确认绑定后移走选择文件。

- `python -m gpustack.gpu_instances.personal_volumes --cluster-id ID`
- `choice-<cluster_id>-<owner_principal_id>.json`
- `cluster_id`, `owner_principal_id`, `volume_id`, `volume_type_id`, `volume_name`, `pvc_uid`

### 启动前检查 { #readiness-before-launch }

用个人会话确认目录就绪。核对存储类型、多节点写入、原声明编号和路径。将以下核验文件原子写入受保护目录。除选择字段外，记录实际限额、UTC 秒数和共享写入结果。24 小时后失效。

- `GET /v2/personal-work-volumes/{cluster_id}/readiness`
- `gpustack.user-<owner_principal_id>.<type_name>`, `ReadWriteMany`, `gpustack-user-<owner_principal_id>`
- `pvc_uid` ← `metadata.uid`, `user-<owner_principal_id>/${pvc.metadata.name}`
- `<cluster_id>-<owner_principal_id>-<volume_id>.json`, `limit_bytes`, `verified_at`, `shared_write`

创建时省略卷字段，只传挂载目录。服务端选卷。启动前再次核对。

- `spec.volume` → `spec.volumeMount: /workspace`

### 保留个人文件 { #keeping-personal-files }

停机和删除实例均保留个人卷。旧实例先备份并停机。若随实例释放，接管前将模板改为同名直接引用。若不释放，服务端在启动时核验绑定、额度、卷名、UID 和路径并自动转换。重开核对原文件。关闭配置不会解除绑定。

- `releaseWithInstance: true`, `releaseWithInstance: false`
- `volume.persistentTemplate` → `volume.persistent`

### 可选持久系统盘 { #optional-persistent-system-disk }

先迁移数据库，验证节点运行时和专用存储后再启用。仅适用于新建的受管实例，基础镜像必须固定摘要。返回字段表示已登记，首轮运行编号保持不变。以下变量由平台保留。删除实例会删除系统改动，跨实例文件请放在个人盘。

- `GPUSTACK_SYSTEM_DISK_ENABLED`, `d88e5f7102a9`, `GPUSTACK_SYSTEM_DISK_ENABLED=true`, `@sha256:`
- `systemDiskPersistent`, `system_disk_origin`
- `GPUSTACK_SYSTEM_DISK_ORIGIN`, `GPUSTACK_ENVIRONMENT_ID`, `GPUSTACK_RUN_ID`, `GPUSTACK_DISK_DESCRIPTOR`
- `/workspace`

每个个人账号在同一集群最多有两台持久实例，停机仍占额度，重开复用原额度。删除完成后才可复用名额。Operator 申请 50 GiB 系统盘，集群按个人命名空间限制两卷合计 100 GiB，存储端限制实际容量。个人盘另计。节点临时空间由平台管理，创建时省略 `spec.resources.localStorage`，编辑时保留已有分配。

就绪接口返回 `system_disk_persistent` 和 `system_disk_creation_paused`。保持总开关启用并设置 `GPUSTACK_SYSTEM_DISK_ALLOW_NEW=false` 可以暂停新建并保留重开。新建时可用单个 `X-Expected-System-Disk` 请求头声明页面所示的 `persistent` 或 `temporary`。暂停、超额和策略变化分别返回 HTTP 409，`details.code` 为 `system_disk_creation_paused`、`system_disk_limit_exceeded` 或 `system_disk_policy_changed`。策略变化后请刷新并重新确认。
