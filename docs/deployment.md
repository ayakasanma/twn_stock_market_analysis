# 完全免費靜態部署方案

> 在 `capacity_waiter_enabled=true` 時修改 A1 cloud-init template 會使 Terraform plan 對現存 E2 waiter 提議 replacement；不可 apply 或重建 E2。要讓後續 waiter launch 使用新 template，必須停 timer、等 oneshot 自然結束，依 OCI API 與本機 state 證明無 success/pending/A1/data volume/attachment，再用 temp+mode+rename 原子更新 `/etc/twn-stock-capacity/target-metadata.json`、讀回 JSON 與 SHA-256，重查 absence gates 後才重啟 timer。不可同時改 shape target、不可刪 E2／transfer bundle。

> 備份順序不可調換：隔離還原後，R2 copy/purge 分別有 20/5 分鐘 hard timeout；接著 fsync artifacts，以 pending→committed 兩階段原子提交 byte-identical latest/historical evidence並做 post-fsync deadline/cgroup guard，才執行七日 artifact／30 日 evidence retention，最後才跑 shadow acceptance。這能保證主機長時間關機後的 finalizer 失敗不會清到零份本機備份，也不會用 commit 前的時間／資源數字誤過關。

## Google Cloud Run 正式遷移路徑（2026-07）

完整資料搬移不受五日觀察窗限制。正式 cutover 的 schema-v2 audit 逐主鍵驗 39 個歷史表，並對每張以日期／月份為主鍵軸的表逐一比較所有 distinct temporal values；報告明列來源／候選時間值數量、缺失數與樣本，任一來源交易日或期別缺失都拒絕 production。成功 marker 會綁定這些彙總值、所有舊 D/W/M/analysis URL 與 generation-pinned source archives。

Oracle Tokyo A1 長期回覆 `OUT_OF_HOST_CAPACITY` 後，GCP Cloud Run 已取代 A1 成為正式遷移主路徑；Oracle waiter 只保留為回退資產，不再反覆嘗試遷移。`ops/gcp/terraform/` 建立 `us-west1` 的 Cloud Run Jobs、同區 Standard Cloud Storage authority bucket、Artifact Registry、Secret Manager、單一 dispatcher service 與單一五分鐘 Cloud Scheduler。Cloudflare Pages 仍是公開 CDN；Vercel Hobby 的每日 cron／300 秒函式與 Cloudflare Workers Free 的 10 ms CPU 都不足以跑約 45 分鐘的完整 SQLite exporter，所以不能取代背景 writer。

GCP 路徑不把 SQLite 放在 Cloud Storage FUSE。每個 writer 先用 GCS generation precondition 建立全域 lease，再把 `authority/current.json` 指向的 DB/site/state 壓縮檔下載到 10 GiB 專用 ephemeral ext4、逐檔驗 SHA-256／zstd／SQLite quick-check／1,800 檔／8358／完整 site contract，才呼叫既有 candidate pipeline。新 release 全部以 `ifGenerationMatch=0` 上傳，最後 current pointer 用原 generation CAS；若 Pages 已上傳但 pointer 競爭失敗，必須重新部署先前 site 並重跑 exact manifest 與 Chromium smoke。GCS 只保留最新八個 release 加 current／previous／共享 site 引用，避免超過 5 GB Always Free；不可用 last-writer-wins 覆寫 current 或讓兩個 writer 同時執行。

第一次 bootstrap 不把 1.3 GiB SQLite 包進映像。只把 `.artifacts/authority-transfer-29864530639` 的封閉四檔上傳到 `gs://<bucket>/bootstrap/preloaded/`，再手動執行 `twn-stock-bootstrap`。`seed-preloaded` 要求檔名集合精確等於 `SHA256SUMS`、`authority.json`、`chip_strategy.db.zst`、`site.tar.zst`，並重跑原 portable production-cache provenance 與真實 restore 合約後才可用 generation 0 建立第一個 pointer。任何額外／缺失／空檔、錯 hash、錯 cache prefix 或既有 current 都 fail closed。這四個 generation-pinned GCS 物件也是所有 superseded source rows 的永久遷移 archive；不得在 bootstrap 後覆寫、刪除或納入 release retention。

部署分三階段，Terraform 預設 `bootstrap_enabled=false`、`runtime_enabled=false`、`scheduler_enabled=false`：

1. 先 apply API、bucket、repository、service accounts 與 secret containers；用 `gcloud builds submit --service-account=twn-stock-builder@<project>.iam.gserviceaccount.com --config ops/gcp/cloudbuild.pipeline.yaml` 建映像。Terraform state／Git 不得含 secret version。
2. 設定 immutable image、只開 `bootstrap_enabled=true`，上傳 portable bundle、執行一次 bootstrap、讀回 pointer／generation 並逐端驗 hash；這一步不需 Cloudflare 或 FinMind secret，也不會建立 writers／scheduler。
3. 以 `gcloud secrets versions add` 從 stdin 分別加入 Cloudflare token/account（FinMind 可選），才把 `runtime_enabled=true` apply。所有 writers 預設且驗收期間必須維持 `publish_target=shadow`，先手動跑 market-close/mainforce/full/ETF 與兩個 backfill；完整五個官方交易日及 next-morning restore gate 未 ready 前，`scheduler_enabled` 可以啟用 shadow 收證據，但不得切 production、合併 schedule-removal PR 或刪除 E2／本機 bundle。

目前 Chrome 登入的學生帳戶不是原正式 Pages project 的 owner；API 在建立新資源前回報 Pages project count 為 0。為不中斷 shadow 收證，`cloudflare_pages_project` 暫設為 `twn-stock-market-analysis-gcp`，`cloudflare_shadow_url` 為 `https://gcp-shadow.twn-stock-market-analysis-gcp.pages.dev`，這個隔離專案不會覆蓋 `twn-stock-market-analysis.pages.dev`。原正式 account 的 Pages Write token 與 account ID 已由 run `30562587105` 安全移交到分離的 GCP production secret；因此正式網址存取不再是阻塞，但在五日 gate、cutover marker、hosted-cron 關閉與 production smoke 全部通過前仍不可切換或宣稱遷移完成。

Shadow 與正式站憑證不得覆蓋彼此：shadow 使用 `twn-stock-cloudflare-api-token`／`twn-stock-cloudflare-account-id`，正式站使用 `twn-stock-cloudflare-production-api-token`／`twn-stock-cloudflare-production-account-id`。正式兩個 secret container 可先建立，但 pipeline service account 在 `cutover_enabled=false` 且 `publish_target=shadow` 時沒有讀取權限；切成 production 後也要移除 shadow secret accessor。`finmind_secret_enabled=false` 或 `r2_backup_enabled=false` 時，相應 secret 不得注入 job，也不得保留無用途的 accessor。原 GitHub repository secrets 已由同 repo PR #45 的 owner-labelled ephemeral Windows runner 在 run `30562587105` 一次性移交；workflow 先透過 Cloudflare API 驗 exact project/subdomain/production branch，再由 stdin 寫入 GCP，兩個 version 1 皆為 enabled，label、runner 與 runtime 均隨即移除。PR-only trigger 也已刪除；保留的 `.github/workflows/handoff-cloudflare-production-secrets.yml` 只允許 repository owner 在 `main` 以 `workflow_dispatch` 搭配新的 ephemeral `cf-secret-handoff` runner 做日後輪替。禁止把 secret 值放入 argv、檔案、artifact 或 log。

五日 `require-ready` 與最新次晨備份通過後，GCP 正式切換仍須交易式執行：先保留 `publish_target=shadow`，填入原 Pages project／exact HTTPS URL 並設 `cutover_enabled=true` apply；暫停 `twn-stock-dispatcher`，等所有 execution 和 writer lease 靜止後只執行一次 `twn-stock-cutover`。目前 ignored `terraform.tfvars` 刻意不保存這兩個 root-controlled 值，因此每一份 fresh prep plan 都必須明確帶入 `-var='cloudflare_production_project=twn-stock-market-analysis'`、`-var='cloudflare_production_url=https://twn-stock-market-analysis.pages.dev'`、`-var='cutover_enabled=true'` 與 `-var='publish_target=shadow'`；漏掉任一值應 fail closed。從現行 shadow state，prep plan 只能是五個 create、零 update/destroy/replacement：cutover job、Scheduler read role/binding 與兩個 production-secret accessor；state 改變後不得重用舊 plan。該 job 必須由 Scheduler API 驗證 `PAUSED`，在全域 lease 內重跑 fresh acceptance、固定 GCS pointer/report generations，並保存原 production 成功 deployment ID／manifest。任何 Direct Upload 不明、資料契約、8358、ETF、Chromium或事後指紋失敗都以 Cloudflare Pages rollback API 回到原 deployment 並等待 manifest 恢復；完全成功才以 generation 0 建 `evidence/cutover/production.json`。此時 GCP scheduler 繼續保持 `PAUSED`；Terraform 對 dispatcher 的 `paused` 欄位明確 `ignore_changes`，所以後續 apply 不得提前恢復它。先合併 PR #45、驗 default branch 七個 hosted cron 已消失但手動救援／mirror schedule 仍在，並排空 hosted writer queue。之後另建 fresh plan，在同一次 apply 原子設定 `cutover_enabled=false` 與 `publish_target=production`，並再次明確傳入相同 production project/URL；讓一次性 cutover job／Scheduler read role 安全退場並同時切換六個 writer 的 project／URL／production secret／arg revision、移除兩個 shadow accessor且保留 production accessor。任何 replacement 或無關資源變更都必須停止。兩個 mode 值不可同時為 `true`／`production`，Terraform 會以 precondition 拒絕。最後才用明確的 Scheduler resume 操作恢復排程、驗一個自動 HTTP 200 tick 與 production 完整契約。Production writers 自己也會驗 marker 的五日 suffix、project 與 URL；只改 tfvars 不能繞過。

