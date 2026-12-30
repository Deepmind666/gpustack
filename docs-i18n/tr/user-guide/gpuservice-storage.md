---
translation_status: translated
---

# GPU Hizmet Depolama Alanı { #gpu-service-storage }

[GPU Hizmet Depolama Türleri](gpuservice-storage-types.md) temel alınarak, GPU Hizmet Depolama, kalıcı depolamayı ayırmanıza ve onu birden fazla GPU Hizmet Örneğine bağlamanıza olanak tanır.

Bu, örnekler arasında paylaşılması gereken veriler, modeller ve diğer dosyalar için kullanışlıdır.

GPUStack, birden fazla Kubernetes kümesini yönetir ve bunlar arasında GPU Hizmet Depolamasını paylaşmak için birleşik bir arayüz sağlar.

Kaputun altında, her depolama öğesi hedef kümede bir Kubernetes `PersistentVolumeClaim` olarak gerçekleştirilir.

## Depolama Alanına Göz Atın { #browse-storage }

Tüm depolama alanına ve ayrıntılarına göz atmak için `GPU Service` > `Storage` sayfasına gidin.

![Ekran görüntüsü: Depolama listesi](../assets/gpuservice/storage/list.png)

Depolamayı görünen ada veya ada göre filtreleyebilirsiniz; `Name` sütununun gösterebileceği değerlerden herhangi biri. `Name` sütun sıralarını görüntülediği etikete göre sıralama.

## Depolama Ekleme { #adding-storage }

`Storage` sayfasında, oluşturma formunu açmak için `Add Storage`'e tıklayın.

![Ekran görüntüsü: Depolama formu ekle](../assets/gpuservice/storage/add.png)

Bir `Name` girin, bir `Storage Type` seçin ([GPU Hizmet Depolama Türleri](gpuservice-storage-types.md) sayfasında tanımlanır) ve `Capacity (GB)`'i ayarlayın. Ardından `Save`'e tıklayın.

## Depolamayı Düzenleme { #editing-storage }

Oluşturulduktan sonra yalnızca görünen ad değiştirilebilir.

!!! note

    Gelecekteki bir sürüm için depolama yapılandırmasının daha fazla düzenlenmesi planlanmaktadır.

## Depolamayı Silme { #deleting-storage }

Bir depolama öğesi üzerinde `Delete` öğesine tıklayın ve onaylayın. Depolama daha sonra listeden kaldırılır.

!!! warning

    Depolama hala bir GPU Hizmet Örneğine bağlıysa, küme tarafındaki `PersistentVolumeClaim` hemen kaldırılmaz. Silme işlemi ertelenmiş bir politikayı takip ettiğinden, `PersistentVolumeClaim` ilgili örnek silinene kadar tutulur ve ancak o zaman temizlenir.

## Yönetilen kişisel çalışma alanları { #managed-personal-workspaces }

Tüm sunucularda kümeyi, ayrılmış NFS türünü ve yalnızca yöneticinin yazabildiği dizinin mutlak yolunu belirtin. Varsayılan sınır 300000000000 bayttır.

- `GPUSTACK_PERSONAL_WORK_CLUSTER_ID`
- `GPUSTACK_PERSONAL_WORK_TYPE_ID`
- `GPUSTACK_PERSONAL_WORK_EVIDENCE_DIR`
- `GPUSTACK_PERSONAL_WORK_LIMIT_BYTES`

Kayıt sırasında birim bağlantısı ayrılır ve her 30 saniyede bir denetlenir. İstenen kapasite kotayı kanıtlamaz. Ad alanı ve yol aşağıdaki biçimdedir.

- `gpustack-user-<user_id>`
- `<NFS prefix>/user-<user_id>/<volume_name>`

Mevcut birimleri listeleyip ana birimi kullanıcıyla doğrulayın. Seçimi dosyaya yazın ve bağlantıyı doğruladıktan sonra dosyayı kaldırın. Diğer birimler korunur.

- `python -m gpustack.gpu_instances.personal_volumes --cluster-id ID`
- `choice-<cluster_id>-<owner_principal_id>.json`
- `cluster_id`, `owner_principal_id`, `volume_id`, `volume_type_id`, `volume_name`, `pvc_uid`

