# GPU サービスのストレージ { #gpu-service-storage }

[GPU サービスのストレージタイプ](gpuservice-storage-types.md)に基づいて、永続ストレージを割り当て、複数の GPU サービスインスタンスにマウントできます。

インスタンス間で共有する必要があるデータ、モデル、その他のファイルに役立ちます。

GPUStack は複数の Kubernetes クラスターを管理し、クラスター間で GPU サービスのストレージを共有するための統一されたインターフェースを提供します。

内部的には、各ストレージ項目は対象クラスターの Kubernetes `PersistentVolumeClaim` として実現されます。

## ストレージの閲覧 { #browse-storage }

`GPU Service` > `Storage` ページに移動すると、すべてのストレージとその詳細を閲覧できます。

![ストレージ一覧のスクリーンショット](../assets/gpuservice/storage/list.png)

ストレージは表示名または名前で絞り込めます。`Name` 列には、いずれかの値が表示されます。`Name` 列の並べ替えは、表示されているラベルに基づきます。

## ストレージの追加 { #adding-storage }

`Storage` ページで `Add Storage` をクリックして、作成フォームを開きます。

![ストレージ追加フォームのスクリーンショット](../assets/gpuservice/storage/add.png)

`Name` を入力し、[GPU サービスのストレージタイプ](gpuservice-storage-types.md)ページで定義した `Storage Type` を選択して、`Capacity (GB)` を設定します。続いて `Save` をクリックします。

## ストレージの編集 { #editing-storage }

作成後に変更できるのは表示名だけです。

!!! note

    ストレージ構成のその他の項目の編集は、今後のリリースで対応する予定です。

## ストレージの削除 { #deleting-storage }

ストレージ項目の `Delete` をクリックして確認すると、一覧から削除されます。

!!! warning

    ストレージが GPU サービスインスタンスにまだ接続されている場合、クラスター側の `PersistentVolumeClaim` はすぐには削除されません。削除は遅延ポリシーに従うため、関連するインスタンスが削除されるまで `PersistentVolumeClaim` は保持され、その後にクリーンアップされます。

## 管理対象の個人ワークスペース { #managed-personal-workspaces }

全サーバーで対象クラスタ、専用の NFS タイプ、管理者のみが書き込める絶対パスを指定します。上限の既定値は 300000000000 バイトです。

- `GPUSTACK_PERSONAL_WORK_CLUSTER_ID`
- `GPUSTACK_PERSONAL_WORK_TYPE_ID`
- `GPUSTACK_PERSONAL_WORK_EVIDENCE_DIR`
- `GPUSTACK_PERSONAL_WORK_LIMIT_BYTES`

登録時に割り当てを予約し、30 秒ごとに再確認します。要求容量だけでは上限を確認できません。名前空間とパスは次のとおりです。

- `gpustack-user-<user_id>`
- `<NFS prefix>/user-<user_id>/<volume_name>`

既存のボリュームを調べ、利用者と確認してから選択ファイルを作成します。他のボリュームは残し、関連付けを確認後にファイルを削除します。

- `python -m gpustack.gpu_instances.personal_volumes --cluster-id ID`
- `choice-<cluster_id>-<owner_principal_id>.json`
- `cluster_id`, `owner_principal_id`, `volume_id`, `volume_type_id`, `volume_name`, `pvc_uid`

### 起動前の確認 { #readiness-before-launch }

個人セッションで準備状態を取得し、ストレージタイプ、共有書き込み、元の UID とパスを確認します。保護されたディレクトリに検証結果をアトミックに配置します。選択項目に実測した上限、UTC の秒数、共有書き込みの結果を追加します。有効期限は 24 時間です。

- `GET /v2/personal-work-volumes/{cluster_id}/readiness`
- `gpustack.user-<owner_principal_id>.<type_name>`, `ReadWriteMany`, `gpustack-user-<owner_principal_id>`
- `pvc_uid` ← `metadata.uid`, `user-<owner_principal_id>/${pvc.metadata.name}`
- `<cluster_id>-<owner_principal_id>-<volume_id>.json`, `limit_bytes`, `verified_at`, `shared_write`

作成時はボリュームの指定を省き、マウント先のみ指定します。サーバーが起動前に再確認します。

- `spec.volume` → `spec.volumeMount: /workspace`

### 個人ファイルの保持 { #keeping-personal-files }

停止や削除の後も個人ボリュームは残ります。移行前にバックアップして停止します。削除連動が有効な場合は登録前にテンプレートを同名の直接参照に変更します。無効なら起動時に関連付け、上限、名前、UID、パスを確認後、自動変換されます。再起動後にファイルを確認してください。

- `releaseWithInstance: true`, `releaseWithInstance: false`
- `volume.persistentTemplate` → `volume.persistent`

### 永続システムディスクの利用 { #optional-persistent-system-disk }

移行を適用し、ランタイムと専用ストレージを検証してから有効にします。対象は新規の管理インスタンスのみです。イメージのダイジェストを固定します。応答には登録状態が含まれ、初回の実行 ID は変わりません。以下の変数は予約済みです。インスタンスを削除するとシステム変更も消えるため、残すファイルは個人領域に置きます。

- `GPUSTACK_SYSTEM_DISK_ENABLED`, `d88e5f7102a9`, `GPUSTACK_SYSTEM_DISK_ENABLED=true`, `@sha256:`
- `systemDiskPersistent`, `system_disk_origin`
- `GPUSTACK_SYSTEM_DISK_ORIGIN`, `GPUSTACK_ENVIRONMENT_ID`, `GPUSTACK_RUN_ID`, `GPUSTACK_DISK_DESCRIPTOR`
- `/workspace`

個人アカウントごとに各クラスターで永続インスタンスを 2 台まで作成できます。停止中も枠を使い、再起動時は同じ枠を使います。削除完了後に枠が空きます。Operator でシステムディスクを 50 GiB に設定し、個人用の名前空間ごとに 2 巻、合計 100 GiB を上限とします。実容量はストレージで制限します。個人ボリュームは別枠です。ローカル領域はプラットフォームが管理するため `spec.resources.localStorage` を省略してください。

準備状態には `system_disk_persistent` と `system_disk_creation_paused` が含まれます。機能を有効にしたまま `GPUSTACK_SYSTEM_DISK_ALLOW_NEW=false` を設定すると再起動を許可したまま新規作成を停止できます。作成時に `X-Expected-System-Disk` ヘッダーで `persistent` または `temporary` を 1 回だけ指定できます。停止中、上限超過、ポリシー変更の場合は HTTP 409 が返ります。`details.code` は順に `system_disk_creation_paused`、`system_disk_limit_exceeded`、`system_disk_policy_changed` です。ポリシー変更時は更新して再確認してください。