五日 gate 只證明自動排程可靠，完整資料遷移另有一次性硬閘門。正式 cutover 在已持有 global writer lease 時，從 GCS `bootstrap/preloaded/` 重新下載精確四檔並確認前後 generation 集合不變，安全還原 run `29864530639` source DB/site，再稽核當下 `authority/current.json` 指向的 candidate DB/site。`scripts/ops/audit_full_history_migration.py` 逐一比較所有來源 schema 與 primary key（不是抽樣），對 39 個歷史表要求來源 key 全為候選子集合及 keyed 日期範圍不倒退，並要求來源 manifest 所有 per-stock D/W/M/analysis URL 在候選仍有非空檔案。明示重建的 `stock_segment_map` 與 rolling-five `strategy_lab_snapshot` 舊 key 可不在 live candidate，但必須仍在已驗 hash/generation 的 source archive。`status=success` 的 schema-v2 報告以 generation 0 保存到 `evidence/migration/full-history-v2/<release>/<sha>.json`，其 generation/SHA、source object generations 與 latest authority release 綁入 schema-v2 cutover marker；每個 production writer 取 lease 前會再次驗證。任何失敗、舊 candidate 報告或 source generation 漂移都不得進 cutover。

準備階段的 `cutover_enabled=true`／`publish_target=shadow` apply 只可新增手動 cutover job、Scheduler read 最小權限與 production-secret accessor，不可因為先填 production URL 而改版六個 shadow writer。一次性 cutover job 必須明確使用 `deletion_protection=false`；它不是 persistent authority，否則 marker 完成後的原子 production apply 會被 Cloud Run deletion protection 卡住。只有 marker 已提交後，才可在同一個 plan 把 `cutover_enabled=false` 且 `publish_target=production`，一起移除一次性 cutover job／專用 Scheduler read role，並把六個 writer revision 切換到 production project、URL、secret pair 與 `--publish production`；production secret accessor 因 writer 仍需使用而必須保留。

PR #45 本身已預備最後的 hosted-cron 關閉：上述七個 writer/watchdog workflow 只刪 `schedule`、保留 `workflow_dispatch`；`mirror-oci-caches.yml` 的 03:30 schedule 與所有手動救援不動。因 PR 仍為 Draft，default `main` 現行 cron 不受影響。必須先完成 GCP cutover marker 與 cutover job 內建的 production 完整 smoke，才能在 scheduler 仍暫停時合併 PR #45 讓 cron 刪除生效；合併後才切 production writer templates 並恢復 scheduler。這個順序禁止 GCP 與 hosted cron 同時成為 production writer。不得合併 Oracle PR #44。

Cloud Run Jobs 的 CPU／RAM 有月免費額度，但 10 GiB dedicated ephemeral disk 以 GiB-hour 計價，正常排程預估為每月數角美元而非嚴格零元；Terraform 建立 TWD 35 budget 告警，但 Google budget 不是硬停機開關。Artifact Registry 以 `DELETE tag_state=ANY` 搭配優先的 `KEEP most_recent_versions=2`，同時涵蓋 tagged／untagged 版本，只保留 live 與一版 rollback；不可加回七日 age floor，否則五日觀察期間會暫存所有大型 build（2026-07-31 曾累積 12 版、約 10.3 GB）。Google cleanup 是背景工作，套用後約一日內收斂，不得在未核對 Cloud Run 所有 image digest 前手動刪除。運算權威與 bucket 均放 `us-west1`，避免每輪跨雲下載 DB 的流量與延遲。每日 backup 會先建 SQLite logical snapshot、本機隔離還原，再上傳 GCS `backups/releases/` 並下載四檔重驗；byte-identical latest/historical evidence 與獨立 final-guard marker 都成功後才可被五日 gate 接受。`r2_backup_enabled=false` 是預設且足以驗收；R2 若日後啟用只作可選第三份副本，從不作 live SQLite 或必要依賴。

GCP IAM 不使用預設帳號作捷徑。Cloud Build 固定使用 `twn-stock-builder`，所有 Jobs 使用 `twn-stock-pipeline`，dispatcher／Scheduler 分別使用自己的 service account。2026-07-31 稽核證明 Compute Engine default service account 未被任何 live resource 引用，且以 30 日視窗查詢現有 audit log 無活動，因此已移除其 Google 自動授予的 project `roles/editor`；不要加回。Terraform 以 `google_project_default_service_accounts.deprivilege` 固定 `DEPRIVILEGE`，保留帳號但持續移除自動基本權限，禁止改成 `DELETE`／`DISABLE`。未來新增資源必須配置專用最小權限帳號。Authority bucket 維持 uniform bucket-level access、`public_access_prevention=enforced`，IAM 不得出現 `allUsers`／`allAuthenticatedUsers`。

Cloud Run 容器根 cgroup 不一定暴露 `memory.peak`。Writer／backup 若確定在 Cloud Run、工作 terminal-success 且 host swap 精確為 0，資源證據會改以明確標記的 `process-tree-rusage-upper-bound` 保存父程序 maxRSS 加最大已等待子程序 maxRSS；被外層絕對時鐘 supervisor 包裝的 `mainforce` 還必須驗證傳入 PID 等於 live parent，並把該 `/proc/<pid>/status` 的 kernel `VmHWM` 加入上界。五日 gate 會重算完整上界並要求不超過配置 RAM 的 90%，且 cgroup OOM 欄位必須保持 unavailable，不能補成假 0。任何失敗、非 Cloud Run、有 swap、supervisor 身分／峰值缺失或算式不一致都 fail closed；Oracle 仍只接受 systemd unit-wide cgroup-v2。

## Oracle Always Free 遷移執行手冊（2026-07）

GitHub-hosted Actions 月額度用完時，正式替代架構是 Oracle Cloud A1 常駐排程主機 + 原有 Cloudflare Pages CDN。這不是把網站搬離 Pages：使用者仍讀靜態 CDN，Oracle 只負責盤後 SQLite 計算、匯出與 Direct Upload；未來低延遲 AI POST 請求應另放 Cloudflare Worker（並用 Durable Object／D1／KV 保存精簡狀態），不要開放 A1 的 FastAPI 到公網，也不要讓 AI 請求直接掃 400MB 級 SQLite。

遷移目前採雙軌：Oracle 的 `TWN_STOCK_PUBLISH=shadow` 只寫 `oracle-shadow` preview；GitHub-hosted writer schedules 在交易式切換前保留作 rescue。2026-07-21 起 hosted jobs 因 Actions billing gate 在零步驟即失敗，正式站停在 2026-07-20，因此五日驗收以官方 TWSE 交易日與 Oracle 自身 freshness/coverage 為 authority，舊 production 只作非阻擋 UI／歷史 baseline；不可假裝 stale production 是同日 comparator，也不可在 Oracle bootstrap/驗收前把 rescue schedule 先刪掉。

### 1. 免費資源與網路配置

- Home region：新帳號選東京 `ap-tokyo-1`；既有帳號 home region 不可改，沿用既有區域。
- Compute：`VM.Standard.A1.Flex`，正式目標 2 OCPU、12 GB RAM，Ubuntu 24.04 ARM64。若 home region 持續回覆 `Out of host capacity`，先只在 shadow bootstrap 降為 1 OCPU／12 GB；AUTO 與三個 fault domain 仍重複失敗時，可再用 1 OCPU／6 GB 取得容量。6 GB 僅是 acquisition/shadow 事故降級組態，先驗證完整排程耗時、記憶體峰值、備份還原與 Chromium，未通過前不切正式 authority；必要時原地擴回 12 GB，容量恢復後再擴回 2 OCPU。
- Storage：50 GB boot + 50 GB block volume，保留其餘 Always Free block 配額作復原空間。
- Network：VM 有 ephemeral public IP 只供 outbound；security list 沒有 Internet ingress。管理連線走同 subnet 的 OCI Bastion private endpoint，只允許 VCN 內 TCP/22；Terraform 必須在 A1 與臨時 waiter 的 `agent_config` 明確把 `Bastion` plugin 設為 `ENABLED`，不能依賴映像檔預設值。
- IaC：`ops/oci/terraform/`。不要把 Cloudflare、GitHub、FinMind、R2 或 SMTP secret 傳進 Terraform variable 或 user-data；Terraform 1.12+ state 使用 OCI native backend，bucket 必須 private、versioning enabled，`backend.hcl` 只放 bucket/namespace/key/region，credential 只由 `~/.oci/config` 或環境提供。

先建立 OCI API key、取得 tenancy/user/compartment OCID 與 fingerprint，複製 example（實際 tfvars 已被 `.gitignore` 的 `*.tfvars` 規則排除前，務必確認不要 commit）：

```bash
cd ops/oci/terraform
cp terraform.tfvars.example terraform.tfvars
cp backend.hcl.example backend.hcl
# 先建立啟用 versioning 的 private Object Storage bucket，再填入 namespace。
terraform init -backend-config=backend.hcl -migrate-state
terraform fmt -check
terraform validate
terraform plan -out oracle-a1.tfplan
terraform apply oracle-a1.tfplan
```

Terraform 需 1.12 以上，state authority 是 OCI native backend，不再是單一本機 ignored `terraform.tfstate`。Bucket 必須 private 並啟用 object versioning；OCI backend會鎖定 state。API credential 只從 `~/.oci/config`／環境取得，不能寫入 `backend.hcl`、plan 或 repo。初次 `-migrate-state` 後，以 `terraform state pull` 保存一份加密離線演練副本並確認 Object Storage有 state與歷史版本，再做 A1 import。