### Başlatmadan önce doğrulama { #readiness-before-launch }

Kişisel oturumla hazır olma durumunu, depolama türünü, ortak yazmayı, UID değerini ve yolu denetleyin. Doğrulama dosyasını korunan dizine atomik olarak yerleştirin. Seçim alanlarına ölçülen sınırı, saniye cinsinden UTC zamanını ve yazma sonucunu ekleyin. Kayıt 24 saat geçerlidir.

- `GET /v2/personal-work-volumes/{cluster_id}/readiness`
- `gpustack.user-<owner_principal_id>.<type_name>`, `ReadWriteMany`, `gpustack-user-<owner_principal_id>`
- `pvc_uid` ← `metadata.uid`, `user-<owner_principal_id>/${pvc.metadata.name}`
- `<cluster_id>-<owner_principal_id>-<volume_id>.json`, `limit_bytes`, `verified_at`, `shared_write`

Oluştururken birim alanını atlayıp yalnızca bağlama yolunu belirtin. Sunucu başlatmadan önce birimi tekrar doğrular.

- `spec.volume` → `spec.volumeMount: /workspace`

### Kişisel dosyaları koruma { #keeping-personal-files }

Örnek durdurulduğunda veya silindiğinde kişisel birim korunur. Eski örneği yedekleyip durdurun. Birim örnekle birlikte silinecekse bağlamadan önce şablonu aynı ada sahip doğrudan başvuruyla değiştirin. Aksi durumda sunucu bağlantıyı, kotayı, adı, UID değerini ve yolu doğruladıktan sonra başlatma sırasında dönüşümü yapar. Dosyaları yeniden kontrol edin.

- `releaseWithInstance: true`, `releaseWithInstance: false`
- `volume.persistentTemplate` → `volume.persistent`

### İsteğe bağlı kalıcı sistem diski { #optional-persistent-system-disk }

Önce veritabanını taşıyın, çalışma zamanını ve ayrılmış depolamayı doğrulayın. Özelliği yalnızca yeni yönetilen örneklerde sabit imaj özetiyle etkinleştirin. Yanıt kaydı gösterir, ilk çalıştırma kimliği korunur. Aşağıdaki değişkenler ayrılmıştır. Örnek silinince sistem değişiklikleri silinir. Kalıcı dosyalar için kişisel birimi kullanın.

- `GPUSTACK_SYSTEM_DISK_ENABLED`, `d88e5f7102a9`, `GPUSTACK_SYSTEM_DISK_ENABLED=true`, `@sha256:`
- `systemDiskPersistent`, `system_disk_origin`
- `GPUSTACK_SYSTEM_DISK_ORIGIN`, `GPUSTACK_ENVIRONMENT_ID`, `GPUSTACK_RUN_ID`, `GPUSTACK_DISK_DESCRIPTOR`
- `/workspace`

Her kişisel hesap, küme başına en fazla iki kalıcı örnek oluşturabilir. Durdurulan örnek kotaya dahildir. Yeniden başlatma aynı hakkı kullanır. Silme tamamlanınca hak serbest kalır. Operator içinde her sistem diskini 50 GiB ile sınırlayın. Kişisel ad alanı başına en fazla iki birime ve toplam 100 GiB kapasiteye izin verin. Gerçek kapasiteyi depolama sistemi uygular. Kişisel birim ayrı tutulur. Yerel alanı platform yönettiği için `spec.resources.localStorage` alanını atlayın.

Hazırlık yanıtı `system_disk_persistent` ve `system_disk_creation_paused` alanlarını içerir. Politika etkinken `GPUSTACK_SYSTEM_DISK_ALLOW_NEW=false` yeni örnek oluşturmayı duraklatır ve yeniden başlatmaya izin verir. Oluşturma isteğinde bir `X-Expected-System-Disk` başlığı ile `persistent` veya `temporary` gönderebilirsiniz. Duraklatma, kota aşımı ve politika değişikliği HTTP 409 döndürür. `details.code` sırasıyla `system_disk_creation_paused`, `system_disk_limit_exceeded` veya `system_disk_policy_changed` olur. Politika değiştiğinde bilgileri yenileyip yeniden onay alın.