若 A1 顯示 out of capacity，不要改付費 shape 或提高資源；先換同 home region 的 availability domain（若該 region 有多個 AD）重試。像 Tokyo 只有單一 AD 時，可用 `instance_fault_domain=FAULT-DOMAIN-1..3` 做有界重試，再暫以 `instance_ocpus=1`、`instance_memory_gb=12` 建立 shadow；AUTO 與三個 fault domain 仍持續只回覆 host capacity 時，最小可改為 `instance_memory_gb=6` 繼續 acquisition。所有 placement 仍無容量時屬 Oracle 外部容量阻塞，不得改用付費 shape。1 OCPU／6 GB 的完整 exporter 時間、記憶體峰值、備份還原與 Chromium smoke 必須實測，未達盤後時限不得切 production，必要時先擴回 12 GB、容量恢復後再改回 2 OCPU。`cloud-init` 會格式化新 50 GB data volume、掛載 `/srv/twn-stock`、建立 4 GB swap、安裝 Python 3.11.15、Node 22.23.1 與 Wrangler 4.112.0，並在主機產生 read-only GitHub deploy key。這裡的「新」必須由 `blkid` 與 `wipefs` 同時無 signature，且全 device 逐 byte 讀取皆為零才成立；否則絕不可執行 `mkfs`。重用卷必須已為 label `twn-stock-data` 的 ext4，掛載後 UUID 與 probe 一致，並存在內容綁定該 UUID/label、owner/mode 精確為 `twnstock:twnstock 0640` 的 `.twn-stock-data-volume`；`blkid`/`wipefs` 任一曖昧、非零無 signature 卷、錯檔案系統／fstab 或 sentinel 不符都 fail closed。重用卷上所有 privileged directory 與 4 GiB single-link root swapfile 都從 mount dirfd 以 `O_NOFOLLOW` 逐 component 建立／開啟；不可用 root `install -d`、`chmod` 或 path-based `fallocate` 穿越既有 twnstock symlink。repository 是 private，故 cloud-init 不含 GitHub credential、也不直接 clone；systemd 與 Chromium 會在 deploy key 授權後的 release install 完成，排程仍保持 disabled，直到可信 cache bootstrap 成功。

診斷時要分開「租戶 service limit / quota」與「實體 host capacity」。先查 A1 實際 usage、Limits/Resource Availability、quota policies 與 block-volume usage，再用 Oracle 官方 [Compute Capacity Report](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/compute/compute-capacity-report/create.html) 比對 AUTO／三個 FD。Limits/Resource Availability 回報的 available headroom 不是 Always Free 額度或實體 host capacity，不同 scope 的數值也不可相加。2026-07-22 10:51 的基準是 A1 OCPU／memory usage=0、無 quota policy、儲存尚餘 150 GB，但 1 OCPU／6 GB 的四個 placement 仍全部 `OUT_OF_HOST_CAPACITY`，所以是 Tokyo 主機池不足。Capacity Report 不會建立 instance 或 reservation，但僅作診斷；實際 launch 仍是最終權威。不要因此開付費 reservation、轉非 home region，也不要把尚可建的第二台 1 GB E2 當成 SQLite／exporter 替代品。

#### Tokyo A1 容量重試器（僅限容量事故）

若 1／2 OCPU、未指定 fault domain 與三個 fault domain 都實測 `Out of host capacity`，可暫設 `capacity_waiter_enabled=true`。Terraform 此時不直接建立 A1／data volume，而建立一台 Always Free `VM.Standard.E2.1.Micro`（50 GB boot）、只匹配其 instance OCID 的 dynamic group，以及三條 launch 所需 policy（`manage instance-family`、`manage volume-family`、`use virtual-network-family`）。Waiter 沒有公開 ingress，也不保存使用者 API key；它用 instance principal 每十分鐘輪替 fault domain，預設目標為 1 OCPU／12 GB A1、50 GB boot + 50 GB data，在所有 placement 重複只回覆容量不足後可改用 1 OCPU／6 GB acquisition fallback。總 block volume 峰值 150 GB，仍低於 Always Free 200 GB。A1 與 data volume 成功且 attachment 成為 `ATTACHED` 後 timer 自動停用，結果寫在 `/var/lib/twn-stock-capacity/success.json`。

不可在 oneshot 執行中 stop／kill service 來改 live target。先停 timer、讓該輪自然結束，再確認無 `success.json`、`pending-instance-id`、同名 A1、data volume 或 attachment。在 timer 保持停止期間，先將 `/etc/twn-stock-capacity/target.env` 與 `/etc/twn-stock-capacity/shape-config.json` 分別以 temp + chmod + rename 原子寫入，再讀回驗證 `TARGET_MEMORY_GB`、`memoryInGBs` 與 OCPU 完全一致；接著更新 ignored `terraform.tfvars` 的 `instance_ocpus`、`instance_memory_gb`，重查一次上述 absence gates，才可重啟 timer。這項調整不可觸碰 `/var/lib/twn-stock-authority-transfer`、不可重跑 cloud-init、不可 Terraform apply（否則可能重建 E2 並遺失快取）。若發現 pending/A1，保留目標設定讓下輪做唯一性與 drift 驗證，不可 rollback 或刪除那筆資源。

重試 placement 依 `AUTO`（交給 OCI 選 FD）→ FD1 → FD2 → FD3 輪替，region 不可寫死。每輪只可重用一筆同名 instance／volume／attachment，並逐欄比對實際 A1 shape/image/OCPU/memory/AD/required tags、50 GB volume/AD/tags 與 paravirtualized attachment/device；多筆、錯規格或錯 tag 一律 fail，不可把第一筆當成功。`success.json` 原子寫入實際觀測 image、shape、容量、AD/FD/tags/volume/attachment；import 前把 `arm_image_ocid` 設為該 image，避免等待期間 Ubuntu latest image 更新造成 Terraform 想 replacement。A1 cloud-init 會等候 waiter 後掛的 data volume 最多 30 分鐘。`bastion_client_cidrs` 必須是目前管理端 `/32` 或可信網段，Terraform 會拒絕 `0.0.0.0/0`／`::/0`。

成功後不可直接 `terraform apply`，否則 Terraform 尚未接管 waiter 建立的三個資源。先從 waiter 讀取 `success.json`，把 `arm_image_ocid`、`instance_fault_domain`、`instance_ocpus`、`instance_memory_gb` 分別設為檔內實際 `image_id`、`fault_domain`、`ocpus`、`memory_gb`，並設定 `capacity_waiter_enabled=false`，再依序 import：

```bash
terraform import 'oci_core_instance.pipeline[0]' <instance_id>
terraform import 'oci_core_volume.data[0]' <volume_id>
terraform import 'oci_core_volume_attachment.data[0]' <attachment_id>
terraform plan
```

Plan 必須證明 A1／data／attachment 都不會 replace 或 destroy，但此時**不可 apply**：先保留 E2 waiter、已驗證 transfer bundle、dynamic group 與臨時 policy，直到 A1 收到同 hash bundle、authority bootstrap 成功，而且第一份 backup 通過隔離還原演練。Waiter timer 已在成功時自行停止；E2 只能保存 transport bundle，不得在 1 GB RAM 上跑 exporter。達到上述三項 gate 後才重跑新的 plan／apply 清除 E2 與臨時 IAM，不能套用這裡保存的舊 plan。

### 2. Bastion、secret 與 runtime 檢查

用 Terraform output 的 bastion ID、instance private IP 建立 managed SSH session。登入後先檢查：

```bash
cloud-init status --wait
node --version
wrangler --version
findmnt /srv/twn-stock
```

repository 是 private。先在主機執行 `sudo cat /root/.ssh/twn-stock-deploy.pub`，把公鑰以 **read-only deploy key** 加到 GitHub repository（不要勾 Allow write access），再執行 `sudo /usr/local/sbin/finish-twn-stock-bootstrap`。私鑰只留在主機 `/root/.ssh/twn-stock-deploy`，不複製回本機、不進 Terraform state。完成後才會出現 `/opt/twn-stock/current`、runtime、Chromium 與 systemd units。

`finish-twn-stock-bootstrap` 成功後才檢查 runtime 與 units：

```bash
/opt/twn-stock/runtime/venv/bin/python --version
systemctl list-unit-files 'twn-stock-*'
systemctl list-timers 'twn-stock-*'
```

第一次 authority bootstrap 會從 repository Actions secrets 建立封閉的 shadow 設定：只接受 Cloudflare token/account 與可選的 FinMind token，並覆寫 `/etc/twn-stock/pipeline.env`、`/etc/twn-stock/secrets.env`。因此 bootstrap 前不要先加入 R2／SMTP 或自訂 public controls，否則會被有意移除。先確認 repository 的 `CLOUDFLARE_API_TOKEN`、`CLOUDFLARE_ACCOUNT_ID`（以及需要時的 `FINMIND_TOKEN`）正確；bootstrap 成功後，再依 `ops/oci/pipeline.env.example`／`ops/oci/secrets.env.example` 補回 R2、SMTP 與其非機密控制，並固定權限為 `root:twnstock 0640`、`root:root 0600`。`TWN_STOCK_PUBLISH=shadow` 不可漏；systemd 以 `EnvironmentFile` 在降權前載入，root script 不得 `source` runner-controlled env。Cloudflare token 只需 Pages 專案 edit 權限，R2 使用專用 bucket token，內容不可貼進 issue、Actions log 或 shell history。

### 3. 救出 GitHub cache 並建立第一個 authority

GitHub Actions cache 的 archive 不能用一般 cache REST endpoint 直接下載。

先清掉在 A1 不存在時累積的舊 self-hosted queue。特別是每日 03:30 的 `mirror-oci-caches.yml`：舊 mirror job 比 bootstrap 早排隊時，GitHub 可能在 runner 剛上線就先指派它。只取消已確認 stale／零 step 的 queued mirror 與過期 bootstrap，不取消 hosted production writers；安裝 runner 前再確認 mirror 與 bootstrap 兩個 workflow 的 queued 清單都為空，不要把整個 repository 的其他 queue 當成必須清除的目標：

```bash
gh run list --status queued --limit 100
gh run list --status queued --workflow mirror-oci-caches.yml
gh run view <stale-run-id> --json status,jobs,url
gh run cancel <stale-run-id>
gh run list --status queued --workflow mirror-oci-caches.yml
gh run list --status queued --workflow bootstrap-oci-authorities.yml
```

然後產生一個短效 repository runner registration token，透過 Bastion 執行：

```bash
sudo bash /opt/twn-stock/current/ops/oci/bin/install-github-runner.sh
# Paste the short-lived token only at the hidden prompt.
```

installer 只能由 root 執行且不接受 positional argument；token 可由隱藏 prompt、短命 `RUNNER_TOKEN` 或非互動 stdin 傳入，環境變數會立即 unset，stdin 會清掉 PowerShell 5 的 UTF-8 BOM／CRLF。Installer 以 runner 官方支援的 `ACTIONS_RUNNER_INPUT_TOKEN` 經最小化 environment 交給 `config.sh`，不使用 `--token` argv，且註冊時要求 `twnrunner` 沒有其他程序。不要把 token 放在 command line、EnvironmentFile、unit 或 log。`/opt/actions-runner` 必須完全不存在且不是 symlink；若已有 runtime／fixed service，先到 GitHub repository Settings 明確移除舊 runner，再停用並移除本機 `twn-stock-github-runner.service` 與 runtime，不要直接重跑覆蓋。只要已開始呼叫 GitHub registration，即使 config 回傳失敗也屬遠端狀態不確定，installer 會保留 runtime 供檢查 repository runner list 與明確 deregistration；只有 registration 前失敗才清除本輪新建 runtime。

runner 固定版本 2.336.0，使用獨立 `twnrunner`（不是 `twnstock` authority owner），label 是 `self-hosted,Linux,ARM64,oci-bootstrap`。它以 root-owned `twn-stock-github-runner.service` 固定降權成 `twnrunner`，不執行可被 job 改寫的 `svc.sh`；primary group 只能是 `twnrunner`，唯一 supplemental group 是讀取 bootstrap bundle 所需的 `twnstock`。設定含 `--disableupdate` 以維持 version/hash pin；依 [GitHub self-hosted runner update contract](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)，新版本可用後 30 日內必須人工更新 pin 與 SHA，critical security update 則可能更早停止派 job。這是後續每日 mirror 仍會使用的 persistent runner，不可改成 ephemeral，也不可在每個 job 後刪除 credentials。相關程式合併至 default branch 後，手動 dispatch `Bootstrap OCI authorities from the last good GitHub caches`。Runner 只有兩條無參數 sudo：bootstrap 成功前的一次性 root helper，以及永久 sudo-as-`twnstock` 的固定路徑 mirror snapshot helper；不可增加任意 shell/path。Workflow 只在這台 self-hosted runner 執行，依序：

1. 清空 persistent workspace，用 SHA-pinned `actions/cache/restore` 還原最新 default-branch `static-market-db-`。
2. 還原最新 `static-pages-dist-`。
3. 以 SQLite `.backup` 消除 WAL 依賴並跑 `quick_check`。
4. Root helper 先停用全部 persistent timers，以 mount dirfd `O_NOFOLLOW` 安全準備 root-only sealed 與 backup/release 目錄，再把 runner staging 的 DB、site、public env 與 secret env 封閉集合複製進新建的 root:root 0700 sealed snapshot，拒絕 symlink、hardlink、special file 與 path escape；DB 上限 8 GiB、site 上限 20,000 files／4 GiB、每份 env 上限 1 MiB，封存完成後還必須按 filesystem block rounding 與 metadata allowance 保有「第二份 promotion copy + 8 GiB」空間。之後只對 sealed bytes 套用 closed env whitelist、mount/sentinel 與完整 manifest/file contract，驗證全部台股 analysis+D/W/M、海外 D/W/M。DB 另必須有至少 1,800 檔四碼股、manifest 最新 authority target 當日的正值 8358 K 線，且同日至少 1,800 檔有正值 OHLCV；site 必須用同 target 通過實際對應的 full／kline／ETF contract，同 target 有兩個 incremental kind 就兩個都驗。實際複製 immutable release 後、切換 current symlink 前，會在 pipeline lock 內再查一次真實 free space；不足 8 GiB 就刪除本輪 partial DB/site release 並 fail closed。Bootstrap snapshot 的 8358 analysis 必須 computed，K 線可為 computed 或已驗證的 incremental snapshot；不可驗完 runner 可改寫來源後再延遲複製。
5. 建立 immutable DB/site release與原子 current symlink；普通 authority verify 可能 checkpoint SQLite，因此先讓它獨占 pipeline lock 完成，再重新取得 lock 驗 activated linked authority並 fsync promoted DB、site 全部 regular files/directories、release path 以及 `db`/`site` current symlink parent directories。這些 durability gate 完成後才能 enable Persistent timers、寫 one-shot `bootstrap-complete` marker並移除 bootstrap sudo rule，避免斷電後 marker 比 authority bytes 更先落盤。

可用 CLI 觸發及觀察：

```bash
gh workflow run bootstrap-oci-authorities.yml --ref main
gh run list --workflow bootstrap-oci-authorities.yml --limit 3
```

若 runner 無法還原 cache，不可從空 DB 建正式站。保留 hosted workflow，等待 GitHub 額度重置後產生可攜 artifact，或最後才以 `full/bootstrap` cold build；cold build 仍必須通過完全相同的 production gates。

若 A1 尚未取得，可先把 repository 內單一檔案 `ops/oci/bin/install-cache-stager-runner.sh` 經 Bastion 上傳到 E2 waiter 的 `/tmp`，再在 E2 執行：

```bash
sudo bash /tmp/install-cache-stager-runner.sh
# 只在隱藏 prompt 貼上短效 repository runner registration token。
```

這是獨立的 E2 安裝器，不能改用 A1 的 ARM installer。它固定驗證官方 Actions runner `2.336.0` Linux X64 SHA-256，建立無 sudo、無 `twnstock` 群組的 system user `twnrunner`，並以 `twnrunner:twnrunner 0700` 建立 `/var/lib/twn-stock-authority-transfer`。Runner label 固定為 `oci-cache-stager`，使用 `--ephemeral --disableupdate`，systemd 只啟動這一次而不 enable；installer 以 UID-scoped iptables 只拒絕 `twnrunner` 連 OCI metadata HTTP/80，避免 job 取得 waiter instance principal，但保留同 IP 的 OCI DNS/53，不能改成封鎖整個 `169.254.169.254`。處理一個 job 後 runner 會停止並刪除本機 credentials。Registration token 不接受 positional argument、不寫 EnvironmentFile／unit／log；可從 `/dev/tty` 隱藏讀取、短命的 `RUNNER_TOKEN` shell environment，或非互動 stdin 傳入。stdin 路徑會移除 Windows PowerShell 5 自動加入的 UTF-8 BOM／CRLF；註冊時同樣透過官方 `ACTIONS_RUNNER_INPUT_TOKEN` 而非 argv，且必須沒有其他 `twnrunner` 程序。註冊後立即 unset 並刪除 configure diagnostics。註冊前失敗會清除 installer 專用 runtime root 以便安全重試；一旦開始註冊，即使 config 回傳失敗也保留 runtime 供明確 deregister，不製造無法移除的 orphan runner。

E2 的 `/opt/actions-runner-cache-stager` 與 fixed service 必須在安裝前完全不存在；`twnrunner` 的群組集合必須精確只有 primary `twnrunner`，不能加入 `docker`、`lxd`、`disk` 或任何 supplemental group，workflow 第一個 step 也會重驗。註冊開始後若 config/start 中斷，cleanup 會先停 fixed service，但保留 runtime 與 UID-scoped metadata deny，直到 operator 明確檢查 GitHub runner list、deregister 並 teardown；不可先移除 firewall 讓可能仍在線的 runner 取得 instance principal。

接著手動執行 `Stage production caches on the temporary OCI transfer runner`。Workflow 第一個 step 會硬性要求執行帳號正是 `twnrunner`、transfer root 不是 symlink，且 owner/mode 精確為 `twnrunner:twnrunner 0700`；用 root、`ubuntu` 或寬鬆目錄手裝都會 fail closed。它不讀 repository secrets，先清理 workspace，再逐一驗 DB stock/K-line count、manifest 全部實體 JSON、8358 與 SHA256，最後將 production cache 壓縮到 `/var/lib/twn-stock-authority-transfer/current`；不執行 pipeline、不啟 timer、不發布。

Job 完成後先以 root 讀 `current/SHA256SUMS` 並在 E2 原地執行 `sha256sum -c`。A1 建好後才以 VCN/Bastion 搬到 data volume，在 A1 再驗一次 SHA256。即使 A1 已收到 bundle，也要保留 E2 instance 與 transfer 目錄，直到 authority bootstrap 及第一份 restore-tested backup 都成功；之後才停止並移除 `twn-stock-cache-stager-runner.service`、`/opt/actions-runner-cache-stager`、transfer 目錄與 E2 `twnrunner`，並依下方 cleanup gate 透過 Terraform 銷毀 E2 waiter。這是縮短 bootstrap 的 secret-free transfer bridge，不是讓 1 GB E2 接手網站。

若 A1 建立時 GitHub cache 仍存在，維持預設來源即可：

```bash
gh workflow run bootstrap-oci-authorities.yml --ref main -f authority_source=github-cache
```

若 cache 已過期或要明確使用先前驗證的 portable bundle，先經 Bastion 把 E2 的實際 release（不是 `current` symlink 本身）或本機同 hash 副本放到 A1 暫存目錄，再用 root 固定到 data volume；不要直接把 transfer 目錄設成 DB/site authority：

```bash
sudo install -d -o root -g twnstock -m 0750 \
  /srv/twn-stock/bootstrap-transfer \
  /srv/twn-stock/bootstrap-transfer/current
sudo install -o root -g twnstock -m 0640 \
  /home/ubuntu/authority-transfer/SHA256SUMS \
  /home/ubuntu/authority-transfer/authority.json \
  /home/ubuntu/authority-transfer/chip_strategy.db.zst \
  /home/ubuntu/authority-transfer/site.tar.zst \
  /srv/twn-stock/bootstrap-transfer/current/
sudo bash -lc 'cd /srv/twn-stock/bootstrap-transfer/current && sha256sum -c SHA256SUMS'
gh workflow run bootstrap-oci-authorities.yml --ref main -f authority_source=preloaded-bundle
```

Workflow 會先要求 `/srv/twn-stock` 確為 data volume、sentinel 存在，bundle 目錄精確為 `root:twnstock 0750`、四個 regular files 精確為 `root:twnstock 0640` 且沒有第五個檔案。`scripts/ops/restore_authority_bundle.py` 再驗 cache key 只能是 production `static-market-db-`／`static-pages-dist-`、三個 SHA-256、兩個 zstd stream、SQLite quick-check／1,800 股票／8358，以及 tar 只能含正規 regular files/directories；路徑逃逸、link、device、重複檔名或過量內容一律 fail closed。通過後也只是建立 unprivileged import staging，仍須由同一個 root bootstrap helper 跑完整 DB/site/8358 contract、原子提升 authority 並啟用 timer。第一個 restore-tested backup 成功前，保留 E2或本機至少一份相同 hash bundle；之後才清除 `/srv/twn-stock/bootstrap-transfer/current`。

Bootstrap 成功後，先按上一節補回可選的 R2／SMTP 設定（沒有 R2／SMTP 也可執行本機演練），再立即建立第一份備份並要求實際隔離還原成功：

```bash
sudo systemctl start twn-stock-backup.service
sudo jq -e '.status == "success" and (.backup_release | length > 0)' \
  /srv/twn-stock/state/last-backup-verify.json
```

只有 A1 上的 bundle hash、authority bootstrap、上述 restore drill 三者全數通過，才可在 Terraform 目錄重新產生 cleanup plan。逐項確認它保留已 import 的 A1／data volume／attachment與既有網路，只移除 E2 waiter、其 boot volume、instance-ID dynamic group 和三條臨時 policy，然後才 apply；完成後再確認 A1 data volume 仍掛載且 E2 boot volume 已消失：

```bash
terraform plan -out oracle-a1-cleanup.tfplan
terraform show oracle-a1-cleanup.tfplan
terraform apply oracle-a1-cleanup.tfplan
```

不要在第一份可還原備份前刪除 E2 transfer 或套用 cleanup，也不要讓臨時 IAM 留到五個交易日 shadow 驗收期。

### 4. Candidate、promotion 與排程契約

所有 timer 都呼叫 `scripts/ops/oci_pipeline.py`。全域 `flock` 等價鎖確保任何時刻只有一個 writer；每輪從 `/srv/twn-stock/db/current` online-backup 到 `/srv/twn-stock/db/releases/<run-id>`，只對 candidate 執行原有腳本。DB 與 site 有兩個 promotion point：資料 gate + `quick_check` 通過即可提升 DB；site 必須再通過 exporter、Wrangler 與線上 8358 四資產 smoke。這讓 Cloudflare 暫時失敗時不會丟失當天行情，也不會拿半套網站蓋掉上一版。

主機必須先由中央 `oci_pipeline.py validate-root` 通過 mounted ext4 UUID/label-bound sentinel 與至少 8 GiB free-space gate；所有 systemd/shell/workflow mutation 都不可用較弱的 `test -f` 取代。Pages upload 後以 candidate manifest SHA-256 確認讀到本次版本，再檢查 exact expected session、market-wide assets、策略、ETF 與 8358；最後用共用 Chromium 實際載入首頁、chart canvas、ETF 工作台。若已上傳的 candidate 失敗，coordinator 會立即 Direct Upload `site/current` 回同一 branch 並 hash 驗證。Shadow mirror 只用 `oci-shadow-*` cache prefix；它永遠不能被舊 hosted production restore。切成 production 後才允許 mirror 產生 `static-*-oci-*` rescue cache。

排程（Asia/Taipei）：

| 時間 | stage | 發布／驗證 |
| --- | --- | --- |
| 平日 13:35、13:50、14:05、14:15 | `market-close` | K-line candidate、D/W/M incremental、目標 14:30 前 |
| 平日 14:25、14:35 | `verify` | authority 與當日 market-close run |
| 平日 16:20（terminal deadline 18:20） | `mainforce` | 法人 + 最新分點；單一 persistent execution |
| 平日 18:25／20:35；週六 09:30 | `full`／verify | 全站 authoritative export；在 18:20 mainforce terminal gate 後才啟動，且 18:20 不另跑 verify，避免等待同一 writer lock |
| 平日 20:40、22:40／23:05 | `etf`／verify | ETF 持股、價格、配息、toolkit |
| Tue–Sat 02:30；Sat 11:00 | `kline-backfill` | 每批 240；無 token 仍硬上限 240 |
| 平日 23:30；Sun 02:20 | `mainforce-backfill` | 平日 60、週日 240 |
| 每日 01:30／04:30 | backup／release sync | SQLite+site 備份；reviewed main 原子 release |

`mainforce` 只有 16:20 這一個 persistent execution。共用 `scripts/ops/mainforce_window.py` 在完整 coordinator 外層等待：GCP 尚未取得 authority lease，OCI 已唯讀確認 data volume 身分但尚未取得 `pipeline.lock`；17:55 才啟動 child，17:57（含）後拒絕啟動，18:18 對整個 process group 送 TERM／KILL，GCP lease 明確在同日 18:19 到期。Child 只執行一次既有 exact-date strict all-market refresh+validation；不做樣本探測，也不在 live window 修補上一交易日，歷史缺口交給 `mainforce-backfill`。因此 authority restore／clone、prerequisite、promotion、package、pointer、journal、cleanup 與 lease／lock release 全部受同一絕對截止限制；7,200 秒 Cloud Run timeout 只是額外平台護欄。既有動態 95% coverage、5% failure/untrusted 與成交量 row-floor 不變，dispatcher 不得建立第二個 mainforce execution。

`mainforce-backfill` 批次必須以 Asia/Taipei 的星期判斷，不可使用容器 UTC 日期；指定日歷史頁無分點表只能記為 `upstream_history_unavailable` 並保留 unknown，其他未預期錯誤必須使 writer 非零結束，避免不完整回填被 maintenance gate 誤當乾淨成功。

手動測試指令：

```bash
sudo systemctl start twn-stock@verify.service
sudo systemctl start twn-stock@market-close.service
sudo systemctl start twn-stock@full.service
sudo systemctl start twn-stock-backup.service
journalctl -u 'twn-stock@full.service' -n 200 --no-pager
```

Mutating stage 與 backup 必須走 systemd，才能套用 secret EnvironmentFile、`User=twnstock`、data-mount preflight、unit-wide cgroup evidence與 timeout；不要直接 `sudo -u` 跑 wrapper。唯讀 acceptance／verify 的排錯才可直接用 wrapper。

ETF report 的 `persistence_class=publishable` 才能 export；`cacheable_partial` 僅表示持股、配息都正常且已有可驗證 target price rows，可提升 DB 讓下一輪接續，但絕不部署；`reject` 丟棄 candidate。不要把安全 partial 解讀為放寬 90% freshness。

### 5. Shadow、正式切換與回復

保持 `TWN_STOCK_PUBLISH=shadow` 至少五個官方交易日，且 `TWN_STOCK_SHADOW_REQUIRED_SESSIONS` 不可設為 5 以下。`scripts/ops/oci_shadow_acceptance.py` 由 23:05 verify 與次日 01:30 restore-tested backup 自動 collect；它用 TWSE official calendar 防止整日未跑被略過，並把上一官方年度合併留在 cache，避免一月跨年窗口把未知休市日當 weekday。它驗四個 stage 時限／target／promotion、local+remote manifest hash、HTTP+Chromium、full freshness/fallback/strategy/timing、cgroup memory/swap/OOM、lock wait、磁碟與逐日備份。1 OCPU／6 GB 的硬門檻是 peak <=90%、swap <=1 GiB、zero OOM、full <=7,500 秒且仍於 20:35 前完成。每個 writer attempt 都會納入觀察；malformed/future/inverted timestamps、失敗、殘留 running、OOM、資源／磁碟／鎖異常會重置對應交易日或令整體 invalid，不能因 SQL時間篩選而消失。`kline-backfill` 與 `mainforce-backfill` 也各須在候選連續窗口內至少成功一次。尚未啟動第一個 market-close shadow 交易日前維持 `collecting`，不會讓首次可還原 backup 被誤報成五日失敗。

```bash
sudo -u twnstock /usr/local/sbin/twn-stock-run-stage acceptance collect
jq . /srv/twn-stock/state/shadow-acceptance.json
sudo -u twnstock /usr/local/sbin/twn-stock-run-stage acceptance require-ready
```

`TWN_STOCK_EXPECTED_OCPUS`／`TWN_STOCK_EXPECTED_MEMORY_GB` 必須等於 `success.json` 的實值（目前 acquisition 是 1／6），resize 時以 root 原子更新；memory 必須 finite 且至少 6，`TWN_STOCK_MIN_FREE_GB` 必須 finite 且至少 8，`TWN_STOCK_SHADOW_REQUIRED_SESSIONS` 預設 5。`collect` 在 collecting/ready 回 0，current invalid 回非 0；`require-ready` 只有 ready 回 0。每份 session/current backup 都要有 byte-identical latest/historical `awaiting_guard` JSON 與獨立 historical `.commit` marker；marker 精確綁定 evidence SHA-256、release、guarded time、elapsed 與最後 cgroup sample。`restore_verified_at` 與 marker `guarded_at` 必須依序落在次日上午 00:00–12:00，且 restored DB 在 exact authority target 上必須有正值 8358 K 線。較晚但 authority 未變的 scheduled backup 可當 current latest，不能取代各交易日 first-next-morning historical proof。

通過後採交易式切換，不能先永久改 production：

1. 預先備妥但尚未合併 schedule-removal／rollback patch；對 `twn-stock-market-close.timer`、`twn-stock-mainforce.timer`、`twn-stock-full.timer`、`twn-stock-etf.timer`、`twn-stock-kline-backfill.timer`、`twn-stock-mainforce-backfill.timer`、`twn-stock-verify.timer`、`twn-stock-backup.timer`、`twn-stock-release-sync.timer` 執行 `sudo systemctl disable --now ...`，確認九個 timer 都 disabled/inactive、對應 service 都 inactive/failed、沒有 pending systemd job，並保持 `/etc/twn-stock/pipeline.env` 為 `shadow`。不可有 active `pipeline.lock` holder。
2. 透過 GitHub API列出六個 hosted writer、watchdog、mirror/bootstrap 的 `queued`／`waiting`／`in_progress`；逐筆排空或只取消確認為 zero-step/stale 的舊工作，再在無 cron 交界的維護窗執行 `sudo systemctl start twn-stock@cutover.service`。Wrapper只允許 full production override，持久模式必須仍是 shadow，且除 acceptance 的 `collect|require-ready` 以外任何第二參數都會拒絕；coordinator在取得 writer lock 前自行驗證九個 timer/service quiescence、重建並要求 fresh `require-ready`，保存 acceptance report exact hash、其官方 session、current DB/site release+SHA 與已解析 code/runtime 路徑，取 lock 後再比一次 quiescence及所有指紋。中間任何 shadow promotion、report 改變、release-sync、較小 session參數、舊 JSON、其他 stage或直接 wrapper都不能繞過。該次 production run 會把完整已驗指紋寫入 `state/ops.db` 的 `pipeline_runs.report_json.cutover_acceptance_fingerprint`，即使聚合 acceptance JSON 日後改寫仍可追溯。這只覆寫該 unit 命令，不改持久 env；exact manifest hash、完整 contract與 Chromium任一失敗，持久模式仍是 shadow。
3. Production smoke 成功後，合併移除六個 hosted writer與 `daily-refresh-watchdog` `schedule` 的 PR（保留 `workflow_dispatch`），再次查佇列為空且 production manifest仍是剛才的 SHA；若被晚到的 hosted job覆蓋，回 shadow並重做，不可繼續。
4. 只有上述全過才用 temp+chmod+rename 原子把持久 `TWN_STOCK_PUBLISH` 改為 `production`、重啟 OCI timers；接著再跑 production verify/smoke。`validate-strategy-research` 可留 hosted，OCI mirror是self-hosted。
5. `.github/workflows/mirror-oci-caches.yml` 每日 03:30 透過固定路徑、無參數、sudo-as-`twnstock` helper 取得 validated immutable snapshot；shadow 使用不可能匹配 production restore 的 `oci-shadow-*`，production 才寫 `static-market-db-oci-*`／`static-pages-dist-oci-*` rescue cache，不執行市場抓取或部署。

回復時先把 `TWN_STOCK_PUBLISH` 改回 `shadow`，再手動 dispatch 舊 hosted workflow。Production mirror 的 `static-market-db-oci-*`／`static-pages-dist-oci-*` 仍以既有 `static-market-db-`／`static-pages-dist-` 開頭，所以 hosted rescue 可接續最後可信資料；shadow 的 `oci-shadow-*` 絕不會被 production restore。不要同時讓 OCI production 與 hosted writer 發布；Cloudflare 失敗會 Direct Upload 舊 `site/current` 並 hash 驗證，資料錯誤才把 DB symlink 指回上一個已驗證 release，再重跑 `verify`。

本機備份保留 7 日，內容是 checkpoint 後 SQLite zstd、site tar、鎖內擷取的 `authority.json` 與相對路徑 SHA256；metadata 封存 DB/site source release ID 與 source hash。每輪建立後立即由 `twn-stock-verify-backup` 在 `/srv/twn-stock/restore-drills` 隔離解壓，拒絕 archive link/path escape，要求 restored site hash 等於 snapshot source，並重跑 DB quick-check、exact target 8358、至少 1,800 檔有效 K 線與完整 target-specific site contract。SQLite online backup 是邏輯快照，可能改變 header bytes；source/restored DB SHA均以 1 MiB串流保存但不可要求相等，正確性由 SQLite與完整資料契約判定。Artifacts fsync 後，latest/historical evidence 先以 pending 寫入，重採 wall-clock/cgroup後以 byte-identical `awaiting_guard` JSON 重寫；最後 post-fsync guard 再驗 7,200 秒、12:00、memory/swap/OOM，通過後才以 `O_EXCL` 建立 historical `.commit` marker。Marker 是唯一 acceptance linearization point；缺少、孤兒、格式錯誤、digest/release 不符都不接受。任一步失敗會刪 marker/historical、還原舊 latest。歷史 JSON+marker 保留30日，可在七日 artifact 清理後繼續支撐交易日窗口；目前最新 evidence 仍須有可還原 release，精確對上 current authority，而每個 session 的首次 next-morning historical proof不可被較晚 unchanged backup覆蓋。Cloud-init/bootstrap以 mount-dirfd `O_NOFOLLOW` 預建 root-controlled `locks`、restore/evidence dirs；`locks/backup.lock`確保單飛，下次啟動只清理12小時前、strict direct-child命名且沒有 valid commit marker的 scratch/partial/draft/OUT。實際 restore失敗會刪除該 backup；resource capture失敗只將 evidence標 unavailable、保留有效 local backup並由 acceptance阻擋。R2失敗會purge本輪 partial、保留local evidence且service非零告警；finalizer失敗會purge本輪R2與uncommitted local release。Shadow acceptance告警在restore、retention與R2完成後才讓unit非零，不得反過來阻止事故備份。R2是第三份備援，不是live database。切換前仍要實做一次從該bundle建立候選release的人工還原演練，沒有通過完整gates的備份不算可用。

### 6. 免費額度與未來 AI 邊界

Terraform 不建立 load balancer、NAT Gateway、Database service 或付費 shape。A1 Always Free 可能有區域容量不足與閒置回收政策，因此 production 必須保留 GitHub rescue 與 R2/本機備份。Cloudflare Pages 保持前端 authority；未來 AI 功能用 Worker 接收短請求、驗證使用者與限流，再呼叫模型 API。模型金鑰只在 Worker secret，Oracle 不開 inbound web service；需要的市場摘要應從小型已匯出資料或專用精簡索引讀取，不能讓每次聊天觸發全市場 refresh。

## 結論

若硬條件是「完全免費」且要讓網頁最快，前台首選仍是：

- 平台：Cloudflare Pages Free
- 資料更新：切換前為 GitHub-hosted Actions；切換後為 Oracle A1 systemd
- 資料儲存：切換前為 Actions cache；切換後為 Oracle immutable SQLite releases，並鏡像回 Actions cache
- 前端資料：排程預先匯出 `frontend/public/static-api/*.json`
- 網頁：Vue/Vite 靜態檔，由 Cloudflare 全球 CDN 提供

正式站：<https://twn-stock-market-analysis.pages.dev/>

前台沒有常駐 backend、沒有 Postgres、沒有 Koyeb instance；Oracle A1 僅做背景批次且限制在 Always Free 配額。使用者開頁時只讀 Cloudflare 靜態檔與 JSON cache，不等待資料抓取。

## 為什麼不是 Koyeb

Koyeb 有 free tier，但不是完全免費 production 架構：免費 web service 會 sleep，免費 database 也有 storage 與 monthly active compute 限制。只要需要穩定不睡、更多 DB compute 或更大的儲存，就會進入付費路徑。

## 免費平台比較

| 方案 | 免費條件 | 速度 | 適配本 repo | 判斷 |
| --- | --- | --- | --- | --- |
| Cloudflare Pages | Free tier 含 unlimited static requests/bandwidth、500 builds/月 | 全球 CDN，靜態檔最快 | 需改成靜態 JSON cache | 首選 |
| GitHub Pages | 靜態免費，但私有 repo/組織條件與 CDN 彈性較弱 | 快，但全球邊緣能力不如 Cloudflare | 可用，但部署彈性較少 | 備選 |
| Vercel Hobby | 免費可跑靜態前端 | 快 | cron/serverless 對本 repo 後端不合適 | 不選 |
| Netlify Free | 靜態免費額度可用 | 快 | 可用，但 bandwidth/build minute 額度較明確 | 備選 |
| Koyeb Free | 有免費 web/db，但 DB compute 與 sleep 限制 | cold start 影響體感 | 最少改 backend，但非完全免費正式方案 | 不選 |

## 部署方式

本 repo 已提供 GitHub Actions workflow：`Deploy static site to Cloudflare Pages`。

需要的 GitHub repo secrets：

```env
CLOUDFLARE_API_TOKEN=<Cloudflare API token with Pages edit permission>
CLOUDFLARE_ACCOUNT_ID=<Cloudflare account id>
```

可選的 `FINMIND_TOKEN` 只供十年 K 線漸進回補提高每小時額度。未設定時，`scripts/backfill_kline_history.py` 即使收到更大的 `--limit` 也會把有效批次硬上限設為 240；有 token 時才可由維運者依帳號額度調高。平日與週六排程預設仍是每批 240 檔。

首次部署：

1. 先在 Cloudflare Dashboard 建立 Pages 專案 `twn-stock-market-analysis`，production branch 設為 `main`；也可在已登入 Wrangler 的環境執行 `npx wrangler pages project create twn-stock-market-analysis --production-branch=main`。workflow **只做 Direct Upload，不會建立專案**。
2. 在 GitHub repo secrets 設定 `CLOUDFLARE_API_TOKEN` 與 `CLOUDFLARE_ACCOUNT_ID`。
3. 到 GitHub Actions 手動執行 `Deploy static site to Cloudflare Pages`，`project_name` 保留 `twn-stock-market-analysis`。
4. 首次完整資料建置選 `full`；若只想測部署可用 `warm`，日常盤後則用 `daily`。

workflow 會自動：

1. 還原上一輪 SQLite cache。
2. 補抓/更新 K 線、三大法人、TDCC 最新集保戶數與 ETF 持股。
3. 匯出靜態 API JSON。
4. 用 `VITE_STATIC_API=true` build 前端。
5. 用 Wrangler Direct Upload 部署到 Cloudflare Pages。

Python/pip 與 npm 依賴均使用 Actions cache。市場 SQLite cache key 是 `static-market-db-${{ github.run_id }}-${{ github.run_attempt }}`：同一 run 重跑也會產生新的 immutable cache，並用 `static-market-db-` restore prefix 取得最近成功快照。部署、三個每日輕量 refresh 與兩個回補 workflows 成功後會先刪到只剩最近 7 份舊 DB cache，待本次 post-save 後總數最多約 8 份；五個非部署 writer 使用 `fail-on-cache-miss`，避免以空 DB 蓋掉 production cache，deploy 保留 cold bootstrap 能力。成功完整 Pages 上傳另保存 `frontend/dist` 為 immutable `static-pages-dist-...`，快速 K 線與 ETF 發布只還原已驗證的最後快照並保留最近 3 份。清理為 best-effort，GitHub cache API 暫時失敗不應讓已完成的工作被標成失敗。

正式 workflow 呼叫 exporter 時使用 `--min-stock-count 1800 --required-stock-id 8358`。少於 1,800 檔四碼台股或遺失 `8358` 會在 build／Cloudflare 上傳前直接失敗，避免把空／殘缺 SQLite cache 發布到 production。required stock 還有逐資產硬閘門：8358 的 D/W/M K 線與 `/analysis` 四個 URL 都必須是 `computed`，K 線必須 nonempty；任一 fallback／空檔都直接失敗，不能使用全市場 1% 容錯。其他台股的 analysis fallback 或 K 線空白／fallback 影響股數，各自不得超過 `max(5, ceil(匯出股票數 × 1%))`；海外 K 線異常代號不得超過 `max(1, ceil(海外代號數 × 2%))`。請查看 `_manifest.json` 的 `error` 與 coverage 欄位修根因，不要調高門檻掩蓋回歸。

策略實驗室另有發布閘門：`/api/market/strategy-lab` 必須為 `ready`，九個指定 family ID 必須全數存在，至少四個 variants、四個不同家族各有 30 筆以上樣本，且至少一個多方家族通過 n≥30、扣成本淨期望 >0、PF>1。`stock_decisions` 缺口與無效 `market_view`（非 bullish/bearish、分數超出 -100..100 或 coverage 超出 0..1）的缺口，各自都不得超過 `max(5, ceil(匯出台股數 × 1%))`。新增兩個研究假說不能降低可執行門檻，收盤後訊號在未知隔日開盤前只能 `wait_entry_open`，不得輸出虛構的價位。重複／insufficient 家族不可湊數；匯出器先建立這個單一市場資產，再將對應決策嵌入 entry signals 與既有每股 `/analysis`。K 線研究品質隔離不算 fallback：被隔離股票仍須有偏多／偏空方向，但只能低信心、不得有 entry／stop／target；寬版匯出發現違規就直接失敗。

`.github/workflows/validate-strategy-research.yml` 是部署前的唯讀研究閘門。策略相關 PR 或手動執行時，它先以 Actions API 找出 repository default branch 最新 `static-market-db-` key，再用 `actions/cache/restore@v4` 精確還原該 production cache；不使用可能優先命中特性分支 cache 的模糊 restore。接著立即複製 DB／WAL／SHM 到 runner 暫存目錄，對副本執行 `scripts/export_strategy_research.py --min-stock-count 1800`，並上傳 `strategy-research-summary.json` 與 `strategy-research-full.json`（保留 14 日）。腳本使用 SQLite `mode=ro` 與 `PRAGMA query_only=ON`，直接重算而不寫 `strategy_lab_snapshot`，再套用正式 exporter 的同一個策略 coverage validator。workflow 權限只有 `contents: read`／`actions: read`，不讀 Cloudflare 或市場資料 secrets、不跑 Node／Wrangler、不部署、不保存 `static-market-db-`／SQLite cache，也不加入 `market-database-writer` concurrency group；Python dependency cache 可照常使用。

平日排程分四個發布／維護階段：13:45、14:05、14:20 由 `refresh-market-close` 重複嘗試股票主檔、K 線／法人與品質稽核，成功後還原最近完整 `static-pages-dist-`，只重算全台股 D/W/M K 線，驗證 1,800 檔與 8358 後直接發布，正常啟動時以 14:30 前可見為操作目標；16:20 再確認當日行情／上市上櫃法人後抓全市場最新分點；17:10 保留原 `daily` 完整 refresh、static export 與 Pages deployment；20:40、22:40 由 `refresh-etf-holdings` 更新全部國內主動式與規模前 30 的國內被動式 ETF，再把 ETF 市場資產 patch 到同一可信 Pages 快照。正式 deploy 設 `DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT=0`，不在發布 critical path 逐日補分點歷史；該工作由 `backfill-mainforce` 平日 22:20 每批 60 檔、週日 02:20 每批 240 檔另行處理。GitHub cron 是 best-effort，實際可能延遲；13:45/14:05/14:20 多次嘗試和 14:25/14:35 watchdog 降低延遲風險，但不是 SLA。腳本以台北 13:30／16:00 cutoff 與 TWSE 官方休市表解析最近應有交易日，跨夜、週末或休市不會誤驗尚未公布的今天。另有不寫 SQLite 的 `.github/workflows/daily-refresh-watchdog.yml` 在平日 14:25／14:35 與 15:05–23:05 檢查 default branch 各階段；它每輪只 dispatch 最早缺失或失敗的前置階段，23:05 先守 ETF，再以 `stock_limit=60` 補派缺失的分點回補。deploy 的 run name 帶 `pages:<project>`，守門員只把 `pages:twn-stock-market-analysis` 視為正式站健康。守門員同樣受 GitHub schedule 延遲影響，且不取代資料 freshness gate。

增量發布由 `scripts/export_incremental_static.py` 執行。`--kind kline` 必須驗證 market-close target 與股票 universe，逐檔從 SQLite 一次讀最多 2,880 根日線後衍生 D360/W200/M120，只替換對應 static URL；`--kind etf` 從快照內既有 `/api/market/strategy-lab` 讀取盤面觀點，再輸出 ETF recommendations、單一 `/api/etf/toolkit`、overview、daily changes、1/5/20/60 日 flow rankings、top holdings 與逐 ETF diff。`toolkit` 集中週頻績效、完整持股相似度組合、官方配息日曆與退休試算輸入，不拆成 per-pair／per-period 靜態檔。兩者都合併 `_manifest.json.incremental_updates`，不刪除其他資產。K 線 patch 不更新 `/analysis`，ETF patch 不重算策略，因此 17:10 完整 deploy 仍是全站權威；Pages snapshot cache miss、基底不足 1,800 檔、8358 四資產不完整或既有 fallback 超標時一律 fail closed。

完整 deploy 額外傳入 `--require-production-freshness`，在逐股匯出之前先驗證 persisted K 線／法人／分點日期、最近五日中位覆蓋與分點密度；失敗不 build、不上傳、不保存該 run cache。門檻為 K 線至少近期中位 95% 且 1,800 檔、法人至少中位 90% 且 1,600 檔、分點至少有效當日及中位各 95% 且 1,700 檔。16:20 writer 另驗證本輪 loaded/requested ≥95%、失敗與不可信各 ≤5%、source date 正確，且每檔都通過成交量感知列門檻（通常 8；低於 8 張時為 `min(8, max(1, floor(volume_lots)))`）。17:10 只有在初檢、行情／品質改寫後複檢及 exporter 終檢皆通過同一 production target 時，才沿用 16:20 已驗證快取並跳過重複的全市場 latest 分點 HTTP。歷史補齊不在 deploy 執行，但最新資料、覆蓋率與最後一道 freshness gate 不變。初檢／複檢失敗、證據缺漏或分點前 target 漂移會回到原最新資料抓取／修復路徑；若 target 在修復完成後、終檢前才改變，部署會 fail closed 並等待重跑。

### 背景抓取資料來源

- K 線：14:20 與 `daily` 先用 TWSE/TPEx OpenAPI upsert 股票主檔，讓新上市／更名不必等 cold bootstrap；接著公開行情會重抓最近 35 日，漏跑一日仍可 catch up。`full` / `bootstrap` 另補齊低於 1,280 根日 K 的全市場台股。十年 backlog 尚未清空期間，`.github/workflows/backfill-kline-history.yml` 平日 19:30（台北）及每週六 11:00 各取 240 檔 FinMind `TaiwanStockPrice` 十年區間，目標約 2,520 根；候選先跑未嘗試股票，首次輪替內依較早 `list_date` 優先（缺值退到最早已有 K 線），再重試最舊的 partial/failed。`kline_history_backfill` 記錄完成、完整區間、近期上市、部分重試與失敗；已有完整區間或可證明近期上市時，本輪 `loaded=0` 仍可標成相應 complete。FinMind 成交量在寫入時由股除以 1,000 轉張。產業地圖的海外上市領先股另存 `global_indicator_kline` 完整 OHLCV；首次或少於 240 根時抓五年，既有代號每日重疊更新近六個月，`full/bootstrap` 強制回補五年。發布時以 `industry_chain.json` 上市 leaders（排除台股重複與 COMEX 期貨）為完整母體，不以 cache 現有代號縮小範圍；cold/partial cache 超過 2% 容錯會阻止部署。
- EPS/估值：排程先同步版控核准的法人共識與題材情境，從公開新聞 RSS 發現待覆核候選，並由 TWSE/TPEx MOPS OpenAPI 同步股本。正 EPS 依自身／同業 PE，虧損股依同業 P/S；題材情境永遠不影響自動推薦。
- 公司介紹／主題：排程會重建 `stock_theme_cache`、taxonomy 與 `company_profile_cache`。公司網址由 TWSE OpenAPI `t187ap03_L`、`t187ap03_P` 及 TPEx OpenAPI `mopsfin_t187ap03_O` 取得，再抓公司官網的 title／description metadata；解析器支援一般、OG、Twitter、JSON-LD 描述與 UTF-8／Big5／CP950，拒絕明顯亂碼，且不足 24 字的 description 仍留在漸進重試佇列。Profile precedence 固定為 `curated` → `official_website` → 使用者提供的 AI Stock Map 離線 `reference` → Yahoo `reference` → `taxonomy_fallback`；AI/Yahoo 共用既有 `reference` status，AI 另帶未逐檔覆核 notice。Curated／official 勝出時，AI 摘要與分類只放在分開的 `external_reference_*` 欄位，TPEx 階層只放 `tpex_reference_*`。官網失敗要保留既有內容或明示分類暫補，不得回空。`daily` 優先補尚未嘗試者並以最多 400 家漸進輪替，`full/bootstrap` 掃完整清單。兩個離線 JSON 由人工 read-only 產生器建立並版控，不在 Actions 抓來源網站；名稱衝突、目標價、EPS、營收／獲利預估、年份／季度與百分比等時效句會隔離。AI core memberships 永遠 `is_primary=0`，curated stocks 不插 AI core rows，既有 curated／keyword primary 優先且 AI 不得改 `precise_group`。沒有正式 primary 時 per-stock active primary 保持 unknown／taxonomy fallback；AI 候選 view 不帶 metrics、events、global leaders、transmission 或 chokepoint。AI／TPEx reference 不得進 themes、策略／回測、估值、資金流、segment signal、瓶頸或證據覆蓋。
- 三大法人：排程從 TWSE/TPEx 公開資料補齊。
- 集保戶數：排程從 TDCC/政府開放資料的「集保戶股權分散表」抓最新全市場 CSV，寫入 SQLite cache 後再匯出 static API。
- ETF 工作台：完整 daily 與獨立 20:40／22:40 排程抓 TWSE ETF 清單、MoneyDJ ETF 最新持股，追蹤全部國內主動式與規模前 30 的國內被動式；cache 不足兩期時可搭配公開 GitHub CSV 主動式歷史快照。TWSE master 先要求至少 100 筆且保留前次 80%，官方配息來源冷啟動要求至少 500 筆／50 檔，後續不得跌破前次 80%；驗證失敗一律保留舊 cache。排程另以證交所 `STOCK_DAY` 補主動式尾碼 ETF 的官方 OHLCV：先以低並行抓全部 ETF 的精確 target session、只重試缺檔並通過 90% freshness gate，之後才 best-effort 回補 target 前的歷史，避免多年 cold fetch 失敗連帶丟掉當日 K 線。它並從證交所 ETF e添富同步近五年到次年的除息、基準日、發放日與每單位現金收益分配。價格或配息來源失敗會保留既有 cache 並在 `/api/etf/toolkit.availability` 顯示缺口，不以參考站、成分股動能或推估日期補值；production full/incremental export 同時拒絕 fallback、空白、價格過期或配息不完整的 toolkit。獨立排程要求至少 20 檔、loaded/requested ≥80%，且至少 80% ETF 的最新揭露距 target 不超過三日；MoneyDJ 尚未發布同日資料時保留真實日期並在推薦降分，不偽造日期。`/api/etf/recommendations` 依成分股多空 35%、20 日動能 25%、偏多廣度 15%、分散度 15%、新鮮度 10% 排序，顯示主題與盤面建議；持股增減不等同投資人申購資金流。
- 關鍵分點：16:20 與必要時的 17:10 fallback 會從 `stock_basic` 內「target 日完整正 OHLCV、volume>0」四碼股票抓永豐最新排行；可信非空 snapshot 以同股同日 replace，空白／錯誤不刪舊資料。16:20 另補緊鄰前一有效交易日完全缺 snapshot 的股票；更早缺口由獨立 workflow 在平日 22:20 每批 60 檔、週日 02:20 每批 240 檔，以 60 個有效 K 線交易日為目標漸進補足。GitHub 若整日未觸發，不能宣稱當天分點永不缺漏，應以 diagnostics 與回補 coverage 為準。
- 策略回測：Actions 以 `kline_technical` OHLCV 預算九個技術策略家族、年度／景氣與 walk-forward 結果；上升趨勢短線超跌和年度高點附近趨勢是新研究假說。頁面另顯示已選測試折的每筆額外 0.20 個百分點往返成本壓力、不同股票數與逐年一致性；不能把壓力測試當成可保證的獲利。研究序列在相鄰日曆間隔超過 14 日或單棒未調整絕對報酬超過 35% 時切段；界線後不足 20 根或最新 K 棒落後七日就隔離該股研究輸出，但不改寫原始圖表。每股另有偏多／偏空方向層，未實現但有來源的題材只作小幅現況機會加權，不進歷史績效、也不繞過樣本外交易閘門；被隔離者則不套題材加權或進出價。公開文章只定義規則，TWSE／財政部官方頁用來確認成本；文章頁不是每日市場資料來源，分點短歷史也不會冒充多年證據。
- 產業地圖：排程重建跨產業 taxonomy（電子／AI、金融、運輸、生技醫療、綠能環工、機械自動化、資訊服務、基礎材料等）、海外指標、族群動能與價格／供需事件，再匯出單一 v2 地圖 JSON。目前為 83 個 segment、170 條明列 relation；CPO 細分 III-V／InP 磊晶、光主動元件、矽光子 PIC、光引擎封裝四節點，並有 12 檔第一方修正。自動化來源限開放資料；財報狗、櫃買產業價值鏈頁與 AI Stock Map 不得由排程爬取。使用者提供的離線 AI／TPEx 快照只可顯示為 `external_unverified`，不構成 signal 或 evidence。
- 股票搜尋：全市場台股及已有 K 線的海外上市領先股預先匯出成單一 `/api/market/stock-index`，K 線、分點、自選、估值與 ETF 查詢都在瀏覽器本地比對，不增加即時後端負擔。海外代號使用相同 `/api/stocks/{symbol}/kline?limit=...&tf=D|W|M` 契約，但不匯出台股專用 `/analysis`、籌碼與 ETF 檔案。

使用者開頁時不會觸發資料抓取；資料抓取只在目前的 production scheduler（切換前 GitHub-hosted Actions，切換後 Oracle systemd）背景執行。集保「最新總戶數」在每次成功排程後可顯示；「週變化」需要 SQLite cache 至少累積兩期 TDCC 資料。

資料庫管理頁 `/data-manager` 會顯示目前 static API 匯出的資料分類、逐股覆蓋率與缺口。線上靜態版不會從瀏覽器直接觸發 GitHub Actions，避免把 GitHub/Cloudflare token 暴露到前端；本機或動態後端模式可在此頁啟動背景 job 並看進度條。

## 儲存容量

切換前雲端資料儲存在 GitHub Actions cache 內的 SQLite；切換後 authority 是 Oracle data volume 上的 immutable SQLite releases，並每日鏡像回 Actions cache，再匯出成 Cloudflare Pages 靜態 JSON。這不是 Cloudflare D1。

- GitHub Actions cache：repo cache 預設可到 10GB，適合保存 SQLite 快取。
- Cloudflare D1 Free：帳號 5GB，但單一 D1 database 免費層上限 500MB。
- 全市場日 K 先以約 1,280 根為基線並漸進補到最多約 2,520 根；SQLite cache 仍遠小於 repo 10GB 額度，但長期分點逐筆、ETF 全持股快照與多年財報會持續膨脹，因此必須保留最多約 8 份 cache 的清理策略。

因此現階段用 SQLite cache + static JSON 比 D1 更適合「完全免費且最快」。D1 可留作未來需要任意股票/任意日期動態查詢時的第二階段方案。

## 靜態版功能邊界

靜態版支援預先計算的讀取頁面：

- Dashboard
- 飆風向上股
- 高危險出貨股
- 七因子
- 三重確認
- 技術型態排行
- 策略實驗室、個股淨勝率／樣本外摘要與買／等／避開／禁追決策
- 全市場估值表、PE/P/S 估值帶排序、法人共識來源與獨立題材情境
- ETF 盤面推薦、主題、overview、1/5/20/60 日 flow、top holdings、持股 diff，以及單一 toolkit 內的績效、相似度、官方配息日曆與退休情境輸入
- 資料庫狀態與逐股覆蓋率
- 全市場台股及產業地圖海外上市領先股的日／週／月 K 線；每檔台股另有一個整合 analysis，內含集保、籌碼、ETF、策略與公司／供應鏈資料
- 自選股（本機瀏覽器保存）與預先計算的快速建倉評估
- 跨產業互動產業地圖、價格傳導事件與全站股票名稱搜尋

靜態版不支援即時寫入或長任務：

- 手動補抓資料
- 雲端資料庫式的跨裝置 watchlist 寫入（靜態版改為瀏覽器本機保存）
- theme 編輯
- AI/即時技術型態 POST 分析
- 任意股票即時查詢未被預先匯出的資料

若要這些互動功能，需要另開 backend 模式；但那就不再是完全免費且最快的靜態部署。

## 本地驗證

```bash
python -m backend.init_db
python scripts/export_static_api.py --refresh-mode warm --out frontend/public/static-api --min-stock-count 1800 --required-stock-id 8358 --stock-workers 1
cd frontend
VITE_STATIC_API=true npm run build
npm run preview
```

首次導入策略回測或 cache 中仍有低於 1,280 根的舊股時，先手動執行一次 `refresh_mode=bootstrap` 或 `full`；成功後日常排程回到 `daily`。十年 K 線由獨立 workflow 每批 240 檔累積；分點 60 日目標由另一 workflow 平日每批 60 檔、週日每批 240 檔累積。不要把任何長歷史補抓放回單次 Pages deploy critical path。

## 官方參考

- Cloudflare Pages pricing: https://pages.cloudflare.com/
- Cloudflare Pages Direct Upload CI: https://developers.cloudflare.com/pages/how-to/use-direct-upload-with-continuous-integration/
- Oracle Cloud Free Tier / Always Free resources: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
- OCI Bastion overview: https://docs.oracle.com/en-us/iaas/Content/Bastion/Concepts/bastionoverview.htm
- GitHub Actions billing: https://docs.github.com/billing/managing-billing-for-github-actions/about-billing-for-github-actions
- GitHub self-hosted runner billing: https://docs.github.com/en/billing/managing-billing-for-your-products/managing-billing-for-github-actions/about-billing-for-github-actions#how-use-of-self-hosted-runners-is-measured
- Cloudflare R2 pricing: https://developers.cloudflare.com/r2/pricing/
- TDCC 集保戶股權分散表: https://data.gov.tw/dataset/11452
