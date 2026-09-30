# 後台管理與維護交接手冊

> **OCI live 狀態（2026-07-28 22:43 台北）**：waiter attempt 771 在 `FAULT-DOMAIN-2` 回 HTTP 500 `Out of host capacity`；E2 的 `success.json`／pending ID 皆不存在，OCI API 再次確認 A1 instance、`twn-stock-data` volume 與 attachment 都為零，`twn-stock-capacity-retry.timer` enabled/active。Portable bundle 仍指向 `releases/29864530639-1`，`authority.json`、DB zstd、site tar zstd 三份 SHA256 全數通過。本輪 cloud-init 安全修正會使 waiter-enabled Terraform plan 提議替換 E2，絕對不可 apply；合併 main 後應依「停 timer → oneshot 自然結束 → 無 success/pending/A1/volume/attachment → 原子更新並驗 hash → 重查 absence gates → 重啟 timer」只同步 E2 的 `/etc/twn-stock-capacity/target-metadata.json`，不得動 transfer bundle。

> **備份耐久性補充**：R2 copy 上限 20 分鐘、purge 上限 5 分鐘，避免網路卡住到 systemd 兩小時強殺而來不及提交本機 evidence。七日 artifact 與 30 日 evidence retention 只能在 `last-backup-verify.json` 與 historical commit marker 都成功持久寫入後執行，避免長時間關機後先刪唯一舊備份、又遇新備份 finalizer 失敗而落到零份。

> **維護者請注意**：修改資料管線、靜態匯出、估值／分點／型態邏輯、排程、環境變數或排錯流程時，請**同步更新本文件**（以及 `AGENTS.md`／`README.md`／`docs/deployment.md` 中相關章節），讓後續 agent 能接手而不靠口頭傳承。細節請見 `AGENTS.md` 的「Handover documentation」一節。

本專案正式站 <https://twn-stock-market-analysis.pages.dev/> 採「背景運算更新 SQLite，再匯出 Cloudflare Pages 靜態 JSON」架構。線上使用者開頁只讀 CDN 靜態檔，不會即時觸發抓資料。2026-07 起正在由 GitHub-hosted Actions 遷移；Oracle A1 因 home-region 容量不足保留為平行候選，`ops/gcp/` 另提供不依賴 A1 容量的 Cloud Run shadow。任何新路徑完成五個官方交易日觀察且仍未做 production cutover 前，既有 hosted schedules 都不可提早移除。

這是免費額度下的刻意選擇，不是忘了接資料庫。全市場約 2,000 檔、每檔多年 K 線與逐分點資料，不適合在每次頁面請求時用 Cloudflare D1 Free 掃描。D1 Free 的每日 row read/write 與 5 GB 帳戶儲存額度應留給精簡事件或使用者狀態；原始歷史與全市場運算由 GitHub Actions 的 SQLite 完成，結果再由 Pages CDN 提供。若未來改為付費動態 Worker，可把每日摘要表搬到 D1，但不要把逐筆歷史無條件全鏡像。

## 正式資料流

### 2026-09-30 保留原網址的背景更新遷移修復

原網址仍固定為 `https://twn-stock-market-analysis.pages.dev/`；本輪不是新建另一個正式網站，也不是修改 DNS。GitHub full run `36740195166` 的 runner 尚未開始即被帳務／spending-limit 限制拒絕。唯讀核對時正式 full／ETF target 為 9/24，GCP shadow incremental K 線／ETF 已到 9/30，但 full 仍在 9/16，acceptance 為 0/5；不能只看最新 incremental 日期宣稱完整更新或切換成功。

切換分支先合入截至 `ed7ec42` 的 main 功能，保留九個 v9 策略家族、ETF reverse lookup 與隔離的盤中 Worker。9/30 GCP full `twn-stock-full-nx84d` 被 `unsafe_quarantined=['6669']` 擋住：籌碼 material-exit 警示不應將已隔離股票的 `wait_for_signal` 覆蓋成可執行決策。修正保留警示但維持隔離；v9 仍逐筆驗右側 canonical price/position/evidence parity，不移除原發布閘門。

升級相容性只對精確 legacy 簽章開放：model 必須是 `warrant-brother-open-data-v7`／`-v8`，manifest 尚未宣告 family IDs，資產為精確七個不重複家族。Generation/hash-pinned GCS authority 和封存 bootstrap 還原可顯式接受這個簽章；首個 v9 full 前的 K 線／ETF 增量也可過渡。未知版本、null/錯誤 IDs、缺失／多餘家族拒絕。新 full 的 promotion 和五日驗收仍要求精確九家族 v9，不能把來源還原的例外套到新發布。

GCP backups `twn-stock-backup-bwhpn`／`twn-stock-backup-f4g9b` 的平台 `status.conditions[type=Completed]` 明示 `The configured memory limit was reached`，logs 另記 signal 9。隔離還原原先未指定 temporary directory，會把膨脹後的 SQLite／tar／site 放進 Cloud Run 計入 RAM 的預設 `/tmp`；現在明確在 release 的 dedicated ext4 workspace 父目錄建立 scratch。完整性檢查過的壓縮 release 不變，只清除可重建的 `.backup-work` 原始 scratch，給獨立還原留出磁碟空間。四檔 GCS round-trip、精確 target/8358/1,800、resource guard、byte-identical evidence 與 independent commit marker 均不變；測試另驗 scratch 所在檔案系統、成功／失敗 cleanup 和 sealed source bytes 不变。仍須以新 execution 的資源與 terminal 證據驗修復效果。

Dispatcher 的五個當日 core events 現讀取 acceptance 維護的 GCS 官方 TWSE calendar cache：年份必須涵蓋 scheduled date、日期有效、fetched_at 不可未來或逾 370 天，官方休市不啟動新的 core writer，無可用日曆則 fail closed；既有 LRO reconciliation、backup／acceptance／maintenance 不因此停掉。Acceptance 額外解析一個 predecessor 只供最早次晨 terminal 映射，不增加有效日數。已錯派到官方休市的 core terminal 仍映射前一官方 session 並永久 invalid，不得獲成功 credit；缺日曆或未知映射仍全域 fail closed。舊 append-only 證據不改寫。

9/30 mainforce `twn-stock-mainforce-4g97g` 僅取得 1,748/1,964 檔 exact-date 快照，低於 1,866 門檻。Wrong-date／empty／thin 頁面保持 unknown，禁止當成 transport failure 重試湊及格或降低 95% gate。後來來源補齊不修復這一天的 append-only 失敗。新映像需先證明 full、次晨 backup 和連續五個官方交易日乾淨；再做最新 hosted checkpoint、lease-held full-history proof 及 transactional production cutover。未有 production marker/smoke 前仍不合併 PR #45／#44、不停 hosted schedules、不切 recurring writers 到 production。

本文件 8/4 事故段落的「只 invalidate 最新 as_of」是當時措施，已被 9/22 的 inclusive window／actual written dates 契約取代，不可再用來保留失效的重疊快取。永久 source archives 與全歷史 primary-key／temporal proof 仍保留，derived cache 的重建不得充當刪除來源資料的理由。

10/1 台北早晨 runtime 交接：code `1d3a7ed1e572` 的 Cloud Build `8263612d-8747-437e-befa-42eb7bda50d2` success；immutable image digest 為 `sha256:344bb12d7a0ac1ae0621dc47b2bb38a99f18ffb0f3079de9b607b845c51431ec`。Fresh `runtime-1d3a7ed.tfplan` 已逐 template 比對只有 image 與 `TWN_STOCK_PIPELINE_IMAGE` 變更，apply 0 add／10 in-place／0 destroy，post-plan no-change；九 Jobs＋dispatcher 全數匹配 digest，六 writer 仍 shadow、full 2 CPU/8 GiB、其餘 writers 1 CPU/4 GiB。Dispatcher revision `twn-stock-dispatcher-00029-9j5` 於 UTC 9/30 23:45:03 接到真正 Google-Cloud-Scheduler OIDC POST /dispatch HTTP 200（2.414s），無 ERROR；Scheduler 的 ENABLED／*/5／Asia/Taipei 與 IAM 不變。

一次手動診斷 backup `twn-stock-backup-dxdmr` 在 7m56s terminal-success，release `20260930T234436Z`、target 9/30、1,964 positive target K-lines、8358 exact target 正值一筆；local／GCS round-trip 和 isolated restore 均過，R2 disabled。Resource 明示 process-tree-rusage-upper-bound 581,476,352 / 4,106,317,824 bytes（14.1605%）、host swap 0、cgroup peak/OOM unavailable 不冒稱為零、ext4 free 5.228 GiB。Latest／historical evidence 均 4,234 bytes 且 GCS MD5 相同，獨立 marker 綁其 SHA `b8dfb27b0cf9e45db61aab4aede01c6ba025a20e3c30638aec64ad12767c69e5`、兩個 generations `1790812276747413`／`1790812276668510`。這證明 OOM 修正可用，不把 manual diagnostic 替代自動 five-session backup，且不修复 9/30 的永久 invalid。

隨後只啟動一個 corrective shadow full `twn-stock-full-8wwc8`，尚待 terminal／pointer／完整 v9 manifest／HTTP／Chromium 證據；不能當成已更新或切站。後續驗收 heartbeat 已改每六小時低頻，僅報重要成功／新失敗／必要決定；獨立每日 GCP 試用額度唯讀預警保留。正式站當時仍由 hosted authority 提供，不提前移除七個 hosted cron 或合併 PR #45。

### 2026-09-07 工作台覆核與尚未完成的切換

2026-09-11 停更修復：live full 仍使用 c9fa873f 舊映像，9/7 的 Terraform plan 曾因 PowerShell 未引用 `-out=...` 參數而失敗，當時沒有 runtime apply。這次以完整引號參數重建 fresh plan，驗明 0 add／10 in-place／0 destroy 後 apply；九個 Jobs 與 dispatcher 現使用 723ed65 的 digest `sha256:0f09dca6f04afdcdc5a67f0f277163828b9dba5ab5eeba6c2fca9bcf2bb2d398`，post-plan no-change，六 writers 仍 shadow。dispatcher ready revision `twn-stock-dispatcher-00028-2d6`。這是部署修复，不是已完成全市場資料更新。

本輪實讀兩站 `/static-api/_manifest.json`：production target 2026-09-10、market/mainforce gates true、1,941 target K-lines／1,866 mainforce stocks；GitHub run 34483507335 export/build/Pages deploy 全 success，故「正式站一直因 billing 停更」已不是最新事實。shadow full target 9/4，incremental K-line/ETF 到 9/9。9/10 market-close 的 1,088/1,800 partial stock list 與 full 的 dividend 0/52 造成後續 ETF 因 8358 K-line 過期被擋；22:40 ETF 部分 attempts 仍有官方 RemoteDisconnected。13:25 Taipei 尚未收盤，不應啟動可能占鎖 80 分鐘的 corrective full 搶占 13:45 正常收盤 writer。下一步驗新映像的 13:45 automatic market-close，再處理 full/ETF；未驗 terminal-success／pointer／remote date 前不得宣稱修復完成。

使用者後續明確授權繼續使用 GCP 試用抵免額度，不再以永久零雲端費用作為本次部署前提，也未選擇改用自有電腦。已建立每日試用額度預警：剩餘低於 20%、14 天內到期／預測耗盡或首次未抵免費用時提醒；這是定期監測，不是費用硬上限。9/7 主力／full dispatcher 分別於 08:20:03Z／10:25:03Z 準時啟動；22:40 ETF 則留下四次重試後官方站 RemoteDisconnected 證據，所以不能將所有失敗歸為漏排。稍後本機唯讀探測兩交易所各回傳 1,094／890 原始列，配息官方頁一次回傳 1,301 列／117 ETF；這只證明探測當時的來源可用，不等於 GCP 更新或正式部署成功。

本輪修正尚未部署：股票反查共用搜尋元件支援名稱按「加入」、提交後清空、編輯時清除前一個有效代號及可存取名稱；API cache 只容許目前 in-flight promise 寫回，避免舊回應覆蓋強制更新或重新填入已失效快取。跨 ETF 權重加總明示可超過 100%，不是單一基金／市場持股比例。前端 50 tests、股票清單／ETF layout／toolkit 30 tests 通過，另以本機瀏覽器搭配 shadow 靜態資料驗證名稱加入、無效文字不誤加股票、8358 Enter 提交後清空。

TWSE／TPEx 公司清單各自最多三次請求、每次 timeout 45 秒、間隔 1／2 秒；HTTP、空／非列表／無四位數代號回應不得視為成功。任一交易所最終失敗不 upsert 半套 stock_basic，而回傳 source_errors；既有 1,800 檔門檻不變。此修正不是官方端點可用性保證，未冒稱 live recovery。

9/7 15:17:08Z 自動 acceptance 仍 collecting 0/5，expected session 9/7、authority target 9/4，且 current 缺 exact isolated backup。當日 full exporter 被 `ETF dividend coverage gate failed: 0/52` 擋下；修復股票搜尋不會修復這個來源故障。未執行 cutover、production marker、PR merge、production IAM 或 writer target 變更。切換前仍須恢復最新資料、精確備份及既定 full-history／五 session 證據，不可用手動部署掩蓋。

費用覆核：先前讀到的 9/1–9/7 GCP 帳務顯示使用費 74.91 被優惠抵銷，應付零；這是試用抵免，不能宣稱 Cloud Run 全年永久免費。Cloudflare Pages 靜態請求免費不涵蓋背景 Cloud Run Jobs、GCS、建置與網路費。現有 budget 僅告警，未證實為硬上限。需要永久零雲端費用時必須先選定並驗證免費額度內的運算方案，或使用自有常開主機；不能靠抵免／預算告警作保證。本輪沒有再啟動雲端 image build。

官方費率參照：<https://cloud.google.com/run/pricing>、<https://developers.cloudflare.com/pages/functions/pricing/>、<https://docs.cloud.google.com/billing/docs/how-to/budgets>。

### GCP Cloud Run 容量獨立候選

2026-08-18 的自動 full execution `twn-stock-full-s2wkn` 在 18:25 之後完成資料刷新，卻於 exporter 被既有 ETF 配息 `0/52` gate 正確攔下；同日第一輪 20:40 ETF execution `twn-stock-etf-jw6qb` 的 target price 已是 51/52（98.08%，高於原 90% 門檻），歷史 backfill 23/52 partial 也依契約只是 best-effort，真正的 `persistence_class=reject` 是同一個 e添富配息請求回 HTTP 502。後續 ETF execution 成功不會抹除 append-only failed attempt，因此 8/18 永久 invalid。修正只對這個單一第一方市場請求加入下述有限重試；若來源持續失敗仍保留 cache、拒絕 full／ETF 發布，且只允許修正上線後的未來官方 session 累積 gate。

`mainforce` 多一個 lease 外的絕對時鐘 supervisor，所以 Cloud Run 的 `process-tree-rusage-upper-bound` 不可只算 child coordinator 的 self／children。Child 必須將 supervisor 傳入的 PID 與當下 `getppid()` 精確比對，再從對應 `/proc/<pid>/status` 取得 kernel `VmHWM`，並把這份 supervisor maxRSS 加入上界。Cloud Run 的 outer Python supervisor 可以是合法的 container PID 1；只有正整數 PID、精確 `getppid()` 身分與同 PID 的 kernel status 都成立才可接受，PID 0／負值／布林值仍拒絕。任何 PID／`VmHWM` 缺失、錯置或算式不合都使資源證據 unavailable；<=90%、zero host swap 與 cgroup OOM unavailable 語意不變。

完整歷史稽核現在除了逐一比對 39 個歷史表的全部來源 primary keys，也會對每個以日期／月份為主鍵軸的表明列來源與候選 distinct temporal value 數量、缺失數及樣本；任一來源交易日／期別缺失都 fail closed。`gcp_cutover.py` 會把歷史表數、時間軸表數、來源 table-session pairs 與缺失總數寫入不可變 schema-v2 proof／production marker，讓「所有交易日」成為可直接讀取的切換證據，而不是只由五日排程 gate 或 min/max 日期推測。

`scripts/ops/gcp_pipeline.py` 是 Cloud Run Jobs 唯一 writer 包裝器。Cloud Storage 只保存封閉壓縮 artifacts 與 `authority/current.json`，SQLite 實際讀寫必須位於每次 execution 的 10 GiB dedicated ephemeral ext4；禁止把 GCS FUSE 當 SQLite authority。每輪先以 `ifGenerationMatch=0` 建立 `authority/writer-lease.json`，下載 pointer 指定的 DB/site/state 並驗 size、SHA-256、zstd、DB quick-check／1,800 四碼股票／8358、manifest hash 與相符的 full/kline/ETF site contract。候選仍由 `oci_pipeline.run_pipeline` 執行，但只透過注入的 exact `/workspace` ephemeral validator；OCI CLI 預設仍強制 UUID-bound data volume，不能讓 Cloud Run 例外削弱 OCI fail-closed mount gate。

Cloud Run RunJob 可能在已建立 execution identity／create time 後，以 `Resource readiness deadline exceeded` 結束而沒有 start／completion time。這種由 dispatcher generation-zero 封存的生命週期前綴不可覆寫，也不可讓 reader 永久中止所有後續 acceptance：`gcp_shadow_acceptance` 必須把單調的 `create -> start -> completion` 前綴讀成 non-creditable intrinsic error，將 terminal 對應的官方 session 判 invalid，並繼續產生新報告。缺口後又出現時間、倒序、未來時間或 success credit 均仍 fail closed。2026-08-20 的 `mainforce-backfill-2330/1` 真實 readiness failure 驗證了此契約；它保持永久 invalid，但不得讓 `evidence/acceptance/current.json` 永遠停在 8/19。

Cloud Run writer 採分階段資源：`full` 為 2 vCPU／8 GiB，其餘 writer 為 1 vCPU／4 GiB；GCP 五日 gate 逐階段比對實際 memory limit，並一律要求 peak <=90%、zero OOM。Cloud Run 容器根 cgroup 目前不提供 `memory.peak`，因此只有環境可證明是 Cloud Run、任務 terminal-success 且 `/proc/meminfo` 的 host swap 精確為 0 時，才可改用清楚標記的 `process-tree-rusage-upper-bound`：父程序 maxRSS 加上已等待子程序的最大 maxRSS。Reader 會重算此上界、要求 <=90%，並要求 cgroup memory-events／OOM 欄位明示 unavailable 而非偽造為 0；失敗工作、非 Cloud Run 或有 swap 一律拒絕。OCI 的 systemd 驗收仍只接受 unit-wide cgroup-v2，不受此例外影響。2026-07-30 首次 `full` 以 2 vCPU／6 GiB 執行，市場刷新完成後剛進靜態匯出即被 `-9` 終止；Cloud Monitoring 顯示分鐘取樣由約 0.7 GiB 快速升至至少 3.6 GiB，瞬間峰值未被低頻取樣完整捕捉，GCS current pointer 依設計未前進。改為 8 GiB 後 full 以 4,436.872 秒完成、匯出 1,979 檔股票／8,184 URLs 並通過遠端 Chromium；第一筆 v7 ETF 真實 execution 也以 peak 596,832,256／effective 4,106,555,392 bytes、swap 0、OOM null 驗證 maxRSS fallback 契約。不得降回 6 GiB。

五個官方交易日只驗證新排程可持續運作，不代表只搬五日資料。GCS `bootstrap/preloaded/` 的四檔 portable production authority 是舊系統所有資料的永久封存，不得在 bootstrap 後覆寫、prune 或刪除。正式 cutover 在全域 writer lease 內會重新下載並鎖定四個 object generation、重跑 portable provenance／安全解壓，再以 `scripts/ops/audit_full_history_migration.py` 對當下最新 accepted GCP authority 做 schema-v2 完整遷移稽核：兩邊 SQLite 都須 `quick_check=ok`，39 個歷史表的來源 schema／主鍵與每一個 primary key 都必須存在於候選，複合主鍵的交易日／期別最早與最晚界線不可倒退；來源 manifest 曾發布的所有 per-stock D/W/M／analysis URL 也須在候選有非空檔案。`stock_segment_map` 與只保留最近五日的 `strategy_lab_snapshot` 是明示重建的 current-state cache，舊 key 可不污染 live candidate，但必須仍存在於已驗 generation/hash 的 portable source archive。報告失敗不得切 production；成功報告以 generation 0 寫入 `evidence/migration/full-history-v2/<authority-release>/<report-sha>.json`，其 generation/SHA 與 source generations 綁入 schema-v2 production marker，之後每個 production writer 取 lease 前都要驗證未變。切換前手動報告只作診斷，不可替代這份 latest-in-lease 證據。2026-08-01 對最新 pointer generation `1785553469525748`、release `20260801T030341Z-kline-backfill-c9541305` 與 manifest `e9d36492d78d11b7833e0adc5d5b4475797cfbdc6dbde7f3a1c24a5405e339d8` 的真實資料重跑已驗 41 對 41 表、39 個歷史表零 missing source PK、來源 7,144,513 rows、候選 8,063,582 rows、8,079 個既有個股 URL 零遺失、candidate 8,095 個股 URL；稽核前後 pointer 與四個 preloaded generation 均未改變。`stock_segment_map` 與 2026-07-14／15 等 rolling snapshot 的 superseded keys 繼續由 portable archive 保存；這份本機報告仍只是診斷，正式 cutover 必須在 lease 內對屆時最新 accepted pointer 重做並 generation-zero 提交。

2026-08-01 GitHub Actions 月額度重置後，舊 hosted production writers 又在 `main` 成功產生 `static-market-db-30686536267-1` 與 `static-pages-dist-30684548255-1`。這不是同一 Pages project 的雙寫（GCP 仍只發 shadow），但代表 7/21 的 `bootstrap/preloaded/` 不再涵蓋切換前 hosted 新增的全部歷史列。Owner-only `.github/workflows/capture-hosted-authority.yml` 已把這組 production cache 封成四檔 checkpoint，run `30706977380` 的 artifact 經 SHA-256／zstd／SQLite／manifest／8358 驗證後，以 generation-zero 寫入 `bootstrap/hosted-checkpoints/30706977380-1/`；不得覆寫或刪除。對當時 GCP pointer 的實測顯示 Pages stock URLs 零遺失，但 live candidate 尚缺 hosted DB 的 1 筆 `data_quality_audit`、3 筆 `industry_event`、3,450 筆 `kline_technical`、各 20 筆 `pattern_rank_cache`／`pattern_rank_history`、89 筆 `quarterly_eps`，以及 51 個可重建的 `stock_segment_map` keys。`scripts/ops/reconcile_history.py` 只對 39 個歷史表插入 source 有而 candidate 缺少的主鍵，絕不更新既有 candidate 列，也不把兩個 rebuilt current-state cache 灌回 live DB；任一 schema／PK／insert count／quick-check／foreign-key-check 不一致會整筆 transaction rollback。`gcp_pipeline.py reconcile-hosted` 只允許 production marker 尚未存在的 shadow authority，在全域 lease 內依四個固定 generation 下載 checkpoint、安全還原、reconcile、完整 URL/PK audit、寫 immutable evidence，再以 pointer CAS 推出 `hosted-reconcile` release；pointer 會永久傳遞 checkpoint objects 與 evidence binding。之後 `gcp_cutover.py` 會在正式切換 lease 內同時重驗 original preloaded 與 pointer 綁定的每一份 hosted checkpoint／reconciliation evidence，任一 generation/hash/PK/URL 漂移均拒絕 production，production recurring writer 取 lease 前也重驗。最終維護窗仍須先排空 hosted writer，封存最後 cache checkpoint，避免 checkpoint 後又產生未稽核的 hosted 歷史。下載 artifact 後必須先在一般 backend venv 安裝 `requirements-gcp-ops.txt` 並以 `gcloud auth application-default print-access-token` 唯讀驗 ADC；一般 `gcloud auth login` 不等於 Python Storage client 的 ADC，禁止改用長效 service-account key。之後用 `gcp_pipeline.py stage-hosted-checkpoint`：它先封存並完整 restore 四檔、從 provenance 推導唯一 prefix，再以 generation zero 上傳與逐檔下載驗 hash；既有 prefix 不可修改，上傳失敗只按本輪精確 generation 清除 partial objects。輸出的 prefix／四個 `NAME=GENERATION` 才可交給 manual `reconcile-hosted` execution；任一 hosted writer 在最後 capture 後又開始，就必須廢棄該維護窗並重做 drain/capture/stage/reconcile。

2026-08-02 00:46 台北完成第一次 live hosted checkpoint reconciliation。Cloud Build `0da31110-4b41-4064-aeac-5d07bec2ac41` 產生 image digest `sha256:05db9e4fbf3349ecdcbbfe4b3bdd1ac8493e2f9ce94310e7ceada108a0a016cd`，Terraform 只原地更新九個 Jobs 與 dispatcher（`0 add / 10 change / 0 destroy`），後續 plan 為 no-change；Scheduler 保持 `*/5`、`Asia/Taipei`、OIDC、ENABLED，新 dispatcher revision `twn-stock-dispatcher-00014-vtn` 的第一個自動 tick HTTP 200。一次性 execution `twn-stock-bootstrap-nzjp6` 在 4 分 16 秒 terminal-success，lease 已釋放，pointer 以 CAS 從 generation `1785553469525748` 前進到 release `20260801T164530Z-hosted-reconcile-e13ba104`。它只新增 3,583 個缺少的歷史 PK，reconcile 後 missing PK 為 0、hosted per-stock D/W/M/analysis missing URL 為 0，並把 generation `1785602730085493`、SHA-256 `17116a2b0294533f935eceace942ff634fc0bf7b14027ce1d636d55d9f45357d` 的 immutable evidence 與四個 source generations 綁進 `history_sources`。site artifact 與 manifest `e9d36492d78d11b7833e0adc5d5b4475797cfbdc6dbde7f3a1c24a5405e339d8` 未變；Chrome shadow `/etf-flow` 仍顯示盤面／持股 2026-07-31、51 檔，1059px viewport 的 document/body client 與 scroll width 都是 1044，無橫向溢出或 console warning/error。之後另從 GCS 下載 pointer generation `1785602778076573` 所指的實際 DB artifact，逐端驗壓縮檔 SHA-256、zstd、SQLite quick-check，再分別對 original preloaded 與 hosted checkpoint 執行 schema-v2 逐表／逐 URL audit；兩份報告均為 success、39 個歷史表 missing PK 0，source stock URLs `8079`／`8083` 對 candidate `8095` 都 missing 0，只有 4／51 個 rebuilt current-state keys 依規格由各自固定 generation 的 archive 保存。正式 prep plan 也再次證明只有 cutover job、Scheduler viewer role/binding 與兩個 production secret accessor 共 `5 create / 0 change / 0 destroy`，recurring writer template 變更為 0。這仍是正式切換前的診斷 checkpoint，不取代維護窗內最後一次 quiesced hosted checkpoint 與 fresh immutable schema-v2 proof。

2026-08-02 02:20 台北的週日 `mainforce-backfill` 由 Scheduler 自動 HTTP 200 觸發 execution `twn-stock-mainforce-backfill-v9z52`，4 分 16 秒後 terminal-success，02:25 自動 tick 將 marker reconcile 為 success，lease 釋放並以 CAS 推進到 `20260801T182329Z-mainforce-backfill-0d1de709`。資源證據為 593,518,592／4,106,555,392 bytes（14.45%）、swap 0、terminal observer 通過。但容器原先用 UTC `datetime.now().weekday()` 判斷週日，錯用平日 60 檔批次；759 個個股日期任務中只有 52 個寫入，707 個指定日公開頁無分點表。這筆在 7/31 本已 invalid 的 session 只保留為診斷，不補寫成乾淨 session。Pipeline 後續必須以 Asia/Taipei 決定週日 240／平日 60；指定日頁確實無分點表時以 `upstream_history_unavailable` 保留 coverage gap 且不寫入零值，任何其他未預期 task error 必須讓 writer 非零結束，不得以 terminal-success 進入 maintenance gate。

每個 terminal writer 結果另以 generation 0 寫入 `evidence/writer-attempts/<run-id>.json`；這個 append-only journal 不依賴可移動的 current pointer，因此 OOM／failed candidate 即使不提交 authority，仍會被五日 gate 看見。Collector 以 run ID 合併 current `ops.db` 與 journal；命名空間有未知物件、payload malformed 或同 run 欄位衝突都 fail closed。K-line／mainforce 歷史回補不以完成時的日曆日猜 target：未來 journal 必須綁定本輪 restore 的 generation-pinned pointer `expected_session`，讓 02:30 pre-close 與 23:30 跨午夜仍對應實際 authority；平日 23:30 若遇交易所休市，映射到當日或之前最近官方 session。舊 journal 不改寫也不追認；若舊 completion-date fallback 與 terminal 對應日衝突，只讓該 terminal 映射的官方 session 永久 invalid，不能把同一筆舊錯誤擴成所有未來 session 的 global error。Dispatcher 的「已送出」marker 不能取代 terminal writer evidence，五日觀察窗口內也不可清除此 journal。

2026-07-29 Chrome 登入的學生 Cloudflare account `f7a5c6d0ce243cf876db3bf9d35c88d7` 經 Pages API 確認原先 `total_count=0`，因此它不是現有 `twn-stock-market-analysis.pages.dev` 的擁有帳戶。已在此帳戶建立免費隔離專案 `twn-stock-market-analysis-gcp`，GCP shadow 固定部署 `gcp-shadow` 分支並驗 `https://gcp-shadow.twn-stock-market-analysis-gcp.pages.dev`；這只用來立即開始五日觀察，原正式站不變。正式 cutover 前必須恢復原 Pages account 的最小權限 Token，或另有明確 URL 遷移決策；不得把新 shadow 專案存在誤當成舊網址已接管。

GCP 對 Cloudflare 採 shadow/production 雙憑證：現有 `twn-stock-cloudflare-*` 只服務 shadow；`twn-stock-cloudflare-production-*` 只在 cutover 或 production 模式注入。Production secret containers 平時可以存在，但 `twn-stock-pipeline` service account 在 `cutover_enabled=false` 的 shadow 觀察期不得有 accessor。GitHub 原站 secret 已由 repository owner 對同 repo PR #45 加上精確 approval label，由一次性 `cf-secret-handoff` Windows runner 於 run `30562587105` 完成；它先驗 exact `twn-stock-market-analysis`、`twn-stock-market-analysis.pages.dev` 與 `main`，再透過 SDK stdin 建立兩個 enabled version 1，全程未輸出或建立含值檔案。轉移後 label、runner/runtime 與 PR trigger 均移除；保留的 workflow 改為只允許 owner 在 `main` 手動搭配新 ephemeral runner 輪替。Production pair 目前仍未授權或引用，不影響 shadow。

成功 writer 上傳 `authority/releases/<UTC>-<stage>-<nonce>/` 的 immutable DB/state（site 未變時重用舊 site object），再以讀取時的 current generation 做 CAS。DB 或 site candidate、Wrangler、遠端 exact manifest、瀏覽器 smoke 或 pointer CAS 任一失敗都不得提升 current；若 Pages 已部署才遇 CAS 失敗，必須部署原 pointer 的 site 並重驗 hash／Chromium。release retention 至少保留 newest 8、current、previous 及其共享 artifact release；清理只能使用逐物件 generation match，未知 namespace 物件要 fail closed。

第一次 authority 由 `seed-preloaded` 建立。輸入 namespace 固定為 `bootstrap/preloaded/`，檔名集合只能是 `SHA256SUMS`、`authority.json`、`chip_strategy.db.zst`、`site.tar.zst`；它沿用 `restore_authority_bundle.py` 的 production cache-key、closed tar、1,800／8358 與完整 site 驗證，並只以 current generation 0 建立 pointer。四個 GCS 物件同時是 superseded source rows 的永久歷史 authority，正式 production writer 也會逐輪驗其 generation 未變，因此不得覆寫或納入 retention。不可把 `.artifacts` 放進 container/Cloud Build context，不可接受 shadow cache prefix；E2 與本機同 hash bundle 至少保留至正式切換和 rollback 驗證完成。

`scripts/ops/gcp_dispatcher.py` 由一個驗 OIDC 的 Cloud Scheduler 每五分鐘呼叫，依 Asia/Taipei 固定時段啟動六個 writer、01:30 backup 與 02:15／23:10 acceptance job。dispatch marker 與 LRO 狀態用 GCS generation 更新；RunJob 前必須先以 generation CAS 寫入 durable launch intent，若請求可能已被接受但 operation name 無法安全寫回，後續 tick 必須視為 indeterminate 並拒絕重派。除 mainforce 外的事件只可在各自 launch window 內最多三次，超過 cutoff 僅可對帳既有 LRO；mainforce 固定只有 16:20 那一個 persistent execution，來源重試只能在容器內進行，dispatcher 不得在 terminal LRO 失敗後另建第二個 mainforce execution。完整 exporter 超出原 catch-up window時仍在六小時內追蹤，不得把「已送出」誤當成功。Terraform 預設 `cutover_enabled=false`、`publish_target=shadow`；五日 gate、原正式 Pages 帳戶權限與一次性切換證據未齊前不可改 production。

2026-08-10 與 8/11 的 live shadow 顯示永豐 exact-date 分點頁是逐檔發布：16:20 時可能仍是零覆蓋或部分股票，約 18:00 才完成同日資料。前瞻排程因此只建立單一 16:20 mainforce execution，並由共用 `scripts/ops/mainforce_window.py` 在 coordinator 外層等待；GCP 等待期間不持有 authority lease，OCI 只先唯讀驗 data volume、但不持有 `pipeline.lock`。17:55 才啟動完整 child coordinator，17:57（含）後拒絕啟動，18:18 對整個 child process group 依序 TERM／KILL；GCP writer lease 則明確固定在同日 18:19 到期。Child 只跑一次既有的嚴格全市場 refresh+validation，不做固定樣本探測，也不在 live window 修補上一交易日；歷史缺口只由 `mainforce-backfill` 處理。這個絕對時鐘同時硬限 authority restore／clone、prerequisite、promotion、package、pointer、writer-attempt journal、cleanup 與 lease／lock release，不再依賴 stage 相對 budget。原 exact-target、動態 95% coverage、5% failure/untrusted 與逐股 row-floor 全數維持；Cloud Run timeout 仍為 7,200 秒，只作外層平台護欄。GCP／OCI full 均在 18:25 才啟動、20:35 terminal，保留 mainforce release 與 20:40 ETF 的隔離。這只接納修正上線後自動排程的未來 session；8/10、8/11 已有 append-only failed attempt／舊 deadline 逾時，仍永久 invalid，不得追認。

GCP market-close 只建立一個 13:45 persistent writer（dispatcher 最晚 13:55 可補送），同一候選內由 `refresh_daily_stage.py --attempts 3 --retry-seconds 300` 等待來源發布。這是為了同時守住 14:30 網站時限與 append-only writer audit：13:35 等尚未發布的來源探測若各自建立 Cloud Run Job，第一次正常空資料也會成為永久 failed attempt，讓後續成功不能累積五日 gate。不得把 bounded source retry 再拆成多個 persistent job；真正三次皆失敗仍照常寫入失敗 evidence 並重置該 session。

2026-07-31 首個候選 session 揭露 TPEx 收盤來源的時序差異：`tpex_mainboard_daily_close_quotes` rolling history 在 market-close 三輪內都尚未包含 target，結果只寫入 1,084 檔 TWSE K 線，嚴格 1,800 gate 正確拒絕；同一缺口也讓 16:20 mainforce prerequisite 延遲。`public_data_loader` 現在把 TPEx 官方 `tpex_mainboard_quotes` 當作 target-bounded 當日收盤快照，並在 rolling history 之後以 `(date, stock_id)` 合併；payload 自報日期不等於精確請求區間時不採用，歷史端點仍保留作重疊校正。診斷欄位 `kline_tpex_history_rows`、`kline_tpex_current_rows`、`kline_tpex_current_dates` 必須一起保留。不可用延長 acceptance deadline、降低 1,800 或把上一交易日 TPEx fallback 冒充 target 來掩蓋單一交易所消失。

2026-08-04 再次證明 latest-only `tpex_mainboard_quotes` 在 13:45 三輪內仍可能停在前一交易日：三個 market-close execution 都只有約 1,085 檔 TWSE target K 線、`kline_tpex_current_rows=0`，因此 8/4 必須永久 invalid。主路徑改為 TPEx 官網同一收盤表的指定日期 POST `www/zh-tw/afterTrading/otc`（`date=YYYYMMDD&type=EW&response=json`），同時核對 root `date` 與 table ROC `date`，只接受精確 target；latest-only OpenAPI 僅保留為同日自報日期一致時的備援。8/4 官方回應實測 1,012 列，四碼普通股仍由既有 parser 篩選，ETF／ETN 不會混入股票 universe。`kline_tpex_history_rows`、`kline_tpex_current_rows`、`kline_tpex_current_dates` 契約不變，門檻與 14:30 deadline 也不變。

2026-08-07 的 mainforce 三次 Cloud Run execution 則揭露 TWSE T86 單路 JSON 失效：候選只寫入 TPEx 的 3,116 筆／779 檔法人列，低於動態 1,676 檔門檻，因此該 session 依 append-only 契約永久 invalid。這類來源錯誤不得靠降低覆蓋門檻或刪除 failed attempt 隱藏。`public_data_loader` 現在先讀 TWSE 官方 exact-date JSON；若失效、空白或自報日期不等於 target，才改讀同一 T86 報告的官方 CP950 CSV，並從 CSV 標題的民國日期重新驗證 exact target。兩路皆失敗仍回空並由原覆蓋 gate fail closed；8/7 事後診斷為 TWSE 1,076、TPEx 779、合併 1,855 檔。

同日 16:20 mainforce 顯示永豐 latest per-stock 頁面不是原子更新：第一輪大量個股仍自報 8/3，18:07 前最後重試也只有 1,449／1,946 檔精確 8/4 source date，嚴格 95% gate 正確拒絕，故 8/4 同樣不能補寫成乾淨 session。排程 loader 在 `expected_trade_date` 模式下先讀 latest 頁；若日期落後、表格缺失或為空，再查同一公開來源的指定日期 URL `zco.djhtm?a=<stock>&e=YYYY-MM-DD&f=YYYY-MM-DD`，只有該頁也自報精確 target 才提交。報告新增 `source_route_counts.latest`／`exact_date_fallback`，方便區分來源時序；兩路都沒有精確 target 時仍保留 unknown／failed，不可沿用昨日分點、猜零值或降低 95% coverage。

上述 exact-date 修正已由 commit `25b10af` 發佈。Cloud Build `4811510c-f3c8-4971-b765-12b62b3aa6a7` 成功建立 digest `sha256:29d2b0f3adbd5799f63e9b7723b00651071f9d54b66a70654c1c7966b210747f`；2026-08-04 22:01 台北的已保存 Terraform plan 只原地更新九個 Jobs 與 dispatcher（`0 add / 10 change / 0 destroy`），apply 成功且 post-plan no-change。九個 Jobs 與 dispatcher 都鎖定該 digest，六個 recurring writer 仍為 `--publish shadow`，full 保持 2 vCPU／8 GiB、其餘 writer 1 vCPU／4 GiB。新 dispatcher revision `twn-stock-dispatcher-00016-ftp` 在 22:05:03 收到 `Google-Cloud-Scheduler` 的自動 OIDC `POST /dispatch`，2.946 秒內回 HTTP 200，revision 無 ERROR；Scheduler 仍為 `*/5`、`Asia/Taipei`、ENABLED。當時 authority 仍指向 8/4 ETF shadow release `20260804T124328Z-etf-cb4a320c`／manifest `5f5d086e888d95e0c1b62078da211c23140714c26a356db1427ae47c95f682ec`，沒有 writer lease、cutover lease 或 production marker。8/4 的 append-only failed attempts 不得重寫，因此乾淨五日只能從此修正上線後的下一個官方交易日重新起算；實際 suffix 必須由官方 TWSE calendar 與 next-morning backup gate 決定，不可硬編週末／假日日期。

2026-08-04 22:40 的自動 ETF execution `twn-stock-etf-qb2kl` 在 5 分 15 秒內 terminal-success，提交 release `20260804T144340Z-etf-86e5babe`／pointer generation `1785854714535605`／manifest `8872429c433e0e11b2a5c0f4c1ec7f286c5ef301ebd153ff279af579156e440a`。本機以這份最新封閉 authority 重跑 schema-v2 診斷：最初 portable source 的 39 個歷史表與 8,079 個舊 stock URLs 全數零缺失；但較晚的 hosted checkpoint 找到 `screen_result_cache` 四筆 2026-07-31 主鍵以及 0052 的 D/W/M/analysis 四資產遭後續 full 清除。根因不是來源資料遺失：0052 的正值 K 線仍完整存在 SQLite，可直接重建四資產；資料刷新則曾用 rolling-window／全表方式刪除 dated screen cache。修正要求 0052 與既有 0050／0056 一樣成為穩定 chart anchor，且市場資料更新只 invalidate 本次最新 `as_of`，不得刪除先前已發布的 cache sessions。部署修正版後必須再跑 hosted reconciliation、完整 full/export 與兩份 fresh audit，兩邊均達 39-table missing PK 0、source URL missing 0 才能建立 production marker；修正前診斷不得拿來切站。

修正版 commit `37563a8` 的 corrective full execution `twn-stock-full-btlc5` 已在 2026-08-05 00:30 台北 terminal-success：總耗時 4,041.297 秒、2 vCPU／8 GiB，process-tree rusage 上界 5,820,948,480／8,328,122,368 bytes（69.8951%）、swap 0，提交 shadow release `20260804T162854Z-full-1b7613dc`／manifest `3fa1293f11f21884f8f424ecc7f5f2b4bf1ccbc4ea9f4abcf000cfa19acc4617`。site contract 為 1,981 檔台股、57 檔海外、7,924 個台股資產、171 個海外資產、8,193 URLs；Cloudflare Pages 上傳 8,241 檔後，遠端 manifest byte SHA、8358／ETF Chromium 28-canvas smoke 均通過。Chrome Extension 另實測 0052 已有 43 根日線與 28 canvases、資料日 2026-08-04，修正前的「靜態快取尚未包含」消失；8358 最新 341、ETF 盤面／持股 2026-08-04 與 52 檔皆正常，三頁 console 無 warning/error 且無橫向 overflow。

同一 frozen hosted checkpoint 的首次修復性重合併 `twn-stock-bootstrap-t8b6d` 安全拒絕，原因是既有 pointer 已綁定該 prefix，而非來源 generation 或資料稽核失敗。已綁來源仍可能在後續 candidate 因已修正的 invalidation bug 失去歷史主鍵，所以 reconciliation 必須支援「精確同源 evidence refresh」：只有 prefix、source DB SHA 與四物件 generation/hash/size 全等時可替換 pointer 中的 reconciliation evidence；任何漂移或重複 binding 都 fail closed，舊 evidence 物件仍不可覆寫或刪除。刷新 evidence 後仍須重新通過零缺失 migration audit 與 pointer CAS，不能把既有 binding 當成免稽核通行證。

精確同源刷新 commit `85ab869` 已通過 395 tests／12 skips；Cloud Build `a306895d-ae6a-4866-b593-640efa770306` 建立 digest `sha256:7a292c53e9398d087d9ad72d55c546d463b3a63a507b0374491f02c4db5844be`。Terraform saved plan 與 apply 都只有九個 Jobs 加 dispatcher 的 `0 add / 10 in-place / 0 destroy` image 更新，post-plan no-change；六個 recurring writer args 仍全部為 `--publish shadow`。第二次 reconciliation `twn-stock-bootstrap-nf9t4` 在 4 分 6.16 秒 terminal-success，提交 pointer generation `1785862502333006`、release `20260804T165413Z-hosted-reconcile-35ca880d` 與 generation-zero evidence `1b982ef1f8f2aacb19a54cf476db062a8697b57d2f6cbbb45ea34febe3b39e51`；binding mode `refreshed`，四筆 `screen_result_cache` 為 missing-before 4／inserted 4／missing-after 0，site 延用 full manifest `3fa1293f11f21884f8f424ecc7f5f2b4bf1ccbc4ea9f4abcf000cfa19acc4617`，lease 已釋放。

對這個精確 pointer 的兩份本機 fresh schema-v2 audit 都 success。Original portable source：41/41 tables、來源 7,144,513 列／候選 8,192,278 列、39 historical tables missing PK 0、8,079 source stock URLs 對 8,095 candidate missing 0。Hosted checkpoint：41/41 tables、來源 3,123,724 列／候選 8,192,278 列、39 historical tables missing PK 0、`screen_result_cache` missing 0、8,083 source stock URLs 對 8,095 candidate missing 0；兩份均綁 pointer generation `1785862502333006` 與 exact manifest。新 dispatcher revision `twn-stock-dispatcher-00018-dm2` 已連續接收 Cloud Scheduler 自動 OIDC POST，17:00–17:20 UTC 每五分鐘皆 HTTP 200、約 0.42–0.51 秒且 30 分鐘 ERROR 為空；Scheduler 仍 ENABLED、`*/5`、`Asia/Taipei`。

2026-08-05 01:30 台北的自動 backup execution `twn-stock-backup-x2c8g` 在 4 分 48.19 秒 terminal-success，建立 release `20260804T173109Z`。它精確備份 authority release `20260804T165413Z-hosted-reconcile-35ca880d`、pointer generation `1785862502333006` 與 manifest `3fa1293f11f21884f8f424ecc7f5f2b4bf1ccbc4ea9f4abcf000cfa19acc4617`；latest／historical evidence byte-identical，raw state 為預期的 `awaiting_guard`，獨立 generation-zero commit marker `1785864887403343` 已於 17:34:47Z 線性提交。GCS round-trip、隔離 restore、SQLite/site contract、1,946 檔 target K 線與 exact 8358、13.7733% memory、swap 0 全數通過。01:40 台北讀到的 acceptance current 仍是 23:10 舊報告並顯示缺 exact backup；這只能由下一個 02:15 自動 acceptance 吸收，禁止用手動 job 冒充排程可靠度證據。

GCP backup 的 `backup_started_at` 與取得 global lease 後的 `authority_snapshot_at` 都必須保留次秒精度，否則同一 UTC 秒內的正確先後會因只截斷 snapshot 而被誤判倒序。舊 writer 產生的 immutable evidence 若使用無小數的整秒 `...Z` snapshot，reader 只相容「snapshot 恰好等於 started 所在 UTC 整秒」；早一秒、帶小數且確實早於 started，或任何一般 clock-skew 寬限仍須 fail closed。不得改寫既有 evidence，也不得把 lineage cutoff 往後移。

Commit `4ea084b` 的 fresh cutover preparatory saved plan `prep-cutover-4ea084b.tfplan` 已用 explicit production project／URL 與 `cutover_enabled=true,publish_target=shadow` 重新產生並檢查：精確 `5 create / 0 update / 0 destroy`，只新增 manual cutover job、Scheduler viewer role/binding 與兩個 production secret accessor，writer／dispatcher changes 為 0。此 plan 尚未 apply；直到五個官方交易日 gate ready 前都只能作為預備證據，且 state 有任何變更後必須丟棄重建，不可重用 saved plan。

Artifact Registry 的 pipeline image 每版約 899 MB。清理策略必須是 active `DELETE tag_state=ANY` 加上優先的 `KEEP most_recent_versions=2`，讓 tagged／untagged 版本都只保留 live 與一版 rollback。不可改回 `older_than=604800s`：五日 shadow 期間密集修正曾在七日門檻前累積 12 版、repository 約 10.3 GB，與低成本目標及「只留兩版」手冊矛盾。Google 以背景工作約一日內套用；人工刪 image 前仍須逐一核對所有 Cloud Run Job/dispatcher digest，避免刪除 live reference。

GCP service account 必須一服務一身份：builder／pipeline／dispatcher／scheduler 各用專用帳號。Compute Engine default service account 在 2026-07-31 已確認無 live resource reference，且以 30 日視窗查詢現有 audit log 無活動，並移除 project-level `roles/editor`；不要因為新服務的預設值或排錯方便而恢復。Terraform 的 `google_project_default_service_accounts.deprivilege` 只允許 `DEPRIVILEGE`，保留帳號以免破壞 Google 服務相容性，禁止改成不可回復風險較高的 `DELETE`／`DISABLE`。若部署工具意外退回 default account，應修正該資源的 `service_account`，不是增加 Editor。GCS authority bucket 必須保持 uniform bucket-level access、public access prevention enforced，且沒有 public principal。

`scripts/ops/gcp_backup.py` 對 generation-pinned current 建立獨立 SQLite online snapshot 與封閉 site archive，先本機隔離還原，再把四檔寫到 `backups/releases/<UTC>/` 並從 GCS 下載重驗完整契約。Historical／latest evidence 先寫 pending，再以 byte-identical `awaiting_guard` 重寫；只有最終時限、資源與儲存 guard 通過後，才以 generation 0 建立綁定 evidence SHA／generation／elapsed／resource sample 的 `evidence/backup-commits/<UTC>.json`，其 marker 是唯一接受點。Marker 成功後才做 fail-soft retention：每個最新八個 authority target 只保留最新一份四檔 backup，避免同 target 手動重跑擠掉不同交易日證據。Cloudflare R2 僅是 `r2_backup_enabled=true` 時的可選第三份副本，不建立 R2 token／bucket 也可完成五日 gate；若設定不完整則 fail closed。`scripts/ops/gcp_shadow_acceptance.py` 只接受有 marker、四檔 GCS round-trip 且原 generation 物件仍存在、次日上午 00:00–12:00 restore、精確 current authority 與連續五個官方交易日全階段／遠端 manifest／Chromium／資源證據。未 ready 前不可把 job 改 production、啟用 cutover、合併 hosted schedule-removal PR 或刪除 E2／本機 bundle。

`scripts/ops/gcp_cutover.py` 是唯一 GCP production 切換入口。先把五分鐘 scheduler 暫停並等 jobs／lease 靜止；cutover job 會從 Scheduler API 驗 `PAUSED`、在同一 writer lease 內重跑 fresh acceptance、固定 current pointer／report 的 generation 與 SHA，再將精確 site 發到 production。上傳前保存最近成功 production deployment ID 與 manifest；Wrangler 結果不明、HTTP／8358／ETF／Chromium或事後指紋任一失敗，立即呼叫 Pages rollback API 回該 ID 並等待舊 manifest。全部成功後才以 generation 0 寫 `evidence/cutover/production.json`。Recurring production writer 在拿 lease 前仍會驗此 marker 的五日 suffix、Pages project 與 exact URL；只改 Terraform `publish_target` 無法繞過。Marker 與 cutover production smoke 成功後 scheduler 仍保持 `PAUSED`；先合併 PR #45、驗 default-branch hosted cron 已移除且 queues 為空，才 apply `publish_target=production`、驗 writer revisions、恢復 scheduler 並驗一個自動 tick。

`cutover_enabled=true` 的準備 plan 必須是只新增 cutover job、Scheduler read role/binding 與兩個 production-secret accessor，不改六個 shadow writer template。現行 ignored `terraform.tfvars` 刻意不保存原站兩個 root-controlled 值，所以每個 fresh plan 都要明確傳 `cloudflare_production_project=twn-stock-market-analysis` 與 `cloudflare_production_url=https://twn-stock-market-analysis.pages.dev`；prep 同時傳 `cutover_enabled=true`／`publish_target=shadow`，marker、PR #45 merge 與 queue drain 後的 production plan 則傳 `cutover_enabled=false`／`publish_target=production`。漏值應 fail closed，state 變更後不得重用舊 plan，replacement 或任何清單外資源變更都要停止。Production URL 的 env 只在 `publish_target=production` 時才和 production project、secret pair、writer arg 同批切換，避免收證期多出無意義 revision。

Draft PR #45 預先移除七個 GitHub-hosted cron：`deploy-cloudflare-pages.yml`、`refresh-market-close.yml`、`refresh-mainforce-latest.yml`、`refresh-etf-holdings.yml`、`backfill-kline-history.yml`、`backfill-mainforce.yml` 與 `daily-refresh-watchdog.yml`；七者的 `workflow_dispatch` 都必須保留。`mirror-oci-caches.yml` 的每日 03:30 self-hosted schedule 必須保留作為回復資產。這些刪除在 Draft branch 不影響 default `main`；只有 production cutover marker 與 cutover job 的完整 smoke 成功後，才能在 GCP scheduler 仍暫停時合併 PR #45。合併後再切 production writer templates、恢復 scheduler 與驗自動 tick，不得先恢復 GCP 又留 hosted cron 形成雙 writer。不合併 Oracle PR #44。
### 盤中速覽：授權、隔離與免費額度

`/intraday` 是**參考看盤**，不是盤後 authority，也不是策略輸入。`frontend/public/_worker.js` 僅在 `/intraday/tpex-board` 被呼叫，讀取櫃買中心 OpenAPI 的上櫃盤中漲幅、跌幅及成交額排行榜（政府資料開放平臺資料集 [17252](https://data.gov.tw/dataset/17252)、[17253](https://data.gov.tw/dataset/17253)、[17251](https://data.gov.tw/dataset/17251)）。只允許固定的三個 URL，必須驗證 JSON 欄位、日期和三榜同日，再依數值排序（上游陣列以代號排序），資料不符或來源失敗時回報不可用，不以昨天資料假冒今日，也不得寫入 SQLite、`static-api`、日 K、估值或策略。成交值 OpenAPI schema 未註明單位，前端只能顯示來源原值並明示單位未知。榜單標示來源資料日、來源 `Last-Modified`（若有）和本站取得時間；取得時間不等於行情發布時間。政府資料集雖命名「盤中」，公告更新頻率為每日，不能承諾分鐘級延遲。依[政府資料開放授權條款](https://data.gov.tw/license)明示來源。

個股上櫃報價採 TradingView 官方 display-only 嵌入元件並保留原始署名，僅透過股票索引明確確認 `market=tpex` 的四碼股票顯示；元件數字不抽取、不進入模型。2026-09-23 實測 `TPEX:8358` 元件可顯示延遲價格，但 `TWSE:2330` 元件明示只能在 TradingView 原站觀看。上市股因此只提供證交所基本市況與 TradingView 原站連結，不能聲稱本站已取得上市股盤中報價。[證交所資訊服務問答](https://www.twse.com.tw/zh/products/information/qa.html)明確區分免費瀏覽與公開再傳輸授權；不可把 MIS `getStockInfo.jsp` 或個人免費 Fugle key 當成本站公眾報價代理。

Cloudflare Pages Advanced Mode `_worker.js` 與 `_routes.json` 必須放在 `frontend/public/`，隨 Vite 拷入 `dist`，才能在 GitHub、OCI/GCP site tar、回滾等全部部署路徑保留。`_routes.json` 只能包含 `/intraday/tpex-board`，其餘靜態路徑不能意外消耗 Functions 免費請求額度。Pages Functions 與 Workers Free 共用每日請求額度；這是免費層上限，不是無限制或保證可用。上限耗盡或來源故障時保持盤後靜態站可用、盤中卡片顯示錯誤，不得降低原有盤後資料品質閘門。驗收時檢查 `/intraday/tpex-board` schema、日期、授權署名與來源時間，並在瀏覽器實際驗 `/intraday?stock_id=8358` 及上市股 2330 的限制說明、首頁/盤後 chart、console error 與水平溢出。

### 2026-09-22 正式站最小修復（與 GCP cutover 分離）

9/21 正式站收盤 K 線已到當日，但完整分析／ETF 仍停在 9/17。
Hosted full run `35621897760` 的行情／法人／分點已通過，失敗在配息 coverage 0/52；
ETF run `35646588952` 的持股 52/52 已通過，官方配息 HTTP 連線被中斷。
這不是 billing zero-step。GitHub cron 還有獨立的數小時建立延遲，調整 exporter 無法承諾解決平台排程準點性。

把遷移分支中已測試的配息有限重試、公司清單完整性檢查與 ETF 工作台修正獨立發布到 hosted 正式路徑。
配息同一官方請求最多四次、30/60/120 秒退避；仍須通過 500 events／50 ETFs、80% 保留比例與逐檔完整性。
不改來源、不用舊資料冒充當日、不降低品質 gate、不切換 GCP writers，也不移除七個 hosted schedule。
ETF 增量匯出現在會同步更新現有個股 analysis 的 `etf` 區段（包括清空已退出持有），
保留 analysis 日期、策略、估值及 fallback provenance；不新增 per-stock ETF URL，也不重算全市場策略。
Manifest `incremental_updates.etf.stock_exposure_count` 記錄更新數，避免晚間 ETF 已更新但股票反查仍需等下次 full。
前端保留請求合併、舊回應失效防護，已完成的 API 快取最多 64 筆；ETF 搜尋支援名稱／代號並避免誤用先前代號。

### 2026-09-22 Copilot follow-up：股票 universe 與重疊快取閘門

正式刷新在任何 `stock_basic` upsert 前，必須先取得 TWSE 與 TPEx 的完整合併四碼股票 universe，且數量至少 1,800 檔。任一交易所請求失敗、回傳空／格式錯誤、或合併後低於門檻，都會回傳可診斷的錯誤並保留既有主檔；不可把部分 HTTP 200 回應寫入資料庫，再由後面的數量檢查補救。`run_refresh_pipeline()`、首次 bootstrap 與背景 K 線載入工作都會傳播這個失敗並停止後續刷新。只有明確傳入較小 `minimum_stock_count` 的單元測試／小型 fixture 才可使用低於正式門檻的 universe。

行情重疊刷新會涵蓋 `latest_date - 35` 日至 `latest_date`（含首尾）的日期。只要該窗口有行情、法人或 TPEx 行情列被更新，就必須以 `invalidate_range()` 清除窗口內每個 `screen_result_cache.as_of`；不可只刪最新日期，也不可讓 TPEx-only 更新略過失效。窗口外的歷史快取保留，之後由該日期的第一次查詢重新計算。

TPEx history fallback 若實際寫入窗口外較早日期，也必須以該 actual date 呼叫 `invalidate_as_of()`；不能只刪 requested start/end。失效要在 technical-indicator 重算之前完成，避免重算失敗後留下舊 screen 結果。`public_data_loader`、逐股 official reconciliation 與 bootstrap 的 invalidation SQL／commit 失敗均傳播，不可 blanket `except: pass` 後宣稱刷新成功。

### Oracle A1 目標資料流與切換狀態

Oracle 路徑由 `scripts/ops/oci_pipeline.py` 統一協調，IaC 與 systemd 在 `ops/oci/`。主機為 Ubuntu 24.04 ARM64、A1 Flex 正式目標 2 OCPU／12 GB、50 GB boot 加 50 GB data volume；若 home region 無 2 OCPU host capacity，先只能將 shadow bootstrap 降為 1 OCPU／12 GB。當 AUTO 與三個 fault domain 仍持續只回覆 `Out of host capacity`，可再用 1 OCPU／6 GB 取得容量，但 6 GB 僅是 acquisition/shadow 事故降級組態：完整 exporter、備份還原、Chromium 與盤後時限未通過前不得切 production，不通過就原地擴回 12 GB。Python 固定 3.11.15、Node 22.23.1、Wrangler 4.112.0，Python production pins 在 `requirements-production.txt`。FastAPI 內建 APScheduler 在主機仍固定 `SCHEDULER_ENABLED=false`，唯一排程 authority 是 systemd timers，避免重複 writer。

2026-07-22 Tokyo AD-1 的 2 OCPU／12 GB、1 OCPU／12 GB 與 AUTO／三個 fault domain 全部實測 `Out of host capacity`；第 42 次後已在不重建 E2、不碰已驗證快取的前提下，將 acquisition target 改為 1 OCPU／6 GB 繼續輪詢。`capacity_waiter_enabled=true` 是唯一核准的無人值守容量事故模式：暫用一台 Always Free E2.1.Micro instance principal 每十分鐘輪替 A1 的 AUTO／三個 fault domain，成功後建立並 attach 50 GB data volume、寫入 `success.json` 並自行停 timer。它沒有使用者 API key、沒有公開 ingress，也不是資料 pipeline。Waiter 對同名 instance／volume／attachment 必須唯一，且實際 shape、image、OCPU、memory、AD、tags、volume size、attachment type/device 全部吻合才可重用；不可只以 display name 選第一筆。若再改 live target，必須先停 timer、讓中途 oneshot 自然結束（不可 kill），並同時確認無 `success.json`、pending ID、A1、volume 或 attachment；在 timer 保持停止期間，兩份遠端設定必須分別用 temp + chmod + rename 原子寫入、讀回驗證一致，再更新 ignored `terraform.tfvars`，重查上述 absence gates 後才可重啟 timer。不可為這項 live 調整執行 Terraform apply。接手者必須先按 `docs/deployment.md` 將 `success.json` 的 image／fault domain／OCPU／memory 全數寫回 tfvars，再 import A1／volume／attachment 並確認無 replace/destroy；此時不可 apply cleanup。要等 A1 收到同 hash bundle、bootstrap authority 成功且第一份 backup 通過隔離還原後，才用新的 plan 移除 E2 waiter、dynamic group 與臨時 policy；不得提早刪 transport，也不得把臨時 policy 留到五日 shadow 或 production。

2026-07-22 10:51 的 tenancy 級稽核已排除租戶額度與儲存阻擋：Tokyo 只有 root compartment，無 quota policy，A1 OCPU／memory usage 均為 0。Limits/Resource Availability API 分別回報 regional service-limit available headroom 16 OCPU／96 GB、AD-scoped service-limit available headroom 41 OCPU／277 GB；兩者不是 Always Free 額度或實體主機容量，也不可相加，但足以排除本次 1 OCPU／6 GB 申請觸及 service limit。當時只有 E2 waiter 的 50 GB boot volume，Always Free block storage 尚餘 150 GB。官方 Compute Capacity Report 對 `VM.Standard.A1.Flex` 1 OCPU／6 GB 的 AUTO、FD1、FD2、FD3 全數回覆 `OUT_OF_HOST_CAPACITY`，所以是 Tokyo A1 實體主機池不足，不是配額問題。最新 live 稽核為 2026-07-27 00:07 台北：attempt 553 AUTO 明確 HTTP 500 `Out of host capacity`，attempt 554 FD1 於 00:01 因 OCI endpoint timeout fail closed；事後 OCI API 仍確認 `twn-stock-pipeline`、`twn-stock-data` 與 attachment 全為零，無 `success.json`／pending ID，timer enabled/active 且繼續自然輪詢。唯一 E2 waiter 與 50 GB boot 正常，transfer `current -> releases/29864530639-1` 的 authority/DB/site SHA-256 分別仍為 `269feb280a7534570b5e8c9fecfa304101e06b3c43b06b44ac775e91e58c052e`、`a8200789547831f1c7f44d80f6458bd3c7bdb761466ce0e8e14896c824feb0db`、`060a99247aa04bedb7211a0a35de73e2a365eab77bcda19a02c57fb51236ae7e`，zstd/本機副本一致，stager runner 已註銷。GitHub 當時一筆零步驟 stale mirror `30173579303` 已取消，runners/queued/waiting/in-progress 均為零；A1 註冊前仍須再查一次。不要改 quota、建付費 reservation、轉非 home region 或讓第二台 1 GB E2 執行 pipeline。Compute Capacity Report 僅作診斷，最終仍以 waiter 實際 launch 是否成功為準。

持久化目錄契約：

```text
/opt/twn-stock/releases/<git-sha>          # 程式 release
/opt/twn-stock/current                     # 原子程式 symlink
/srv/twn-stock/db/releases/<run-id>/chip_strategy.db
/srv/twn-stock/db/current                  # 原子 DB authority symlink
/srv/twn-stock/site/releases/<run-id>/dist
/srv/twn-stock/site/current                # 原子 Pages base symlink
/srv/twn-stock/runs/<run-id>                # log/report/workspace
/srv/twn-stock/state/ops.db                 # 僅維運狀態，不是前端 API
/srv/twn-stock/backup                       # 本機壓縮備份
```

任何 mutating stage 都先用 SQLite online backup 建 candidate，並持有 `/srv/twn-stock/locks/pipeline.lock` 全域鎖。`locks` 必須是 root:twnstock 0750，`pipeline.lock`／`backup.lock` 必須是 single-link regular、twnstock:twnstock 0660；中央 `validate-root` 會以 `O_NOFOLLOW` 驗證，不能把 lock 放回 writer-owned `state`。子程序只收到 candidate 的 `DATABASE_URL`；退出後執行 `wal_checkpoint(TRUNCATE)` 與 `PRAGMA quick_check`。資料 gate 通過才以同檔案系統 symlink rename 提升 DB；增量／完整 static gate、Wrangler upload 及 production/preview URL 上 8358 D/W/M+analysis smoke 都通過，才另行提升 site。DB 已成功而 Cloudflare 失敗時保留新 DB、舊 site；資料 gate 失敗則 candidate 不得成為 authority。

Smoke 不可只讀 mutable branch alias 的舊版本。每輪先對 candidate 跑本機 contract：依 manifest 重建每檔台股 analysis+D/W/M 與海外 D/W/M，核對宣告資產數，並逐檔拒絕重複檔名、路徑逃逸、缺檔、空檔及無效 JSON，再記錄 `_manifest.json` SHA-256；上傳後遠端 bytes 必須完全同 hash。Full 的 8358 三種 K 線只允許 `computed`，並要求 `production_freshness.ok=true` 且 target 等於本輪 expected session；market-close 只允許 `incremental_kline`，且 `incremental_updates.kline.as_of` 與三個最新 bar 必須等於 target；ETF 則要求自己的 patch as_of、recommendations 與 toolkit expected price date 都等於 target。HTTP gate 另讀首頁、chart/ETF SPA shell與全部 index hashed assets，最後用 Playwright Chromium實際渲染首頁、8358 canvas與 ETF 工作台。從 Wrangler 開始嘗試後遠端狀態就視為不確定；即使命令非零，仍必須自動重新部署 `site/current` 並以舊 manifest hash 驗證回復，不能只把本機 symlink 切回。

所有 service、backup/mirror/bootstrap shell 與 preloaded workflow 在第一個 lock/file create/delete 前都必須先跑 `oci_pipeline.py validate-root`：要求 `/srv/twn-stock` 是 mount point、實際 mounted ext4 的 UUID/label 與 `twnstock:twnstock 0640` data-volume sentinel 兩行內容精確一致，且至少保留 `TWN_STOCK_MIN_FREE_GB=8`；不可退回只會跟隨 symlink 的 `test -f`。這個 root control 必須是有限數值且不可降到 8 以下。失敗 candidate 立即清除，full 的 bulky frontend workspace 在 post-run free-space evidence 前移除，runs 保留 30 日；DB/site release 保留量與 code/runtime 三版 rollback 分開清理。每筆最終 `pipeline_runs.report_json` 另保存 `lock_wait_seconds`、`elapsed_seconds`、`storage_after` 與 systemd unit cgroup-v2 的 `memory.peak`、`memory.swap.peak`、`memory.events`、CPU usage；資源讀取一定 fail-soft，不得使原本成功／失敗結果無法落盤，但缺欄位不能通過 shadow。Playwright browser 固定共用 `/opt/twn-stock/runtime/playwright`，避免 root 安裝、`twnstock` 執行時找不到 Chromium。

01:30 backup 只在 authority verify 通過後持鎖做 SQLite `.backup`、site tar 與 `authority.json`；後者把 current DB/site 的相對 symlink release ID 與 source SHA-256 一併封存，三個 artifact 都寫入相對 `SHA256SUMS`。新檔移入七日 retention 前，`twn-stock-verify-backup` 必須在隔離的 `restore-drills` 目錄真正解壓兩份資料 artifact、拒絕 tar link/path escape，要求 restored site manifest 等於鎖內 source hash，並重跑 DB quick-check、完整 target site contract、至少 1,800 檔有效四碼 K 線，以及 exact target 上至少一筆正值 8358 K 線。SQLite online backup 是邏輯快照，header bytes 不保證與 source 相同；source/restored DB SHA 都要以串流記錄，但不可要求二者 byte-equal。`restore_verified_at` 與 final guard 都必須依序落在該 authority 的次日上午 00:00–12:00。Evidence 先 fsync 全部 backup bytes，再把 latest／historical 依序以 pending 耐久寫入，重採 wall-clock/cgroup 後把兩份 byte-identical JSON 改成 `evidence_commit_state=awaiting_guard`；只有最後一次 7,200 秒、12:00 deadline、memory/swap/OOM guard 通過，才可用 `O_EXCL` 建立 `state/backup-verifications/<release>.commit`。這個 marker 綁定 evidence SHA-256、release、guard 時間、elapsed 與最後資源樣本，是唯一 acceptance linearization point；缺少、孤兒、格式錯誤、digest/release 不符或 pre-guard marker 都拒絕，通過時才由 reader 正規化為 logical `committed`。任一寫入／最後 guard 失敗都移除 marker/historical、還原舊 latest 並刪除 OUT/R2。歷史 JSON+marker 保存 30 日；較晚但 current authority 未變的排程備份可成為 latest，卻不能取代該交易日首次 next-morning historical proof。Resource capture 失敗只把 evidence 標 unavailable，由 shadow gate 阻擋，不刪掉已通過實際還原的本機備份。R2 失敗會清除本輪 remote partial、保留本機 evidence 並令 service 告警；finalizer 失敗則清除本輪 R2 與未提交 local release。Cloud-init 與 bootstrap 都必須以 mount-dirfd `O_NOFOLLOW` 預建 `restore-drills`／`state/backup-verifications` 為 `twnstock:twnstock 0750`；全程 root-controlled `locks/backup.lock` 單飛，下一輪只清除 12 小時前、名稱與 direct-child 路徑皆嚴格吻合的 scratch、partial、draft 與未 committed 的 OUT/JSON/marker。演練本身失敗會刪除該 backup，shadow acceptance 告警則必須排在 retention/R2 後，不能在事故時阻止有效備份離站。

ETF 額外回傳 `persistence_class`、`safe_partial_persist`、`safe_partial_reasons`、`target_rows_committed`：只有持股與配息 gate 皆通過、且確實已 commit 正確 target-session 價格列，但 90% 價格 freshness 尚未通過時，才是 `cacheable_partial`。這種 candidate 可提升 DB 供下一輪補齊，但不得 export/deploy；`publishable` 才能發布，其他錯誤都是 `reject`。此分類不改 `/api/etf/*` 公開契約，也沒有放寬 toolkit freshness gate。

Oracle timers 使用台北時區：平日 13:35／13:50／14:05／14:15 market close、16:20 mainforce、18:25 full、20:40／22:40 ETF；Tue–Sat 02:30 與 Sat 11:00 K-line backfill；平日 23:30／週日 02:20 mainforce backfill；04:30 release sync、01:30 backup，並於 14:25／14:35／20:35／23:05 驗證當日應完成階段。mainforce child process group 必須在 18:18 終止、GCP lease 最晚 18:19 到期，mainforce terminal deadline 為 18:20；weekday full 固定 18:25 才啟動，因此不會等待同一 `pipeline.lock`。7,500 秒完整上限仍可在 20:30 完成，保留 20:35 fail-closed deadline 前的餘裕；20:40 ETF 仍隔離。`AccuracySec` 小且不加 randomized delay；仍以來源實際發布時間與既有 freshness gate 為準。

遷移 bootstrap 不能靠 GitHub cache REST API 下載 archive。在 OCI 安裝帶 `oci-bootstrap` label 的 repository self-hosted ARM64 runner 前，先列出並取消所有舊的 queued mirror／bootstrap runs，再安裝 runner 並只 dispatch 一筆新 `.github/workflows/bootstrap-oci-authorities.yml`；runner 固定使用獨立 `twnrunner` 帳號，不能成為 DB/site authority owner。2026-07-22 已取消零 step 的舊 03:30 mirror run `29867037257`，避免 A1 runner 上線後先拿到早於 authority bootstrap 的 job。A1 installer 必須以 root、零 positional arguments 執行；短效 registration token 只從隱藏 TTY、立即清除的環境或會正規化 PowerShell BOM/CRLF 的 stdin 讀入，內部透過官方 `ACTIONS_RUNNER_INPUT_TOKEN` 而非 `--token` argv 傳給 config，且註冊時不得有其他 `twnrunner` 程序；token 不得進 shell argv、unit、EnvironmentFile 或 diagnostics。它每次都要求 fresh non-symlink `/opt/actions-runner`、驗官方 ARM archive hash、拒絕 `twnrunner` 除 primary `twnrunner` 與 supplemental `twnstock` 以外的群組，並以 root-owned 固定 unit 讓 runner 僅以 `twnrunner` 執行；絕不能 sudo 執行 runner-owned `svc.sh`。Runner 是後續每日 mirror 仍要用的 persistent runner，不可加 `--ephemeral` 或 job 後刪 credentials；但必須加 `--disableupdate`，且 runner 版本／SHA 要在 GitHub 新版發布後 30 日內人工升版。兩個 self-hosted workflow 的第一步都要先驗 identity、groups、non-symlink canonical paths 與精確 owner/mode，再 checkout、讀 authority 或呼叫 sudo helper。預設 `authority_source=github-cache` 會在 default branch 上用 SHA-pinned `actions/cache/restore` 取得最新 `static-market-db-` 與 `static-pages-dist-`。若 A1 等待容量期間 cache 已過期，但已依下段搬出 portable bundle，可將四個檔案以 `root:twnstock`、目錄 0750／檔案 0640 放在 A1 data volume 的實體目錄 `/srv/twn-stock/bootstrap-transfer/current`，改用 `authority_source=preloaded-bundle`。`scripts/ops/restore_authority_bundle.py` 會封閉檔名集合、驗 production cache-key provenance、SHA-256、zstd、SQLite quick-check／1,800 檔／8358，並只解出正規化 regular file/directory tar；symlink、hardlink、device、路徑逃逸、重複檔名與超過 Pages 預算都會拒絕。這仍只產生 runner staging：root helper 以獨立 lock single-flight，把 DB、site 與兩份 env 的封閉集合複製到新建的 root:root 0700 sealed snapshot，拒絕 link、special file、hardlink 與 path escape；預算與 portable restore 一致，DB 8 GiB、site 20,000 files／4 GiB、每份 env 1 MiB，並須預留第二份 promotion copy 加 8 GiB。之後只對 sealed paths 執行 closed env whitelist、完整 manifest/files 驗證、安裝、promotion 與 activated authority verify；DB 必須有至少 1,800 檔四碼股、8358 正值 K 線，且網站 manifest 最新 authority target 當日至少 1,800 檔四碼股的 OHLCV 都為正值。Helper 依最新 target 實際來自 full、kline 或 ETF，用同 target 重跑對應 site contract；同日同時有 kline 與 ETF patch 時兩者皆必須通過，不得讓獨立還原的 DB/site cache 或 manifest 自身漂移。Promotion 後在同一 pipeline lock 內對 activated paths 重驗，並對 DB、site 全部 regular files/directories、release path 與 `db`/`site` current symlink parent directories 全數 fsync；這些完成前不得寫 `bootstrap-complete` marker、啟用 timers 或移除 sudo rule。不得先驗 mutable runner staging、稍後再複製。`.github/workflows/mirror-oci-caches.yml` 每日 03:30 只能 sudo-as-`twnstock` 執行無參數、固定輸出路徑的 snapshot helper，再由 runner 唯讀保存 rescue cache，沒有市場資料寫入或部署權限。Bootstrap 會刻意以 Actions secrets 覆寫成封閉 shadow public/secret 集合；R2／SMTP 與額外 non-secret controls 必須等 bootstrap 成功後才補回，然後立即手動執行第一份 backup 並要求 `/srv/twn-stock/state/last-backup-verify.json` 為 success。非機密控制放 `/etc/twn-stock/pipeline.env`（root:twnstock 0640）；Cloudflare、FinMind、R2 與 SMTP credentials 只放 `/etc/twn-stock/secrets.env`（root:root 0600），由 systemd 在降權前載入。不得 root-source runner text，也不得把 secret 放進 Terraform state、cloud-init、Git 或 Actions log。

A1 尚缺容量時，只能用 `ops/oci/bin/install-cache-stager-runner.sh` 把暫時 E2 註冊成 `oci-cache-stager` X64 runner；A1 的 ARM installer 不可共用。E2 installer 固定 Actions runner 2.336.0 與官方 Linux X64 SHA，建立沒有 sudo／`twnstock` 群組的 dedicated `twnrunner`，transfer root 固定為 `twnrunner:twnrunner 0700`，並以 `--ephemeral --disableupdate` 只處理一個 job。Installer 必須用 UID-scoped firewall 只 deny `twnrunner` 到 OCI metadata HTTP/80，不能封鎖整個 `169.254.169.254`，因為同 IP 也是 OCI DNS resolver；service 啟動前須以固定 iptables check fail closed，避免 job 借用 waiter instance principal。Token 只可由隱藏 TTY prompt、立即 unset 的 `RUNNER_TOKEN` shell environment 或非互動 stdin 傳入，不接受 positional token、不進 EnvironmentFile／unit／log；stdin 必須正規化 PowerShell 5 的 UTF-8 BOM／CRLF，config 只從官方 `ACTIONS_RUNNER_INPUT_TOKEN` 讀取且註冊時不得有其他同 UID 程序。註冊前失敗要移除 installer-owned runtime；一旦開始註冊，config/start 狀態不明就保留 runtime 供檢查 repository runner list 與明確 deregister。One-job service 正常停止時刪除 runner credentials。`.github/workflows/stage-oci-cache-transfer.yml` 第一個 step 必須再次驗證 username、非 symlink transfer root 與精確 owner/mode，不能讓 root／ubuntu runner 繞過隔離。之後才清空 workspace、還原 production prefix、SQLite backup、驗 stock/K-line count、manifest 的全部實體 JSON、1,800／8358，最後 zstd 並寫 SHA256 到 `/var/lib/twn-stock-authority-transfer/current`。它不接觸 Cloudflare secret、不建立 authority、不啟用 timer；A1 取得後先在 E2 與 A1 各驗一次 SHA256、經 VCN/Bastion 搬走 bundle，但必須保留 E2／transfer 直到 A1 bootstrap 與第一份 restore-tested backup 都成功，再以新的 Terraform cleanup plan 同時移除 runner/service/transfer、E2 boot volume 與臨時 IAM。Shadow mirror key 固定是 `oci-shadow-market-db-*`／`oci-shadow-pages-*`，絕不能匹配 hosted writers 的 `static-market-db-`／`static-pages-dist-`；只有主機明確切成 production 後 mirror 才可寫 `static-*-oci-*` rescue prefix。

E2 runner root 與 fixed service 安裝前都必須不存在；其群組集合精確只能是 primary `twnrunner`，不得有 `docker`、`lxd`、`disk` 或任何 supplemental group，stager workflow 第一個 step 同樣重驗。註冊開始後若 config／systemd start 失敗，cleanup 要先停 service，但保留 runtime 與 UID-scoped metadata deny 到明確 deregistration／teardown，不能在可能仍在線時開放 instance principal。A1 root sealer 的 promotion headroom 使用 block rounding 加 metadata allowance；實際 DB/site copy 完成後仍在 pipeline lock 內重查 8 GiB 加小額 symlink margin，未過時 current 不動並刪除本輪 partial releases。

切換順序固定為：bootstrap → `TWN_STOCK_PUBLISH=shadow` → `oracle-shadow` Pages preview 五個官方交易日並由 `twn-stock-run-stage acceptance require-ready` 核准 → `disable --now` 全部九個 OCI authority timers（六個 writer 加 verify、backup、release-sync）並確認對應 service quiescent、排空所有 hosted queued/waiting/in-progress writer → 在持久設定仍為 shadow 時由 `twn-stock@cutover.service` 做一次性 production full 與 exact-hash/browser smoke → 合併預備好的 hosted schedule-removal PR並再次確認佇列為空 → 才原子把持久設定改為 production、重啟 timers。一次性 production coordinator 在取 `pipeline.lock` 前會機械確認九個 timers disabled/inactive、service inactive/failed 且沒有 pending systemd job，重跑 fresh `require-ready` 並保存該報告的 exact hash、current DB/site release+hash 與已解析 code/runtime 路徑指紋；取得 lock 後再查一次 quiescence與全部指紋，任何 shadow writer、acceptance report 或 release-sync 在 gate 與 lock 之間發生改變都會拒絕切換。該次 production run 會把已消耗的 report SHA/session、DB/site release+hash 與 code/runtime 路徑完整寫入 `pipeline_runs.report_json.cutover_acceptance_fingerprint`，後續 collect 改寫聚合報告也不會消除稽核軌跡。只有 `full --publish production` 可走這條路，wrapper 在持久模式非 shadow、額外參數非 acceptance mode 或 stage 非 full 時都 fail closed；不能用舊 JSON、降低 session 參數、其他 stage、直接 wrapper 或先改持久 env 來繞過。任何一步失敗都保持／改回 shadow，不能讓一次失敗的 production smoke 留下後續 timer 繼續發布；`workflow_dispatch` 必須保留作救援。

五日驗收的非機密設定在 `/etc/twn-stock/pipeline.env`：`TWN_STOCK_EXPECTED_OCPUS=1`、`TWN_STOCK_EXPECTED_MEMORY_GB=6`、`TWN_STOCK_SHADOW_REQUIRED_SESSIONS=5`；session 值只能是 5–20，不能降低成一日，memory 與 `TWN_STOCK_MIN_FREE_GB` 都必須 finite，free-space 門檻不可低於 8。前兩者必須逐欄等於 waiter `success.json`／import 後實際 shape，resize 時原子更新；不能從本輪 peak 自我推定額度。`scripts/ops/oci_shadow_acceptance.py collect` 使用官方 TWSE holiday schedule（網路失敗可用 370 日內的官方 cache）；TWSE endpoint通常只回當年，因此每次成功更新會合併保留 cache 中上一個官方年度，若一月 20-session window跨年但沒有前一年 authority就 fail closed，不可把未知休市日當普通 weekday。驗收只讀 `state/ops.db` 與 DB authority，並要求：market-close 14:30、mainforce 18:20、full 20:35、ETF 23:05 前；四輪 DB promotion，三個 site stage 另需 promotion、local/remote target+kind、candidate SHA與遠端 SHA相等、HTTP contract及首頁／8358 chart canvas／ETF Chromium；full 的 production freshness、fallback、strategy、serial worker與 phase timing；每個 writer attempt 的 memory peak <=90%、swap <=1 GiB、zero OOM、lock wait <=5 秒、free >=8 GiB，full <=7,500 秒。`kline-backfill`／`mainforce-backfill` 各須在候選連續窗口內至少一輪乾淨成功；任何 writer failed/stale/OOM/resource/storage/lock 或 malformed/future/inverted start/finish timestamp 都映射到最近官方 session並重置，無法安全映射則令整體 invalid，不能從 SQL時間篩選中消失。第一個 market-close shadow session 前固定 collecting；四階段各在自己的 deadline 後立即 terminal，不等到 23:05。每日 01:30 isolated restore 後才完成前一交易日；`restore_verified_at` 與後續 final `verified_at` 都須按序落在次日 00:00–12:00，23:59 restore／00:01 finalize 不能算次晨演練。逐份證據在 `state/backup-verifications/` 保留 30 日且不要求七日後已 prune 的歷史 artifact 仍存在。ready 前另外要求 DB/site current 為 release root 下的相對 symlink、current target 等於最新官方 session、current DB quick-check 與最新乾淨 pipeline lineage、current local/remote exact manifest，以及最新尚存在的 restore drill 精確符合 current source release/hash；這與每個 session 的歷史 next-morning evidence 分開，所以週六 full、週日新 backup 不會錯誤抹掉週五驗收。`state/shadow-acceptance.json` 是聚合報告；`collect` 對 collecting/ready 回 0、current invalid 回非 0，`require-ready` 只有 ready 回 0。手動唯讀診斷可使用 `/usr/local/sbin/twn-stock-run-stage acceptance [collect|require-ready]`，由 wrapper 安全載入 root-controlled env；mutating stage／backup／cutover 必須走 systemd unit。GitHub billing 用盡後正式站 target 停在 2026-07-20，故舊 production 只作非阻擋 UI／歷史 baseline；不可假裝它是同日 comparator，也不可讓其 stale target 永久阻擋 Oracle 的官方 session gate。

補充安全契約：bootstrap 的 process single-flight 固定在 root-only `/run/twn-stock-bootstrap/bootstrap.lock`，authority writer lock 則固定在 root-controlled `/srv/twn-stock/locks/pipeline.lock`。未完成重跑在封存新輸入前，會透過 mount/release dirfd 只清理未被 current 參照、名稱嚴格為 `bootstrap-<UTC>-<pid>` 的殘留 release；任意名稱、symlink 或 current target 一律保留／拒絕。`state/bootstrap-complete` 必須是空的 single-link root:root 0644 regular file，使用 `O_NOFOLLOW` 安全檢查與 `O_EXCL` 建立後 fsync parent；unsafe marker fail closed，已完成的安全 marker 重跑則不得先停 timers。

Shadow acceptance 對備份只認 historical JSON 與其獨立 `.commit` marker 的完整 pair；marker 必須精確綁定 JSON SHA-256、release、guarded time、elapsed 與最後 cgroup sample。它還會重驗 current DB 在 exact manifest target 上有正值 8358 K 線。較晚的 unchanged-authority scheduled backup 可作 current latest，但每個交易日仍必須保留自己的 first-next-morning historical proof；這條規則取代任何把 JSON 本身 `committed` 字樣或 `evidence_committed_at` 當成 final commit 的舊說明。

### 舊 GitHub-hosted 路徑（切換前 production／切換後 rescue）

1. GitHub Actions workflow：`.github/workflows/deploy-cloudflare-pages.yml`
2. 入口腳本：`python scripts/export_static_api.py --refresh-mode daily --out frontend/public/static-api`
3. 背景 pipeline：`backend/services/refresh_pipeline.py`
4. SQLite cache：`chip_strategy.db`、`chip_strategy.db-wal`、`chip_strategy.db-shm`
5. 前端 build：`VITE_STATIC_API=true npm run build`
6. 部署：Wrangler Direct Upload 到 Cloudflare Pages

`kline_technical.volume` 的唯一合法單位是「張」，不是股。TWSE `MI_INDEX` 與 TPEx `TradingShares` 都回傳股數，必須在來源解析時除以 1000；永豐 DJ 日 K 已是張，不可再除一次。每日 pipeline 會重抓最近 35 個日曆日，以官方資料覆蓋末端舊列，避免只從 `MAX(date)+1` 開始而留下錯誤最後一根。

正式平日拆成四個發布／維護階段（台北時間；GitHub cron 是 best-effort，可能延後啟動）：

1. `.github/workflows/refresh-market-close.yml` 於 13:45、14:05、14:20 重複嘗試。先跑官方 TWSE/TPEx 行情重疊補抓與 60 日 K 線品質稽核；13:30 cutoff 後要求「最新應公布交易日」有有效正 OHLCV，法人欄位會寫入與記錄但不作此階段硬閘門。成功後還原最後一次成功完整部署保存的 `static-pages-dist-` 快照，以 `scripts/export_incremental_static.py --kind kline` 只重算全台股 D360/W200/M120，通過 1,800 檔與 required stock 8358 閘門後直接 Wrangler 上線。正常排程的操作目標是 14:30 前可見當日 K 線；因 GitHub cron 不保證準點，三次觸發與 14:25／14:35 watchdog 是降低延遲風險，不是 SLA。
2. `.github/workflows/refresh-mainforce-latest.yml` 於 16:20 執行。先再抓指定交易日的 TWSE/TPEx 行情與上市／上櫃法人並通過 freshness gate，才抓完整有效當日四碼股的永豐最新分點；若緊鄰前一交易日整檔缺資料，另以 history endpoint 修一日缺口。它同樣不做靜態匯出。
3. `.github/workflows/deploy-cloudflare-pages.yml` 保留 17:10 `daily` 全功能 refresh、static export、build 與 Pages upload；週六 09:30 補跑 TDCC。正式 deploy 固定設 `DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT=0`，所以只沿用／修復最新分點，不在發布 critical path 逐日補歷史。Exporter 的 `--require-production-freshness` 在逐股匯出前再次驗證預期交易日的 K 線、法人與分點，失敗即停止，因此不會花 40 分鐘後才發現舊資料，也不會上傳或保存失敗 run 的新 cache。
4. `.github/workflows/refresh-etf-holdings.yml` 於 20:40、22:40 更新 TWSE ETF 清單、全部國內主動式與規模前 30 的國內被動式 ETF 持股。ETF master 每次先 staging，必須至少 100 筆且不得低於前次 80%，通過後才在同一 transaction upsert 並刪除來源已不存在的舊列。它另以 TWSE `STOCK_DAY` 補齊／重疊刷新主動式 `00981A` 等非四碼 ETF 的官方 OHLCV，並從證交所 ETF e添富 `https://wwwc.twse.com.tw/zh/ETFortune-institute/dividendList` 同步近五年到次年的除息、收益分配基準日、發放日與每單位現金收益分配。價格刷新固定先對全部 tracked ETF 只抓 expected target session（最多兩 workers），空白或例外只重試缺檔並降成單 worker/backoff；立即寫入成功列並先跑原 90% gate，未過便跳過歷史且 fail closed。只有 gate 通過才 best-effort 回補 target 前一日以前的既有 5y/400d/65d 歷史範圍，歷史失敗不得撤銷 target K 線；`target_fetch`、`history_backfill` 是正式診斷契約。配息是 full 與 ETF writer 共用的單一市場級官方請求；為吸收短暫 HTTP 5xx／空 HTML，最多嘗試四次並以 30／60／120 秒 backoff，成功報告的 `dividend_calendar.fetch` 保留嘗試次數與先前錯誤。四次仍失敗必須保留既有 cache 並令本輪非零結束，不能把舊 universe 或 0/52 coverage 放行。配息先在記憶體 staging；冷啟動至少要有 500 筆事件、50 個 ETF 代號，後續來源與同一 universe 的列數都不得低於前次 80%，所有檢查通過後才於同一 transaction 取代 covered range、`etf_dividend_coverage` 逐檔 authority 與記錄精確 universe 的 sync state；新增 ETF 在下一次成功同步前必須是 `資料待補`。任何一個新 gate 失敗都保留既有 cache、令 stage 非零結束，且 17:10 daily/full production export 也會停止；完整與增量 exporter 還會要求 `/api/etf/toolkit` 是 computed、非空、價格 freshness 通過且配息完整，不能用 fallback 空資產取代。不讓舊價或殘缺工具頁綠燈上線。持股主閘門仍要求至少追蹤 20 檔、本輪成功載入至少 20 檔且達 requested 的 80%、至少 80% 持股揭露距市場日不超過三個日曆日；通過後以 `--kind etf` 更新 ETF 市場資產並發布，不重跑前端 build 或逐股 analysis。MoneyDJ 揭露可能晚於收盤，故不能硬要求每檔都與 K 線同日；實際 target／最新揭露、價格／配息刷新結果與日期分布保存在 `etf-refresh-*` artifact。注意 13:45–14:20 的快速 market-close patch 仍只匯出四碼台股 K 線；尾碼主動 ETF 的 toolkit 價格目前最早由 17:10 完整 run 更新，若要承諾 14:30 必須另接 dedicated suffix-ETF refresh 與 toolkit incremental export。

`.github/workflows/daily-refresh-watchdog.yml` 是不寫 SQLite 的獨立自癒守門員，平日 14:25、14:35 先檢查收盤 K 線，15:05–23:05 每小時再依序重查收盤 K 線、16:20 分點、17:10 完整部署，並在各自 cutoff 後檢查 ETF 與分點歷史回補。它只看 default branch；若 cutoff 後沒有成功或仍在執行中的 run，便以 `workflow_dispatch` 在 default branch 補派「最早缺失的前置階段」，每次最多一個，避免共享 SQLite concurrency queue 的 pending writer 互相取代。23:05 會先補缺失／失敗的 ETF 排程，前置皆健康後才以 `stock_limit=60` 補派缺失的 `backfill-mainforce.yml`；active 前置任務會讓下游等待下一輪，失敗 run 不算健康。deploy run name 固定帶 `pages:<project>`，守門員只接受 `pages:twn-stock-market-analysis`，測試專案的手動成功不會壓掉正式站復原。手動執行 watchdog 時仍只補派已過 cutoff 的階段。它增加同日最終復原機會，但仍受 GitHub schedule best-effort 限制，只補「任務未建立／已失敗」這一層，不取代各資料 workflow 內的日期、覆蓋率與品質閘門。

`scripts/refresh_daily_stage.py` 依台北 13:30／16:00 cutoff 與 TWSE 官方 `holidaySchedule` 往前解出「此刻應已公布的最近交易日」；cron 跨夜延遲、週末與官方休市不會拿尚未收盤的今天誤判。官方日曆本身失敗時才退到 weekday 規則，後續資料日期／覆蓋閘門仍會 fail-safe。兩個輕量階段各自失敗會等 10 分鐘再重試一次；JSON diagnostic artifact 保留 14 日，Actions Step Summary 同時列出 target、K 線／法人／分點最新日期、stock/row coverage 及失敗原因。

Coverage 不是固定低比例放行，而是以 target 前五個有效市場日的股票數中位數為動態基準：K 線至少 `max(1800, ceil(歷史中位數 × 95%))`；法人至少 `max(1600, ceil(歷史中位數 × 90%))`；分點至少 `max(1700, ceil(當日有效 K 線股數 × 95%), ceil(歷史中位數 × 95%))`。分點另要求本輪 loaded/requested 至少 95%、來源日期等於 target、HTTP/parse failures 與 empty/untrusted 各不超過 5%，且每檔成功快照必須通過成交量可行的有效分點列門檻：一般為八列；當日 K 線成交量低於八張時才用 `min(8, max(1, floor(volume_lots)))` 作為保守的低流動性例外，不宣稱成交張數在數學上限制分點數；無效或缺少成交量時 fail closed 回八列。高量股仍固定八列，95%／5% 全市場閘門也不變。latest loader 在任何 delete/insert 前必須驗證網頁來源日等於 target；override 不得掩蓋錯日或缺日頁面。`row_floor_policy`、`row_floor_counts`、`full_density_stocks`、`sparse_valid_stocks`、`stocks_below_required_rows`、`target_mainforce_full_density_stocks`、`target_mainforce_sparse_valid_stocks` 與 `target_mainforce_below_required_stocks` 讓排程及部署閘門檢查同一套單檔密度。coverage SQL 與 request universe 都 join `stock_basic`，並只計入同股同日完整正 OHLCV，zero-volume placeholder、額外代號與尚未進主檔的代號不在分母或分子。14:20 與完整 `daily` 會先刷新 TWSE／TPEx 公司主檔，讓新上市與更名能進入下一步。門檻保留少數停牌、來源個股缺頁與短暫錯誤，但會攔住單一交易所消失或 parser 全面退化；不要把某一天的股票數硬寫成永久預期值。這些是發布閘門，不代表第三方排行是官方全量逐分點 feed。

17:10 `daily + --require-production-freshness` 會把初檢證據傳入 refresh pipeline；股票主檔、行情與品質稽核等可能改寫 SQLite 的階段完成後，必須以當下重新解析的 production target 再驗一次。只有初檢、分點前複檢及 exporter 終檢三者 target 相同且完整通過時，才可沿用 16:20 已驗證的最新分點並跳過重複的全市場 latest HTTP。歷史分點補抓已完全移到獨立 workflow，17:10 不再執行；這不改變最新分點日期、覆蓋率或最終 freshness gate。初檢／複檢失敗、證據不完整，或分點階段前跨過 16:00 造成 target 漂移時，必須回到既有最新資料抓取／修復路徑；若修復完成後到 exporter 終檢之間 target 才改變，則 fail closed 並重跑，不會在同一 exporter 內再次 refresh。兩種情況都不能拿昨日快照冒充今日資料或放寬最終閘門。

另有兩個漸進回補 workflow：`.github/workflows/backfill-mainforce.yml` 平日 22:20（台北）輪替 60 檔、每週日 02:20 輪替 240 檔，兩者都以 60 個實際交易日分點為目標；手動 dispatch 若提供 `stock_limit`，該值優先於排程批次。`.github/workflows/backfill-kline-history.yml` 在十年歷史 backlog 尚未清空期間，平日 19:30 及每週六 11:00 各輪替 240 檔，使用 FinMind `TaiwanStockPrice` 把台股歷史往十年／約 2,520 根擴充。六個 SQLite writer 共用 `market-database-writer` concurrency group，避免同時寫 SQLite；watchdog 不寫資料庫，所以不計入 writer 數。cache key 固定包含 `${{ github.run_id }}` 與 `${{ github.run_attempt }}`，所以同一 run 的 rerun 也不會撞 immutable key；以 `static-market-db-` prefix 還原最近快照。三個輕量與兩個回補 workflow 使用 `fail-on-cache-miss: true`，只有 deploy 可 cold bootstrap。成功後的 best-effort 清理會先留 7 份舊 SQLite cache，post-save 後總數約 8 份；Pages 快照以 `static-pages-dist-` 保存最近 3 份。不要移除 `actions: write`、清理步驟或其 `continue-on-error`，否則 cache 可能逼近 repo 10GB 配額。

每次成功完整部署會在 Wrangler 成功後保存 `frontend/dist` 為 `static-pages-dist-${run_id}-${run_attempt}`；快速 K 線／ETF 發布必須還原此快照、驗證 `_manifest.json` 的 1,800 檔、8358 四資產與既有 fallback gate，才可覆寫自己的 URL 並合併 manifest。快速發布不是完整匯出的替代品：K 線 patch 不重算 `/analysis`，ETF patch 不重算策略；17:10 完整 deploy 仍是全站契約與 freshness 的權威。若 Pages 快照 cache miss 或基底已超出 gate，必須 fail closed，不可從空 `dist` 部署。

使用者開網頁不直接抓市場資料；正常日 K 會在收盤快速發布成功後先換版，16:20 維護分點，17:10 完整部署刷新全站，ETF 則在晚間持股揭露後再換版。手動重新部署時，在 GitHub Actions 執行 `Deploy static site to Cloudflare Pages`，`refresh_mode` 可用：

| mode | 用途 |
| --- | --- |
| `none` | 不更新資料，只重新匯出現有 SQLite cache |
| `warm` | 重建快取與靜態 JSON，不抓外部資料 |
| `daily` | 平日盤後更新，正式站預設 |
| `bootstrap` | 補齊基礎資料缺口，包含 K 線不足檔 |
| `full` | 全量維護模式：補滿全市場不足的 K 線、更新資料源並重建靜態 JSON；資料管線大改後手動跑 |

### K 線資料品質服務

`backend/services/data_quality.py` 由 `run_refresh_pipeline()` 自動執行，結果寫入 `data_quality_audit`，並顯示在 `/data-manager`：

- `daily` 掃最近 60 日；`full` / `bootstrap` 掃最近 2,000 日。
- 同股前後各 12 根成交量取中位數。只有孤立值超過基準 300 倍，且除以 1000 後落在基準 0.1 至 10 倍，才自動修復為張。
- OHLC 缺值、非正值、最高／最低價區間不合法及停更股票只列入報告，不自動猜值。
- 公開市場資料偶會產生成交量 0 且 OHLC 全為 NULL 的停牌／無報價 placeholder。資料庫保留原始列供稽核，但 `get_kline_series()` 必須在套用 limit 前排除任一 OHLC 缺值的列；個股 analysis `as_of` 也只取最新有效 K 棒。
- 本機動態後端可用 `POST /api/data/audit-kline-job?fix=true&lookback_days=45` 手動啟動；線上靜態版由 Actions 排程執行。

2026-07-10 的事故根因是 TWSE/TPEx 最近日資料把股數寫入以張為單位的欄位，正式 CDN 全市場掃描在 1,974 檔中找到 797 根高度確定的 1000 倍異常。修復需同時保留三層防線：來源轉換、最近區間重疊更新、資料庫稽核；不可只在前端把 `M` 改成 `K`。

最新分點密度計算會先丟棄 `buy=0` 且 `sell=0` 的無訊號列，再套用上述 volume-aware 單檔門檻。2026-07-13 首次實跑共有 103 檔 empty/untrusted（5.27%），固定八列是其中的結構性因素：可檢視的前 50 檔中有 30 檔成交量低於八張（例如 1213 六張、2924 一張）。
這些數字支持「低流動性需分層」，不證明所有 103 檔的單一根因，也不證明成交張數是分點數的數學上限。因此只加入保守的單檔低量例外，不改 95%／5% 全市場閘門。
後續實跑 run `29275478965` 兩輪各有 68／64 檔 Sinotrade 30 秒 read timeout，前 50 檔失敗樣本完全不重疊，而合併後 persisted 快照為 1,903 檔（97.29%）、低於列門檻 0；這與逐檔瞬時網路波動一致，因此不應降低 coverage。latest loader 使用未加倍且上限 6 的設定 worker 數，完成全市場首輪後，只將 `requests.RequestException` 的個股以最多 4 workers 批次重送一次；錯日、空頁、解析錯誤或低密度頁不得靠 retry 變成有效。
刷新前會刪除舊版 loader 曾寫入、且低於同一 volume-aware 門檻的同日殘缺快照；這些列改回 unknown。完整的既有快照仍會在上游空白、解析錯誤、錯日或低密度回應時保留。完整 `daily/full/bootstrap` 流程的歷史補抓只做到 `as_of` 前一日；當日快照只允許較嚴格的 latest loader 寫入，避免 history loader 把剛拒絕的當日頁重新插回。

## 估值資料

估值頁 `/valuation` 使用：

- `quarterly_eps`：單季 EPS，來源為永豐 DJ 季損益頁。
- `monthly_revenue`：最新公告月營收與來源提供的 YoY，來源為 TWSE/TPEx OpenAPI。
- `kline_technical`：日 K；`full/bootstrap` 基線為每檔 1,280 根，獨立平日與週六回補再漸進擴至十年／約 2,520 根。
- `monthly_pe`：月均價除以當時 TTM EPS。
- `valuation_snapshot`：每檔最新估值快照。
- `stock_theme_cache`：精細族群與熱門題材 tag。
- `company_profile_cache`：每檔股票一筆 `profile_json`、`themes_json` 與來源狀態；固定 precedence 是 `curated` 第一方內容 → `official_website` 官網 metadata → 使用者提供且明標未逐檔覆核的 AI Stock Map 離線 `reference` → 既有 Yahoo `reference` 摘要 → `taxonomy_fallback`。API／UI 的 `profile_source_status` 合法值仍只有 `curated`、`official_website`、`reference`、`taxonomy_fallback`；AI 與 Yahoo 同屬 `reference`，要用 profile 內的 `reference_source`、`reference_notice`、`reference_verified=false` 區分，不能新增第五種狀態讓既有 consumer 失效。
- `kline_history_backfill`：FinMind 十年區間回補稽核，狀態為 `complete`、`full_range_complete`、`recent_listing_complete`、`partial_retry` 或 `failed`。候選先完成全市場未嘗試股票，再重試最舊的 partial/failed；已有完整區間或可證明近期上市的 cache，即使本輪 `loaded=0` 仍應標成相應 complete，而不是 failed。完成判定除首末日期外還要檢查有效交易日密度：20 檔以上的資料庫以每天至少涵蓋 `max(10, ceil(股票池 × 5%))` 檔的日期作為休市感知市場日曆，個股需覆蓋其中至少 80%；市場日曆太小、未橫跨完整區間或長區間本身過度稀疏時，退回至少 70% 平日的保守門檻。這不是強迫每股精確 2,520 根，但只有區間首尾少數幾根的 partial response 絕不可標為完成。
- `forward_eps_estimate`：自動發現與人工覆核的逐機構前瞻 EPS。
- `stock_capital_snapshot`：TWSE/TPEx MOPS OpenAPI 公開普通股數，供 P/S 與題材增量 EPS 使用。
- `catalyst_scenario`：新產品／訂單低、中、高假設；永遠獨立於自動推薦。

核准資料的 production authority 是版控檔 `backend/data/valuation_estimates.json` 與 `backend/data/valuation_catalysts.json`。資料庫可保存 `pending` 發現結果，但只有 JSON 同步進來的 `approved` 資料可以影響正式 API。核准前必須確認公開來源同時指出股票、目標年度、具名機構與 EPS；不可保存付費報告全文。

維護順序在 `refresh_pipeline.ensure_valuation_inputs()`：

1. `sync_curated_valuation_inputs()` 將版控核准資料同步到 DB。
2. `discover_forward_eps_candidates()` 從公開新聞 RSS 發現候選，只寫 `pending` review queue。
3. `sync_capital_snapshots()` 從 TWSE `t187ap03_L` 與 TPEx `mopsfin_t187ap03_O` 同步股本。
4. `load_latest_monthly_revenue()` 同步最新公告月營收與 YoY。
5. 找出 EPS 少於 4 季，或未更新到應已公告季度的股票，再用 `load_real_eps_sinotrade()` 補齊。
6. 用 `build_monthly_pe(years=5)` 重建月均 PE。
7. 用 `rebuild_valuation_snapshot()` 重建估值帶。

`estimate_eps()` 的自動推薦順序是：至少三家、180 日內、同一目標年度的核准法人共識；有至少兩項加速證據的公告 run-rate；有三個月資料的營收動能；TTM。少於三家共識只顯示參考，不可推薦。每個模型都回傳 `applicability`、`limitations`、`target_period`、`confidence` 與 `source_count`。

估值帶 v2 不再使用簡單分位數，也不把 null 轉成 0：

1. 自身 PE 保留 `0 < PE < 200` 的最近 60 個月，至少 20 個月。
2. 排序後移除頭尾各 10%，低端與高端各取 `min(10, max(4, 20%樣本))` 平均。
3. 在低高端間等距建立六個錨點；第 2 至第 6 錨點是五個檔位 boundary。
4. 自身不足時，正 EPS 優先用精細族群至少 8 家的前瞻 PE，再退到原產業至少 12 家。
5. EPS 非正時，使用同業 P/S：`價格 = 同業 P/S × (MOPS TTM營收千元 × 1000) ÷ 普通股數`。此時 `band_metric=ps` 且 `pe_q1..pe_q5` 必須維持 null；不可混用千元營收與元市值。
6. 六個價格錨點四捨五入到 0.01 元後仍須全為正且嚴格遞增；否則退回資料不足，不得輸出 0–0 或重複 boundary。

狀態值：`ok_own_pe`、`ok_peer_pe`、`ok_peer_ps`、`no_eps`、`no_shares`、`insufficient_peers`、`no_price`。每筆另有 `status_reason`、`band_source`、`peer_count`、六個 metric anchors 與六個 price anchors JSON。

題材增量 EPS 公式為 `數量 × ASP × 匯率 × 公司承接比例 × 淨利率 ÷ 稀釋股數`。上詮 CPO/FAU 初始情境只根據公司公開量產時程設定研究假設；UI 必須同時顯示「非公司財測」與來源，且不得加進 `forecast_eps`。

原有公告與營收模型仍保留。API 會同時回傳自動推薦、TTM、公告季年化、營收動能與景氣上緣情境；每個情境都有自己的未來四季虛線指引與重算後價格邊界。每檔快照會保存：

- `forecast_eps`：估值帶使用的基準前瞻 EPS。
- `forecast_low_eps` / `forecast_high_eps`：保守與上緣情境，不應當作已實現盈餘。
- `forecast_method`、`forecast_confidence`、`forecast_signal_count`：模型可追溯性。
- `cycle_tier`：使用上緣 EPS 時的情境估值帶，須與基準 `tier` 分開解讀。

例如記憶體上行週期中，Q1 已公告 EPS 與月營收 YoY 會比落後四季 TTM 更快反映獲利；模型仍會在 UI 顯示情境區間與信心，不會把上緣值偽裝成公司指引或法人共識。

靜態匯出會產生全市場列表：

```text
/api/valuation?sort=stock_id&direction=asc&limit=5000
/api/valuation/detail-index?quarters=8
/api/valuation/review-queue
```

前端在靜態模式用這些市場包做搜尋、估值帶排序、本益比排序與標籤篩選；打開個股時讀 `/api/stocks/{stock_id}/analysis`，一次取得估值、籌碼 summary/series、集保、型態、分點、ETF、公司介紹、題材、策略決策與衍生商品。每檔台股只匯出 D/W/M K 線及整合 analysis 四個 JSON；ETF 頁也從 analysis 取 `.etf`，不可再建立 `/api/etf/stock/{id}` 與兩個 `/api/chip-strength/{id}` 冗餘靜態檔。0050／0056 是穩定 chart anchors：只要 SQLite 有正值 K 線，即使它們不在 `stock_basic`、也未出現在當日排行榜，四個資產仍必須匯出並通過 required/completeness gate；manifest 的 `static_taiwan_chart_anchor_ids` 保存實際納入清單，`static_taiwan_chart_stock_count` 保存 market 加實際 anchors 的合約檔數，`expected_taiwan_stock_asset_count` 必須等於該數量乘四，不可只用 `market_stock_count` 驗證。這修正了 2026-07-30 full export 因排行榜變動而刪除 0056 四資產的退化，以及第一次補入 anchors 後被舊 manifest 計數器誤擋的問題。Exporter 對每個 symbol 只讀一次最多 2,880 根日 K，再用與 API 相同的 aggregation 衍生 D360/W200/M120。策略回測只新增單一 `/api/market/strategy-lab` 全市場資產，不可改成每股 × 每策略檔案。這項 7→4 檔／股變更把約 1,974 檔市場的逐股資產從約 13,818 降至約 7,896，並保留 Pages 20,000 asset 餘裕。

Cloud Run `full` 的策略研究會讀取四百萬列以上 K 線。原始 OHLCV 必須維持輸入精度以保留圖表／稽核語意；僅 trailing-only 衍生研究欄位可在計算完成後逐欄轉為 float32，且大型 rolling／monthly 暫存 Series 必須在使用後立即釋放。2026-07-30 post-anchor full 雖 terminal-success、零 swap／OOM，但 `process-tree-rusage-upper-bound` 為 90.4162%，高於五日 gate 的 90%；不可放寬 gate。壓縮後的真實 2 vCPU／8 GiB execution `twn-stock-full-v2lrv` 已在 3,843.297 秒 terminal-success，保守峰值 5,787,566,080／8,328,122,368 bytes（69.4942%）、swap 0，輸出 1,980 檔台股／8,188 URLs，remote manifest、8358 與 28-canvas Chromium smoke 全過；這只證明修正後資源餘裕，不可回填已被修復前 attempts 汙染的 7/30 session，也不取代五個乾淨官方交易日。

ETF 頁的靜態契約包含 `/api/etf/recommendations`、單一市場級 `/api/etf/toolkit`、overview 全部／主動／被動、`flow-ranking` 的 1/5/20/60 個快照日 × 主動／被動、top holdings、daily changes，以及每個已追蹤 ETF 的一個 diff。`toolkit` 固定只增加一個 Pages asset，不得拆成每檔 ETF 或每個比較組合：`performance.items[]` 含最多五年的週末有效交易日 close／現金收益分配總報酬指數、YTD/1m/3m/6m/1y/3y/5y 報酬、年化報酬，以及 price/total-return 各自的波動與 MDD；逐檔 `freshness` 不符合 expected date 時頂層與該列都標 `stale`／`資料待補`。YTD 必須以當年首根之前一根有效 close 為基準，沒有前根就維持 unavailable。`similarity.pairs[]` 由各 ETF 最新持股權重正規化後計算 weighted overlap，另附 cosine、持股集合 Jaccard 與前五大共同持股；共同持股 `left/right_weight_pct` 也是正規化權重，原始揭露值只能放 `raw_left/right_weight_pct`。`dividend_calendar.items[]` 使用官方除息／基準／發放日與現金收益分配，`coverage_by_etf[]` 才是逐檔完整性 authority；`retirement_calculator.items[]` 提供可編輯的歷史年化報酬、近 365 日現金收益分配率與頻率，但 CAGR 至少三年且價格 current 才能自動填入，短樣本只作 reference 並保留 6% 預設。原始 K 線未調整分割，遇單日原始價格跳動超過 35% 或日曆中斷超過 14 日必須從最新界線重啟比較，不可把錯誤長期報酬刊出。只有該 ETF 在 `etf_dividend_coverage` 有 authority、同時存在於 sync state 精確 universe，且 coverage 完整包住該連續價格區間時，才能稱為 `cash_distribution_total_return`；否則是 `unadjusted_price_return`。`estimated_units_market_value_twd` 只是發行單位數乘最新收盤，不是官方 NAV/AUM。`etf_recommendations()` 以最新持股權重聚合成分股：多空觀點 35%、20 交易日動能 25%、偏多廣度 15%、分散度 15%、持股新鮮度 10%，市場顯著偏空時另減 4 分；`優先布局`／`分批觀察`／`中性配置`／`暫緩` 是相對盤面匹配層級，不是保證報酬。策略覆蓋低於 45% 或持股揭露 stale 必須顯示 `資料待補`。回傳必須保留 `theme`、`score`、`action`、`confidence`、`freshness`、coverage、加權動能、偏多權重、前十大集中度、理由、風險與前五大持股，並明示 ETF 持股增減是經理人調整，不等同投資人申購資金流。

ETF 工作台位於保留約 230px 左側導覽列的 app shell；`.etf-workbench__body` 必須在 viewport 1100px 以下收成單欄。只用舊 960px breakpoint 會讓常見 1059px Chrome 可用寬度的清單與明細兩欄超出 document，造成橫向捲動。`tests/test_etf_frontend_layout.py` 固定此契約；改欄寬、sidebar 或 breakpoint 後要以真實 Chrome 驗 `documentElement.scrollWidth === clientWidth`。

ETF 工作台的「股票反查」只讀既有 per-stock `/api/stocks/{stock_id}/analysis.etf`，不得向參考站或其他非官方網站抓資料。單股模式須明列目前持有 ETF、主動／被動類型、持有股數、權重、最新揭露日，以及 `change_shares` 所代表的「最新一期相對前一期」加減碼；多股模式則保留 1–3 檔共同持有交集，並在每檔股票旁揭露各自股數、增減與日期。`change_shares` 是 ETF 經理人持股揭露變化，不是投資人申購／贖回或已知成交成本；歷史不足時必須顯示待比較，不可當作零。

`scripts/export_static_api.py` 會在 manifest 為每個 fallback URL 保存截短的 `error`。正式 workflow 必須傳 `--min-stock-count 1800 --required-stock-id 8358`，因此殘缺股票池或再次遺失 8358 會在上傳前失敗。`validate_required_stock_assets()` 另要求 8358 的 D/W/M K 線及 `/analysis` 四個 URL 全部為 `computed`，且三個 K 線都 nonempty；required stock 不得落入市場 1% 容錯。市場規模至少 100 檔時，其他台股 `/analysis` fallback 與受空白／fallback D/W/M K 線影響的台股數，各自不得超過 `max(5, ceil(股票數 × 1%))`。海外 expected universe 必須從 `industry_chain.json` 全部上市 leaders 取得，不能反過來以 SQLite 現有 symbols 當母體；`listed_global_leader_symbols()` 統一排除 `market=TW` 重複台股與 `market=COMEX` 商品期貨。正式／全市場匯出對缺少 cache row 與空白／fallback K 線分別套用 `max(1, ceil(設定海外代號數 × 2%))`，因此 cold cache 或大範圍 partial cache 會在上傳前失敗；不足 100 檔台股的本機 fixture 只在 manifest 回報缺口，不啟用正式閘門。manifest 會另記 configured/cached/missing counts 與 gate 是否啟用。2026-07-13 曾因 `_latest_leaders()` 新增 `:market` SQL bind 卻未傳參數，造成 446 檔 analysis 被空殼 fallback 蓋過；修正 bind 後閘門又抓到 36 檔含 NULL OHLC placeholder 的個股在型態運算失敗。不可移除這些閘門或只依 workflow 綠燈判斷分析覆蓋率。

逐股靜態匯出正式預設使用 `--stock-workers 1`（參數合法範圍 1–8）。主執行緒先一次完成 `stock_segment_map`、產業傳導與海外指標 schema 準備，再以同一個序列 Session 計算每檔 D/W/M 與整合 analysis；產業環節共同的 peers、leaders、metrics、events 只在本次匯出第一次遇到該 segment 時讀取並快取。主執行緒仍按股票順序寫檔與更新 manifest，所以 URL、fallback、8358 與 1% coverage gates 不受影響。不得讓多執行緒共用同一個 Session 或直接改 `StaticApiExporter.urls`。四 worker 曾在 run `29337045034` 實測退化：1,976 檔逐股由基準 run `29327087825` 的 1,232.4 秒增至 1,663.0 秒，exporter 全程由 2,752.4 秒增至 3,228.5 秒；原因是 SQLite／Python contention 令分析 work 累計 4,756.8 秒。改回單一持久 Session 後，run `29341293828` 的逐股時間為 1,231.8 秒、exporter 全程 2,700.7 秒，較原基準持平略快且比四 worker 少 527.8 秒。故平行模式只保留作顯式實驗，不得作正式預設。manifest 的 `static_export_stock_workers`、`static_export_stock_phase_seconds` 與每 100 檔 log 是正式耗時比較依據。

## 集保與衍生商品

`load_custodian_tdcc()` 每次同步 TDCC 官方最新完整週快照。`refresh_custodian_data()` 另外每天挑選最多 240 檔「尚不足兩期」且成交量較高的股票，用個股歷史查詢回補最近兩週；因此新資料庫會漸進取得可比較的集保戶數，不會把單一期快照誤算為 0%。

`backend/services/derivatives_loader.py` 每日同步兩個官方公開來源：

- TPEx `bond_ISSBD5_data`：掛牌轉（交）換債發行、未償餘額、發行轉換價與到期日。
- TAIFEX `SSFLists` + `DailyMarketReportFut`：股票期貨標的對照、近月結算價、成交量、未平倉與期現價差。

可轉債頁面顯示的是「發行轉換價」，不是即時修正轉換價或可轉債市價；沒有可靠官方欄位時不可推算轉換溢價。股票期貨價差以同日現貨收盤與一般盤結算價計算。

`backend/services/warrant_flow.py` 讀取 TWSE `t187ap42_L` 與 TPEx `mopsfin_t187ap42_O`，但不保存數萬筆逐權證原始列，只按「日期 × 標的股票」彙總認購／認售成交量與成交額。公開資料沒有帳戶身分，因此 UI 必須稱為「權證大額活動代理」，不可宣稱已辨識特定大戶。異常規則以近期成交額倍數和認購／認售占比判斷，第一期只建立 baseline。

`backend/services/supply_chain_intelligence.py` 與 `backend/services/price_transmission.py` 提供產業定位、上下游、海外龍頭趨勢、價格傳導與咽喉分數。資料來源與契約：

- `backend/data/industry_chain.json` v2：10 個 topics、83 個 segment、170 條明列有向 relation、明確 `pricing_power_level`、議價邏輯、瓶頸說明與海外龍頭。除既有電子／AI 鏈，包含金融、運輸、生技醫療、綠能環工、機械自動化、資訊服務與基礎材料的低信心分類入口；CPO／矽光子鏈另拆出 `iii_v_optical_epitaxy`、`optical_active_components`、`silicon_photonics_pic`、`optical_engine_packaging` 四個角色節點，並保留 `semiconductor_analysis_verification`、`silicon_photonics_test_metrology` 測試驗證節點。`semiconductor_fabless` 仍是不可掛股票的抽象總覽；不得拿它代替 ASIC、MCU、電源管理等細分類。
- `backend/data/stock_segments.json`：個股多標籤歸屬。新資料可填 `product_role`、`confidence`、`review_status`、`sources[]`；正式 curated 歸屬至少需一個 MOPS、交易所開放資料或公司公告等第一方來源。可另加 `profile{summary,products,positioning,status,reviewed_at,sources}` 與 `themes[{name,status,confidence,note,sources}]`，但必須把既有本業、已確認產品曝險與尚在驗證／放量觀察的題材分開。
- `backend/data/bottleneck_profiles.json`：高影響環節的結構瓶頸覆核檔。每筆必須完整提供供應集中度、認證／驗證摩擦、擴產時間與替代難度四項 ordinal 因子、覆核日期、信心與可點擊第一方證據；分數只使用固定級距，避免小數假精準。`load_industry_chain()` 會把它合併到 segment，API 同時回傳方法與來源。
- 舊 curated 資料沒有偽造來源，預設 `confidence=0.65`、`needs_primary_evidence`；keyword fallback 為 `0.35`、`automatic_unverified`。`audit_industry_taxonomy()` 會產生待覆核清單。
- `industry_event`：漲價、降價、缺貨、擴產、庫存與需求事件，保存方向、來源、發布日、信心與新鮮度；超過 30 日仍可顯示但標為過期。
- `backend/services/industry_sources.py`：自動化來源白名單與禁止清單。財報狗、`ic.tpex.org.tw`、AI Stock Map 禁止排程爬取；自動分類應使用 data.gov.tw、TWSE/TPEx OpenAPI、MOPS 與允許的公司公開資料。使用者明確提供的離線 SQLite／JSON 快照可經人工執行的 read-only 產生器批次刊登，但必須走下述 `external_unverified` 隔離契約；這不是授權新增網路 crawler。
- `supply_chain_snapshot()`：依個股多 segment 組裝 `views[segment_id]`、`active_path`、`map_link`、結構化 `transmission[]`。傳導沿 relation 一至兩跳運算，必須回傳 path、confidence、as_of、sources；無資料時回 `insufficient`，不可冒充中性。
- `global_indicator_kline`：海外指標的完整日 OHLCV、名稱、市場、幣別、MA20/MA60 與最新趨勢分類（`strong_up/up/neutral/down/strong_down`）。首次或現存少於 240 根的代號使用 Yahoo `range=5y` 建檔，既有代號在每次 `daily` 更新時以 `range=6mo` 重疊 upsert，`full/bootstrap` 一律抓五年。此表成交量保留來源市場原生單位，不是台股「張」，不可套用 `data_quality` 的 x1000 修復。
- `segment_metrics` / `segment_news_signal`：族群營收 YoY、台股 20 日動能、龍頭趨勢與新聞摘要；新聞事件另正規化寫入 `industry_event`。
- `segment_capital_flows()`：從最近 5 個 K 線交易日計算各 curated segment 的法人淨買金額、成交額與資金強度。有效 membership 必須是 `source=curated`、`confidence>=0.8`、`review_status` 以 `verified` 開頭且至少有一個來源 URL；AI／TPEx `external_unverified` 列即使顯示在地圖也不得進分母或分子。`institutional_daily.buy/sell` 單位是股，`kline_technical.volume` 單位是張；淨買金額為 `股數 × 收盤價`，成交額為 `張數 × 1000 × 收盤價`。首頁熱力圖的同一股票可重複出現在多個環節，畫面必須保留此限制說明。
- `segment_signal_snapshot`：每個資料日、每個 segment 一筆綜合方向、分數、信心、訊號類型與驅動因子 JSON。來源是法人資金／成交額、20 日動能、營收 YoY／加速度、海外龍頭與 30 日內事件；少於兩個有效元件只能是 `insufficient`。`warm` 也會以 `scan_news=False` 重算並落庫，避免靜態部署的訊號永遠空白；`daily/full/bootstrap` 才額外掃描允許的新聞來源。
- `bottleneck_factors`：瓶頸分數只使用供應集中度、認證／驗證摩擦、擴產時間與替代難度四個明確因子，再疊加 30 日內缺貨、漲降價、擴產、需求事件、營收加速與海外指標。`structural_score` 上限 60、`cyclical_score` 範圍 -20 到 40；沒有結構因子時回 `insufficient`，不可因自由文字備註直接加分。`price_outlook` 可為 `rising`、`easing`、`latent`、`balanced` 或 `insufficient`。`audit_industry_taxonomy().bottleneck_coverage` 會列出 eligible、calibrated、evidenced、fully evidenced 與逐環節證據缺口；新增四個 CPO 細節節點後的 2026-07-14 基準是 82 個可呈現環節（83 個 segment 扣除 1 個 abstract）、39 個有結構因子、25 個有第一方瓶頸證據、15 個四因子均有來源支持，後續只能提高覆蓋率，不可用無來源推論填滿。API 的 `evidence_coverage` 會折減信心。

排程：`refresh_stock_themes()` 會 build taxonomy、重建 `company_profile_cache` 並執行 audit。公司網址的官方清單端點是 TWSE `https://openapi.twse.com.tw/v1/opendata/t187ap03_L`、`https://openapi.twse.com.tw/v1/opendata/t187ap03_P` 與 TPEx `https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O`；接著才抓各公司官網 title／description metadata。解析器依序接受一般 description、Open Graph、Twitter card 與 JSON-LD，支援 UTF-8、Big5／CP950 並拒絕明顯亂碼；`meta_desc` 少於 24 字仍視為待補，不可因抓到整頁 body 關鍵字就永久跳過。`daily` 最多處理 400 家，先選從未嘗試者，再按最舊失敗時間輪替；`full/bootstrap` 可刷新全部公司官網，`warm` 只用既有 cache 與 curated/reference/fallback。回傳 diagnostic 的 `descriptions_filled` 與 `cached_profile_descriptions` 用來確認本輪新增與目前可用描述數。官網請求失敗不得清掉既有 title／description；完全沒有可信摘要時也必須回傳 `taxonomy_fallback`，不能讓個股介紹契約消失。Profile precedence 固定為 curated → official website → AI 離線 reference → Yahoo reference → taxonomy fallback；curated／official 勝出時，AI 內容只能放在 `external_reference_summary`、`external_reference_notice`、`external_reference_snapshot`、`external_reference_classifications` 等分離欄位，TPEx 階層只放 `tpex_reference_classifications` 與其 total/more count。這些 reference 欄位會進既有 market map 與 per-stock `/analysis`，不新增靜態 URL 或資產。`daily/full/bootstrap` 另跑海外指標、segment metrics 與事件更新。平日 17:10 及週六 09:30 都會輸出 audit，外部來源失敗保留既有快照。靜態匯出只有 `/api/market/supply-chain-map` 與 `/api/market/stock-index` 兩個市場地圖／搜尋資產；每檔台股 `/analysis` 內嵌個股 supply chain、profile 與 themes，不建立每題材／每關係檔案。海外上市領先股（排除 `market=TW` 重複代號及 `COMEX` 期貨）各匯出 D/W/M 三個 `/api/stocks/{symbol}/kline` 檔，不匯出籌碼、ETF 或 `/analysis`，仍須連同台股四檔／股守住 Pages 20,000 檔上限。

前端首頁直接讀 `/api/market/supply-chain-map` 顯示五日法人資金／20 日動能熱力圖，並與 `/api/dashboard` 組合今日訊號；不要另建首頁專用快取。`/industry-map` 桌面使用 Vue Flow + Dagre，節點是可操作的細分 segment，不是公司或抽象總覽，並可切換供應鏈／資金熱度；右側顯示公司 profile、題材成熟度、來源、瓶頸分數、四項結構因子與價格展望。手機不掛載 Vue Flow，改用上中下游清單，避免隱藏畫布仍初始化造成警告。K 線、關鍵分點、自選股、估值與 ETF 個股查詢共用 `StockSearch.vue`，實際 API 與 route 一律仍傳股票代號。

分類覆核範例：`3163` 波若威主分類為 `fiber_optic_components`，不是 `networking_ic`；`3558` 神準為 `networking_equipment`；`8086` 宏捷科為 `compound_semiconductor_foundry`；`3228` 金麗科為 `mcu_embedded_ic`，不可掛在抽象 `semiconductor_fabless`；`6217` 中探針是 `connector`，不是 PCB；`8210` 勤誠與 `2059` 川湖是 `server_chassis`；`3044` 健鼎是 `pcb`／`hdi_pcb`，不是 EMI 遮蔽；`2397` 友通是 `industrial_pc`；`2413` 環科是 `inductor`／`power_supply`；`6139` 亞翔是 `cleanroom_facility_engineering`；`6277` 宏正是 `kvm_datacenter_management`。`6830` 汎銓、`3289` 宜特、`3587` 閎康主分類為半導體分析驗證；汎銓與宜特另有矽光子/CPO 檢量測曝險，`6223` 旺矽與 `6515` 穎崴也有第一方 CPO 測試證據。`2360` 致茂以公司產品／新聞證據歸入 `semiconductor_equipment` 與 `silicon_photonics_test_metrology`；`3711` 日月光投控以官方矽光子、光學實驗室與 CPO 封裝資料歸入 `semiconductor_osat`、`cpo_optical` 與 `silicon_photonics_test_metrology`。CPO 細鏈另以第一方資料修正 12 檔：`3081` III-V 磊晶、`3234` 光主動元件／光模組／耦光、`3265` OSAT／矽光子封裝、`3450` OSAT／光模組／光引擎、`4971` III-V 磊晶、`4977` 光收發模組、`4991` 化合物代工／光主動元件、`6257` OSAT／矽光測試（明確不是光收發模組）、`6442` 光纖元件／光主動元件／CPO、`6451` 光模組／光引擎、`6588` 光學濾光片／CPO 研發、`6715` 連接器／AOC。`3363` 上詮的 CPO/FAU 為 `qualification_and_ramp_watch`，`3587` 沒有一手 CPO 證據所以不可硬掛。`3481` 群創保留 `display_panel` 主分類，FOPLP／先進封裝與 TGV 玻璃基板為次分類，TGV 也標記 `qualification_and_ramp_watch`；這些未實現題材可作機會觀察，但不可直接寫成已貢獻主要營收。櫃買產業價值鏈網頁不得加到排程抓取。自動二次分類只能讀可用的 `meta_desc`，並要求既有規則中的 silicon photonics、optical transceiver／communication、fiber optic、400G／800G 或等價中文詞；CPO、PIC、optical engine 等 verified 曝險仍須 curated 第一方證據。泛稱 `optical` 或整頁導覽文字不足以把公司掛入光通訊鏈。

2026-07-14 起，使用者明確授權將其提供的 AI Stock Map 與 TPEx 產業離線快照大量刊登為「外部參考，未逐檔覆核」。這只放寬畫面 coverage，不放寬 verified／curated 證據門檻。AI reference 產業候選固定 `source=aistockmap_reference`、`review_status=external_unverified`、`confidence<=0.55`、`sources_json=[]`、`is_primary=0`；它永遠不是 core primary。`build_stock_segment_map()` 必須先保留 curated／既有 keyword taxonomy primary，再只為完全沒有 curated rows 的股票附加 AI candidate；curated 與 AI core rows 的股票集合不得重疊。Curated 股票的 AI 標籤仍可在 company profile 的 `external_reference_classifications` 顯示，不可複製進 core `stock_segment_map`。`sync_precise_group_from_primary()` 必須排除 `aistockmap_reference`，AI 不得改寫 `stock_theme_cache.precise_group`，因為該欄位會進估值同業選擇與篩選族群。

Per-stock supply chain 只把非 display-only membership 當 formal segment。沒有正式 primary 時，active primary 必須是 `unknown`／原 taxonomy fallback，不得按 AI candidate 排序挑一個替代。AI candidate view 可供使用者切換查看位置，但固定 `reference_only=true`、`signal_eligible=false`，且 `metrics={}`、`events=[]`、`global_leaders=[]`；`transmission_for_stock()` 與 chokepoint 必須先剔除所有 display-only candidates。TPEx reference 只保留原始產業階層標籤，不直接寫入正式 segment membership。兩者都不得進 `themes_json`、策略題材加分、歷史標籤／回測、估值、segment 資金流、`segment_signal_snapshot`、瓶頸評分或 evidence coverage。要升格為 curated，仍必須逐檔取得第一方來源並寫入 `stock_segments.json`；例如既有矽晶圓、玻纖布、導線架、載板與上述 CPO 修正仍維持 verified 路徑。`5483` 中美晶的 `holding_exposure_only`、`confidence=0.78` 集團持股曝險同樣不可納入資金流或綜合訊號。

版控快照由兩個人工產生器建立，原始使用者 DB 不提交 repo：

- `scripts/build_aistockmap_reference.py --source-db <aistockmap.db> --structures <aistockmap_structures.json> --output backend/data/aistockmap_reference.json`：以 SQLite `mode=ro` + `PRAGMA query_only=ON` 讀取，映射到本專案既有 taxonomy。當前 snapshot（2026-07-12）包含 89 topics、733 檔、1,067 memberships 與 638 段可顯示摘要；每段先移除 HTML／URL／控制字元與亂碼，再整句排除目標價、買賣建議、EPS、營收／獲利、預估、年份／季度、比率等時效性財務內容，剩餘少於 24 字就不刊登。`4953`、`7823`、`8472` 因現行股票名稱與快照不一致而預先隔離；runtime 還會再以官方主檔名稱比對，名稱衝突不得顯示或映射。
- `scripts/build_tpex_industry_reference.py --source-db <tpex_industry.db> --output backend/data/tpex_industry_reference.json`：同樣只讀，保留 410 個使用到的產業階層、1,745 檔與 5,071 個分類 membership。Runtime 名稱不符時也隔離，每檔畫面最多列 12 個最深階層並回傳 `more_count`。

2026-07-14 production diagnostic 基準為：AI profile 627 檔、AI 分類 715 檔、TPEx 分類 1,726 檔、兩者聯集 1,801 檔；產業圖 mapped 1,332 檔，其中 AI core candidates 為 393 檔／576 rows。這些 coverage 數字可隨股票主檔與清洗器演進，但兩個 hard invariant 不可漂移：AI `is_primary` 必須為 0，且 curated 與 AI core stock overlap 必須為 0。若 invariant 不符，部署資料有污染風險，不應以較高 mapped coverage 當成功。

舊的 `scripts/audit_offline_industry_candidates.py` 仍可產生純候選稽核檔，但不是刊登 reference snapshot 的入口。禁止把上述產生器放進每日 workflow，禁止對 AI Stock Map、`ic.tpex.org.tw` 或財報狗新增自動網路請求，也禁止把 AI 原始投資預估或未清洗文案直接複製回 curated profile／theme。重新產生快照時要保留來源 SHA-256、名稱 gate、句子清洗與 signal isolation 測試；資料疑似過期時可隱藏 reference，不可讓它覆蓋 curated／official 內容。

## 主題標籤

主題標籤由 `backend/services/stock_theme.py` 維護：

- `rebuild_stock_theme_cache()`：用股票主檔與規則建立初始精細族群與 hot tags。
- `secondary_refine_theme_cache()`：結合公司描述、外部分類與規則，把 `*-其他` 再細分。
- `rebuild_company_profile_cache()`：為每檔股票輸出固定 profile/theme 契約；hot tag 只能標成 `market_narrative_watch`，技術突破／爆量等暫態訊號不當公司題材。
- `ai_label_remaining_others()`：有 Gemini/OpenAI key 時才可選擇使用，不是正式部署必要條件。

正式 pipeline 會先跑 deterministic rebuild/refine，再匯出估值表。熱門題材可放在：

- `_TAG_KEYWORDS`：通用關鍵字，例如 HBM、CoWoS、矽光、矽電容。
- `_HOT_TOPIC_OVERRIDES`：高確定個股題材，例如 `6531` 愛普的記憶體設計與矽電容。
- `backend/data/stock_themes.json`：可維護的大量靜態映射。可比族群應優先寫入 `backend/data/stock_segments.json`（多標籤）與 `industry_chain.json`（segment 定義），例如 `2327` 國巨可同時標 MLCC + 晶片電阻。

## 關鍵分點與建倉訊號

`refresh_mainforce()` 每日平行更新所有四碼股票的永豐主力分點，再分批補足歷史。相關環境變數：

- `DATA_REFRESH_MAINFORCE_LIMIT`：每日分點股票池，正式預設 `0`（所有四碼股）。
- `DATA_REFRESH_MAINFORCE_MIN_VOLUME`：每日股票池最低成交量，正式預設 `0`（不因量能排除）。
- `DATA_REFRESH_MAINFORCE_HISTORY_DAYS`：回補區間的交易日目標，預設 `60`。
- `DATA_REFRESH_MAINFORCE_MIN_HISTORY_DAYS`：個股達到這個有效覆蓋日數前會繼續排入回補，預設 `60`。
- `DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT`：應用程式本機預設 `24`；正式 Pages deploy 明確覆寫為 `0`，所以 `daily/full/bootstrap` 的發布 critical path 都不做歷史分點補抓。獨立 `backfill-mainforce` workflow 平日 22:20 的 CLI batch 是 `60`，週日 02:20 是 `240`，手動 dispatch 可覆寫。

免費來源是永豐金證券公開的最新頁 `zco_{stock_id}.djhtm` 與指定日 `zco.djhtm?a={stock_id}&e=YYYY-MM-DD&f=YYYY-MM-DD`。它是第三方公開買超／賣超券商排行，不是 TWSE／TPEx 官方免費全量分點 feed，也沒有 API SLA；HTML 變更、排行不含全部分點或歷史頁缺資料都要明示 coverage。TPEx 人工券商 CSV 只作備援與交叉檢查，不得自動繞過人機驗證。前端關鍵分點頁只把有覆蓋的結果當成訊號，並標示隔日沖與歷史不足；不能把沒有分點歷史誤讀成分點為中性。

歷史頁回應但沒有排行表時，回填器要以 `upstream_history_unavailable` 記錄可見的 source gap，不得寫入零值或把它算成已覆蓋；解析退化、網路／資料庫異常等其他 error 則必須讓獨立 writer 失敗，交給 dispatcher 有界重試。批次仍是漸進式；上游永久無該日排行時保留 unknown，不可為了「60 日滿覆蓋」而猜造資料。

回補達標日數是 `min(60, 該股在回補日曆視窗內的有效 K 線交易日數)`。近期上市股沒有不存在的上市前歷史；若已覆蓋全部有效交易日就視為暫時完成，避免每輪重選並排擠其他股票。

上市法人來自 TWSE，**上櫃法人必須同時由 TPEx `dailyTrade?type=Daily&sect=EW` 載入**。`public_data_loader._fetch_tpex_institutional()` 會拆成外資、投信、自營自行買賣與自營避險四列。若金居等上櫃股沒有法人，先檢查此 endpoint，不要只查 TWSE。

分點分類與分數的限制：

- 摩根大通、摩根士丹利、美林、瑞銀、花旗、野村、高盛等只標為「外資券商通道」，不等同外資帳戶本人。
- `events < 8` 不可列為關鍵；分數用 `events / 12` 收縮，UI 同時顯示 confidence。
- API 回傳 `recent_5d_net`、`recent_20d_net`、`latest_activity_date`、`latest_net`，並另列 `recent_buying` / `recent_selling`，讓賣方不會因累積淨賣而被整列排除。
- 每個前 20 名分點另附最多 60 筆 `history[{date,buy,sell,net}]`。靜態匯出直接放在既有 `/api/stocks/{stock_id}/analysis`，不要建立「每檔股票 × 每個分點」的新檔案，否則會超過 Pages 20,000 asset 限制。
- `recent_battle` 使用最近 5 個實際交易日，不用日曆日近似。單方強度為「50% 淨額占全股五日量能 + 35% 關鍵度×樣本信心 + 15% 主導分點集中度」，最後乘以五日分點資料覆蓋率；覆蓋少於 3 日必須回傳 `winner=insufficient`。
- `/chart?stock_id=...&branch_id=...` 會把該分點的日別淨買賣疊在日 K；型態 markers 與分點 markers 必須分開保存再合併，清除型態時不可連分點標記一起清掉。
- 投信作帳與疑似認賠壓力由 `institutional_behavior.py` 判斷，條件、成本估法和季底窗口都要保留在 payload，不能只輸出一句沒有依據的 AI 文案。

ETF 持倉由 `stock_etf_exposure()` 加入個股 `/analysis` payload，包含持有 ETF、權重、最近增減與合計方向。只有一期快照時必須回傳 `insufficient_history`，不得把整個持倉誤算成當日買超。

ETF 獨立排程使用 `scripts/refresh_etf_stage.py`：每次先同步 TWSE 清單，再抓全部國內主動式及規模前 30 的國內被動式 ETF；只有 cache 少於兩個快照日時才匯入公開 GitHub 主動式歷史。持股完成後，`refresh_etf_price_history()` 用 TWSE `STOCK_DAY` 補非四碼主動 ETF（cold cache 從上市日、最多五年；既有 cache 重疊 65 日；不足的被動 ETF 只先補 400 日），成交股數仍換算成張並只保存完整正 OHLCV；fetch 有寫入不代表成功，必須另通過 exact target date/90% universe gate。`load_etf_dividend_calendar()` 一次抓取 ETF e添富年度清單並只保存追蹤 universe，寫入 `etf_dividend_calendar`、逐檔 `etf_dividend_coverage` 與 `etf_dividend_sync_state`；不得改抓 xiaoyu、CMoney 或用 ETF 名稱推估配息日，也不得用全域 coverage 讓未包含在本次 universe 的新 ETF 自動變成 covered。`load_etf_holdings()` 收到顯式 `etf_ids` 後不得再次依 active flag 縮小清單。驗證以本輪 requested/loaded、三日內揭露率與 active/passive 分布為準；MoneyDJ 某檔延遲應標成近期或 stale 並降分，不可把舊日期覆寫成 target。完整 `daily` 也使用同一個 active + passive 30 universe，並由 production exporter 對 price/dividend 證據再 fail closed，避免 17:10 又把 ETF 範圍退回只有主動式或發布舊價。

2026-09-22 官方 ETF 配息來源故障排查：GitHub-hosted runner 對 `wwwc.twse.com.tw` 可能回 `RemoteDisconnected`，使刷新報告顯示 `ETF dividend coverage gate failed: 0/52`，即使股價與持股已成功。配息抓取最多四次，依序嘗試證交所 `wwwc.twse.com.tw` 與 `www.twse.com.tw` 上完全相同的機構投資人配息清單，成功報告及逐檔 authority 要記錄實際網域。兩個網域都失敗、版型不可解析，或來源筆數／ETF 數／既有資料保留率不足時，仍保留舊快取並讓正式匯出失敗；不得以舊快取冒充本次新鮮成功。官方頁面兩個網域都經實際 HTTP 200 與同一 parser 驗證為 1,309 筆、117 檔（2021–2027 查詢窗）；部署仍須在 runner 上重新證明完整 gate。

## 技術型態母快取

正式站沒有動態 FastAPI，所以 `/api/screen/pattern-rankings` 採一次全市場運算、資料庫保存、瀏覽器即時篩選：

1. `pattern_ranker.py` 以最新 K 線建立 `min_volume=0` 的每型態前 200 名母排行。
2. `scripts/export_static_api.py` 只匯出 canonical URL：`top_n=200&force=false&min_volume=0`。
3. `PatternRankings.vue` 依成交量、週期、方向在本機即時過濾並重新排名前 20。

不要再為 `min_volume=500/1000` 各建一個 URL；任意門檻都應讀同一包母排行。若前端要顯示超過前 20，需同步提高母排行與靜態檔大小並重新驗證 Pages 資產限制。

`backend/services/entry_signal.py` 是自選股快速建倉的統一模型，輸入包含：前瞻估值、MA20/乖離、成交量、近 8 日法人、ETF 持有數、關鍵分點與分點覆蓋。輸出包含可解釋分數、分批掛價、風險停損、理由與風險旗標。靜態站匯出 `/api/market/entry-signals?limit=5000`，自選股清單則只儲存在使用者瀏覽器 localStorage；這是完全免費靜態架構下的預期行為。

## 策略實驗室與回測快照

`backend/services/strategy_lab.py` 建立量價突破、布林窄帶、月線拉回、地板反轉、高檔轉弱、報酬持續性動能、signed-volume 延續，以及上升趨勢短線超跌與年度高點附近趨勢九個家族，保留公開規則基線、預先定義的條件過濾與出場版本。Model v9 新增兩個假說的 base/strict 版本、獨立的樣本外成本壓力與年度穩定度診斷；這不是獲利保證。新家族收盤後訊號只給 `wait_entry_open`，不能拿未知的隔日開盤價造 entry/stop/target。20 日時間出場＋災難停損版本沒有固定停利或移動停利，既有多方版本仍用 bracket＋達 5% 浮盈後的 7% peak trailing。高檔轉弱避跌版本明確使用 `avoidance_horizon`：只衡量固定觀察期避跌效益，不模擬放空或輸出 trailing policy。完整方法、成本與欄位契約見 `docs/strategy-backtest.md`。

v9 同時保留突破、持續性動能與 signed-volume 的 exact `next_session_stop_limit` 右側版本；trigger、0.5 ATR／2.5% chase cap、未觸發／跳空超價不成交與成交同日停損都在回測與今日計畫共用，不能只改 UI 產生追價推薦。

規則參考只取自 payload `sources` 所列公開文章，交易成本則以 TWSE 與財政部官方頁為準；這些網頁不是每日自動抓取的市場資料來源。匯出階段會在 valuation/review queue 之後先建立 `/api/market/strategy-lab`，再把 `stock_decisions` 傳給 entry signals 與逐股 analysis，順序不可顛倒。

- 訊號在 `t` 日收盤後成立；一般版本只能用 `t+1` 開盤成交，右側版本只能按 `t+1` stop-limit trigger/cap 模型成交；不可退回同日收盤回測。
- 多單扣買賣各 0.1425% 手續費、賣出 0.3% 證交稅及每邊 10 bps 滑價；同根 K 棒停利停損採停損先發生。
- 指標同時呈現 Wilson 95% 勝率區間、扣成本平均／中位報酬、Profit Factor、MDD、MFE/MAE、逐年、景氣 regime 與 expanding-window 下一年樣本外結果；family payload 另列只由每折實際選中版本組成的 1／3／5／10／20 日 OOS 診斷，不能混入未選版本。每個測試年只能使用 1 月 1 日前已出場的交易選版本，跨年未完成交易不可洩漏到訓練集。
- 多年結果只代表可由 K 線重建的技術基線。`daily_chip` 目標 60 個交易日、法人與 TDCC 的實際覆蓋另列，缺資料是 unknown，絕不能用零或法人代理冒充分點歷史。
- 研究特徵會在「相鄰 K 棒日曆間隔超過 14 日」或「未調整單日絕對報酬超過 35%」處切段，切段前後的報酬、rolling 指標、訊號、回測標籤與市場 breadth 不得串接；界線後不足 20 根或最新有效 K 棒落後 `as_of` 超過 7 日時，該股 `research_quality.status=quarantined`。原始 D/W/M 圖仍顯示資料庫真實 OHLCV，不能為了回測而改寫、平滑或刪除圖表 K 棒。
- 每檔 `stock_decisions` 都有 `market_view` 偏多／偏空相容方向及 `bias_band`。方向加入 point-in-time 的 126 日橫截面相對強弱；當日籌碼以固定 10% current-context overlay 納入並重新揭露 coverage，產業、估值缺少時仍從分母移除。偏多相容門檻只是分數 >0，UI 必須同時顯示市場廣度／中位報酬與弱方向區間，不能把弱市中偏多數量少誤稱為嚴格閾值。有來源的未實現題材保留為最多 10% opportunity tilt，但不能繞過 evidence/chip/integrated veto。
- 被研究品質隔離的股票仍維持偏多／偏空畫面契約，但只能是低信心觀察：不使用異常技術分量、不套題材 opportunity tilt，不得輸出 entry／stop／target，且 UI 必須顯示 `research_quality` 原因。正式寬版匯出若發現隔離決策仍帶有效進出價或高信心，必須直接擋下，不能以全市場 1% fallback 容錯放行。
- 一般多方技術訊號仍需近 5 日分點淨買、TDCC 小額戶數下降、TDCC 總戶數下降三項全過。exact 右側版本可有 `conditional_pass` 小倉：分點必須淨買，兩個 TDCC 至少一項集中，籌碼部位倍率固定 0.5；三項全過才是 1.0。它只調小部位，不能繞過 exact 固定規則時間切分、current-regime、價格 cap 或 exit veto。
- 近 5 日分點淨賣達最新成交量 1% 且近 2 日投信淨賣達同期成交量 0.2% 才是 material exit veto；只看負號不再足夠。觸發時 canonical strategy JSON 與 entry signals 都要清空進場／停損並改為避開／減碼。投信持股 >15% 因缺少可稽核長期持股比例 authority，必須維持 unavailable，不能從買賣超反推。
- 今日訊號使用最近 walk-forward fold 選出的 variant，不是固定 optimized variant。只有樣本外至少 30 筆、扣成本淨期望 >0 且 PF>1 才可執行；若沒有任何虧損交易，PF 以 null 表示無限大，只有 `win_rate_pct=100` 且其餘門檻都通過時才視為通過 PF 分支。否則 `wait_backtest_evidence`，不得輸出進場／停損／目標。這個 evidence veto 優先於建倉分數與近期籌碼通過。
- 右側 variant 不得借用 family OOS：其固定規則需排除第一個可用曆年後獨立通過 n≥30／淨期望>0／PF>1，且當前 regime 需 n≥100 並通過同一方向門檻。只有 `current_signals.right_side` 的 exact evidence、regime、價格、籌碼、exit 全過才能進 `right_side_candidates` actionable/conditional；recommendation score 是條件完成度，不是上漲機率。
- 唯一的逆風例外是 `experimental_pilot`：fixed-rule 時間切分通過、當前 bear regime 是唯一失敗、其餘條件分數 85、精確資料日、三項籌碼全過、material-exit inputs 完整且未觸發時，才保留 stop-limit 小倉。當前 regime 仍須 `n>=100`、平均報酬 `>-0.50%`、`PF>=0.90`，最近 12 個月亦須 `n>=100`、平均報酬 `>0`、`PF>1`；effective max 必須 <=0.5% 投組、initial <=0.25%，status／risk class／負 regime metric 都要輸出，發布 validator 驗證部位乘法與上限，不能把它算進一般 actionable count。
- exact 右側歷史 mask 與今日計畫必須共用 `technical_market_view_score>=20`、趨勢／相對強弱／位置／量價門檻；未成交或跳空超價的 stop-limit 訊號不啟動 cooldown。同一根日 K 觸發後又碰停損時，以成交後停損的保守敏感度計入並輸出 ambiguity count，不能假設盤中順序有利。
- `strategy_lab_snapshot` 以 `as_of`、`MODEL_VERSION` 與 K 線／分點／法人／TDCC `source_watermark` cache；watermark 包含列數、日期、rowid 及數值／加權總和，原列覆寫也會失效。靜態 exporter 在 refresh 後必須再以 `force=True` 重建一次，不可為省數分鐘移除。
- canonical API／static URL 是 `/api/market/strategy-lab`。`stock_decisions` 每檔一筆，嵌入 entry signals 與既有 per-stock analysis；`current_signals` 只列當日有效觸發。
- 發布閘門要求九個指定 family ID 全數存在，且大型市場至少四個 ready variants、四個各自具有至少 30 筆樣本的不同家族，以及至少一個通過 n≥30、扣成本淨期望 >0、PF>1 的多方家族。`stock_decisions` 缺口與無效 `market_view` 缺口各自不得超過 `max(5, ceil(股票數 × 1%))`；重複／insufficient 家族不可湊數。2026-07-13 正式 cache 唯讀驗證有三個多方家族通過後，`strategy_lab_actionable_long_family_count` 才從 manifest 監控值升為硬閘門；未來退回零會阻止部署，不可用降低 evidence 門檻修復。
- `strategy_lab_family_ids` 在 full manifest 內保存排序後的九個精確 ID，後續 ETF／K 線增量 patch 必須保留它；Oracle v9 新候選部署同時比對 manifest、model version 與 `/api/market/strategy-lab` 實際資產，五日驗收則檢查 full run 複製的品質證據。`strategy_lab_family_count` 仍是樣本數達標的 ready 家族數，不是總家族數；Oracle 原有 ready≥7 閘門保持不變，不能因新增兩個研究假說而降低。精確 v7/v8 舊站只能在 exact-hash rollback、已封存／generation/hash-pinned 來源還原，或首個 v9 full 成功前的增量 K 線／ETF 過渡期沿用；過渡要求缺少 v9 ID 欄位、原始 v7/v8 model version 及精確七家族資產，不能把任意舊／壞資料偽裝成相容。新 full 與五日驗收都不可沿用舊七家族。
- v8/v9 右側候選仍逐筆 fail closed 驗證 scope、exact/current-regime criteria、entry/cap/stop、籌碼狀態、exit veto 與 summary count；不可因 model version 升級而跳過 canonical 驗證。
- 策略變更合併前由 `.github/workflows/validate-strategy-research.yml` 對最新正式 cache 做唯讀全市場重算。workflow 先查 repository default branch 最新 `static-market-db-` exact key，再只用 `actions/cache/restore` 還原，避免誤讀 feature-branch cache；把 DB／WAL／SHM 複製到暫存目錄後執行 `scripts/export_strategy_research.py --min-stock-count 1800`。腳本以 SQLite `mode=ro`＋`query_only` 呼叫 `build_strategy_lab_payload()`，不讀／寫 `strategy_lab_snapshot`，並沿用正式 exporter 的 `validate_strategy_lab_payload()`。輸出 14 日 compact/full JSON artifact；不得加入 `static-market-db-`／SQLite cache save、Cloudflare／市場資料 secrets、Wrangler、外部刷新或 `market-database-writer` concurrency，Python dependency cache 不在此限。失敗時先下載 artifact 比 family evidence、decision／market-view coverage 與 database `unchanged`，不要把這個研究 workflow 改成部署流程。

公開文章只是可重現條件的研究參考。本系統是獨立實作，不得宣稱「權證小哥授權」或沿用文章案例的勝率；正式數字只能來自本機／Actions 回測。

## 常用本機指令

```bash
# 後端編譯檢查
SCHEDULER_ENABLED=false ./venv/bin/python -m compileall backend scripts

# 資料品質回歸測試
SCHEDULER_ENABLED=false ./venv/bin/python -m unittest discover -s tests -v

# 靜態匯出，不抓外部資料
SCHEDULER_ENABLED=false ./venv/bin/python scripts/export_static_api.py --refresh-mode none --out frontend/public/static-api --min-stock-count 1800 --required-stock-id 8358 --stock-workers 1

# 完整歷史遷移稽核；來源／候選 site 可指向 dist 或 static-api 目錄
./venv/bin/python scripts/ops/audit_full_history_migration.py \
  --source-db /path/to/source.db --candidate-db /path/to/candidate.db \
  --source-site /path/to/source-site --candidate-site /path/to/candidate-site \
  --source-archive-metadata /path/to/source-archive.json \
  --authority-pointer /path/to/current.json --authority-pointer-generation 123456 \
  --out full-history-migration.json
# 此本機命令只供診斷；正式證據須由 gcp_cutover.py 在 writer lease 內
# 對最新 pointer 重做並提交至 full-history-v2。

# 前端正式靜態 build
cd frontend
npm test
VITE_STATIC_API=true npm run build

# 手動補一批分點歷史（平日與週日排程會自動輪替）
cd ..
SCHEDULER_ENABLED=false ./venv/bin/python scripts/backfill_mainforce.py --limit 240 --history-days 60 --min-days 60

# 漸進補十年 K 線（平日與週六排程；匿名 FinMind 額度下每批不要超過 240）
SCHEDULER_ENABLED=false ./venv/bin/python scripts/backfill_kline_history.py --limit 240 --target-bars 2520 --years 10
```

本機動態後端：

```bash
SCHEDULER_ENABLED=false ./venv/bin/uvicorn backend.main:app --host 0.0.0.0 --port 8000 --loop asyncio
```

## 排錯

| 現象 | 優先檢查 |
| --- | --- |
| 估值表股票很多但估值帶都是未知 | `quarterly_eps` 是否有資料、`kline_technical` 是否有 20+ 個有效 PE 月、`monthly_pe` 是否已重建 |
| 麗臺等顯示 0–0 邊界 | 確認前端先排除 null 再轉 `Number`；後端 `price_b1..b5` 不可用 0 代表缺值 |
| 虧損股仍顯示 PE | 查 `band_metric`、股本與 TTM 營收；`ok_peer_ps` 的 `pe_q1..pe_q5` 必須為 null |
| 台積電未採次年度共識 | 查三筆核准來源是否在 180 日內、機構是否去重、目標年度是否為次年；再看 `/api/valuation/review-queue` |
| EPS 精選太少 | 正式 workflow 是否跑到 `valuation_inputs.eps`，或永豐 DJ EPS 來源是否回空 |
| 主題仍是粗分類 | `stock_theme_cache` 是否已 rebuild/refine，必要時補 `_TAG_KEYWORDS` 或 `_HOT_TOPIC_OVERRIDES` |
| 個股頁有產業但公司介紹仍是分類暫補 | 查 `company_profile_cache.source_status`、`stock_profile` 的官方網址及 `stock_profile_web.meta_desc`；`daily` 每次只補 400 家，需等待輪替或以 `full` 完整刷新。若 AI reference 應存在，再查現行名稱是否通過 gate、摘要是否全被動態財務句清洗，以及 `external_reference_notice`；不要移除「未逐檔覆核」標示或把 reference 塞入 themes |
| 靜態頁 GET 404 | `scripts/export_static_api.py` 是否有匯出前端實際呼叫的 URL slug |
| 個股 K 線存在但估值／籌碼／供應鏈全空 | 查 `_manifest.json` 對應 `/api/stocks/{id}/analysis` 是否為 `source=fallback` 及其 `error`；正式發布閘門應阻止 fallback 超過 1% |
| Oracle timer 有執行但 authority 未前進 | 查 `journalctl -u 'twn-stock@<stage>.service'`、`/srv/twn-stock/runs/<run-id>/result.json` 與 `state/ops.db`；`status=failed` 的 candidate 不可手動改 symlink。若 DB promoted 但 site 未 promoted，優先查 Wrangler 與線上 8358 smoke，資料不需回退 |
| Oracle service 在執行 refresh 前就失敗 | 先跑 `mountpoint /srv/twn-stock`、確認 `.twn-stock-data-volume` 與 `df -h`；不可移除 mount/sentinel/8 GiB gate 讓程序退回 boot disk |
| Oracle upload 成功後立即 rollback | 查 candidate/remote manifest SHA-256、stage target、`cloudflare-deploy.log`、`cloudflare-rollback.log` 與 `browser_smoke`；mutable preview alias 仍舊或 incremental source 類型錯誤都不應被當成本輪成功 |
| Cloud Run Wrangler 回報 `/app/.wrangler/tmp` 權限錯誤 | `/app` 是唯讀映像；Pages 部署必須從該次執行的可寫 `runs/<run-id>` 目錄啟動，且不得把 `.wrangler` 放進候選 `dist`。失敗的 candidate 不可提交 GCS current pointer，修正映像後重跑該 stage。 |
| Pages 第一次建立 preview alias 後短暫 HTTP 522 | Cloudflare 邊緣可能在部署完成後約 1–2 分鐘才可從 Cloud Run 區域讀取；HTTP／manifest smoke 最多等 3 分鐘（18 次、每次 10 秒），仍失敗就 rollback 並禁止 GCS current pointer 前進。不可因本機瀏覽器已可開啟就略過遠端 smoke。 |
| Cloud Run `full` 在 `export_static_api.py` 以 `-9` 結束 | 先確認 execution 未逾時、GCS pointer 未前進，再查 `run.googleapis.com/container/memory/utilizations` 與結尾 logs。正式 GCP full limit 是 2 vCPU／8 GiB，acceptance 也必須按 8 GiB 核對；不可把失敗候選手動寫入 current，或只重跑 Pages deploy。 |
| GCP 次晨 backup 全部驗證成功，但 02:15 acceptance 報 `backup site hash differs from the final validated site lineage` | 先按完成時間比較該 session 所有 clean site-writing runs。ETF 通常是最後一個 publisher，但 ETF 後若另有 corrective `full`，acceptance 必須以較晚 full 的 manifest 與完成時間綁定 backup；不可永遠固定拿 ETF hash 比對，也不可改寫既有 backup／attempt evidence 或手動替代自動 acceptance。 |
| Cloud Scheduler 的 OIDC `POST /dispatch` 回 500、服務說 environment incomplete | Cloud Run 不保證自動注入 project id；dispatcher service 的 Terraform 必須顯式設定 `GOOGLE_CLOUD_PROJECT=var.project_id`，另保留 bucket／region／job prefix。先 pause scheduler，修正並 apply 後手動 `gcloud scheduler jobs run`，只有 HTTP 2xx、dispatcher 回 idle/dispatched 且 scheduler status 清空才 resume；不可把 endpoint 改成匿名。 |
| dispatcher 已啟動 writer，但後續每五分鐘回 500，log 顯示 `run.operations.get denied` | Job-level `roles/run.invoker` 只能啟動 job；LRO 是 regional project resource。保留 Terraform 的最小 custom role `twnStockDispatcherOperationViewer`（僅 `run.operations.get`）及 dispatcher binding，讓既有 marker 能協調到 terminal-success。補權限後先手動 dispatch 驗 2xx，再確認下一個 Cloud Scheduler 自動 tick 的 `status` 清空；不要重送仍在執行的 writer。 |
| Oracle ETF 顯示 `cacheable_partial` | 確認 `safe_partial_persist=true`、`target_rows_committed>0`、持股與配息 gate 均正常；這輪 DB 可前進但 site 必須不變，等待 22:40 重試。其他 failure 一律應為 `reject` |
| Oracle backup 建立後仍失敗 | 查 `journalctl -u twn-stock-backup.service` 與 `/srv/twn-stock/state/last-backup-verify.json`；SHA、zstd/tar 隔離解壓、DB quick-check 或完整 site asset contract 任一失敗都必須刪除本輪備份且不傳 R2，不可跳過 restore drill |
| OCI cache mirror 權限或 SQLite WAL 失敗 | Runner 必須是 `twnrunner`，只可 sudo-as-`twnstock` 執行無參數 `/usr/local/sbin/twn-stock-mirror-authorities`；不要讓 runner 直接開 writable WAL authority，也不要把 `twnstock` 或任意 shell sudo 權限加回去 |
| OCI 主機可 outbound 但無法 SSH | 這是預期的 no-public-ingress 設計；從 OCI Bastion 建 managed SSH 到 instance private IP，並確認 security list 只允許 VCN CIDR TCP/22。不要臨時開 `0.0.0.0/0:22` |
| OCI bootstrap 找不到 cache | 確認 runner 有 `oci-bootstrap` label、workflow 在 default branch、cache prefix 仍為 `static-market-db-`／`static-pages-dist-`。若已保存 cache-stager bundle，依 `docs/deployment.md` 以固定 owner/mode 放到 `/srv/twn-stock/bootstrap-transfer/current` 並選 `authority_source=preloaded-bundle`；hash、zstd、tar 或 production provenance 任一不符都應 fail。不可用空 DB 啟用 timers |
| GitHub Actions 超時 | 先確認正式 deploy 的 `DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT` 仍為 `0`，歷史分點應由 22:20／週日獨立 workflow 執行；再查 static export 每股耗時。需要補基礎資料時先跑 `refresh_mode=bootstrap`，也可暫降 `DATA_REFRESH_MAX_WORKERS` |
| 靜態輸出仍超過 15 分鐘 | 查 log 的 `[static-export] Taiwan stocks ... avg=...s/stock`、`workers=`、`analysis_cpu=` 與 manifest 的 phase seconds；確認 production 仍是 `--stock-workers 1`、每股只產 D/W/M+analysis 四檔、沒有重新加入 ETF/chip 三檔，且 `_stock_decision_rows()` 未退回逐股掃全 trades。K 線 D/W/M 必須由單次 2,880 根日線讀取衍生。四 worker 已證實會因 contention 退化；不要以增加 worker、減少資產、移除 strategy `force=True` 或放寬 freshness/coverage gates 換速度。 |
| Actions cache 接近 10GB／反覆 eviction | 確認 deploy、三個輕量 refresh、mainforce backfill 與 K-line backfill 六個 writers 都有 cache 清理，SQLite 成功後只留約 8 份，`static-pages-dist-` 只留 3 份；不要把 `gh cache delete` 權限降成只讀 |
| 14:20／16:20 排程沒有準點啟動 | GitHub schedule 不保證準點；先看 workflow 是否延後 queued。target 由台北 cutoff 與官方休市日解析，不會因跨夜才啟動就要求尚未收盤的今天；若整個 run 未出現，可手動 dispatch 相同 workflow，後續一日分點缺口會由 16:20 limited catch-up、平日 22:20 或週日輪替補齊 |
| 排程整個 run 未建立或上一輪失敗 | 查 `Guard daily market refresh schedules` 在平日 14:25／14:35 與 15:05–23:05 的 Step Summary；它每次只補派 default branch 上最早缺失的收盤 K 線、16:20 分點、17:10 deploy、22:40 ETF 或 cutoff 後的 22:20 分點歷史回補，active 前置完成後下一輪才會處理下游。23:05 補派 backfill 時必須帶 `stock_limit=60`。若 watchdog 本身也未建立，確認 Actions 已啟用、workflow 在 default branch、`actions: write` 尚在，再手動 dispatch；不可把同屬 GitHub schedule 的 watchdog 當成準點保證或 freshness gate 的替代品 |
| SQLite 已有當日 K 線但 14:30 網站仍是昨日 | 查 `Refresh post-close K-lines and institutions` 的 `market-close-kline-patch-*`、Cloudflare deploy 與 `_manifest.json.incremental_updates.kline`。`as_of` 必須等於 target、8358 D/W/M 必須齊全；若 `static-pages-dist-` cache miss，先成功跑一次完整 production deploy 建立可信基底，不可從空 dist 發布 |
| ETF 排程成功但頁面仍舊／推薦很少 | 查 `etf-refresh-*` 的 requested/loaded、`date_distribution`、active/passive counts，再查 manifest 的 `incremental_updates.etf`。至少要有 20 個推薦且 5 個被動式；來源尚未公布同日持股時允許 recent 但會降分，不能把舊揭露日偽裝成當日。若前端選 5/20/60 日出現 404，確認 exporter 仍輸出四組 flow-ranking URL |
| ETF 比較沒有績效／配息日曆／相似度 | 查 `/api/etf/toolkit.availability`、逐檔 `performance.items[].freshness`、`etf-refresh-*` 的 `price_history.freshness`／`dividend_calendar`、`etf_dividend_sync_state.tracked_etf_ids_json`、`etf_dividend_coverage`、非四碼 ETF 的 `kline_technical` 與每檔最新持股權重。價格 target 覆蓋需達 90%；新增 ETF 沒逐檔 dividend authority 時 calendar 應是 partial 且總報酬不可冒充 ready。靜態 manifest 應只有一個 `/api/etf/toolkit`，不可用 per-pair 資產補洞；官方配息或 K 線暫時失敗時應保留舊 cache 並顯示 stale/unavailable，不可抓參考站或猜收益率。尾碼 ETF 在 14:30 仍舊時先注意 fast market-close patch 尚未涵蓋它，現行最早的正式刷新是 17:10。 |
| 輕量 refresh 或 production freshness gate 失敗 | 下載該 run 的 `market-close-refresh-*`／`mainforce-refresh-*` JSON artifact，先比 `target_date`、`latest_*_date`、前五日中位 coverage、`source_date_counts`、failed/empty、`row_floor_policy`、`row_floor_counts`、`full_density_stocks`／`sparse_valid_stocks`、`stocks_retried`／`retry_recovered_stocks`，以及 `target_mainforce_below_required_stocks`。錯日頁面必須留在 untrusted；不可降低 95%／5% 門檻掩蓋 TWSE/TPEx 單邊遺失或永豐 parser 退化 |
| 十年 K 線回補一直失敗或只回部分 | 查 `kline_history_backfill.status`、`requested_limit/effective_limit` 與 FinMind 當前帳號額度；沒有 `FINMIND_TOKEN` 時腳本硬限制有效批次不超過 240。候選先跑未嘗試股票，並在首次輪替內依較早 `list_date` 優先（缺值才退到最早已有 K 線），再依最舊 attempt 重試 partial/failed；再比對有效 K 棒數與市場交易日密度，只有首尾日期但中間極稀疏時維持 `partial_retry`，不可假裝完整區間或近期上市。`Trading_Volume` 必須除以 1,000 後寫入 |
| 上櫃股法人空白 | 檢查 TPEx `dailyTrade` 回傳與 `_fetch_tpex_institutional()` 欄位位置 |
| 成交量突然放大約 1000 倍 | 先查 `/api/data/status` 的 `coverage.data_quality`；確認 TWSE/TPEx 來源有除以 1000，再跑 `audit-kline-job`。不要只改圖表格式 |
| 分點被誤標散戶 | 查最新券商名稱是否符合 `_FOREIGN_CHANNEL_MARKERS`，並確認舊 cache 已被 override |
| 分點攻防顯示樣本不足 | 查 `recent_battle.coverage_days` 與 `daily_chip` 最近五個交易日；16:20 只保證最新日，平日 22:20 每批 60 檔、週日 02:20 每批 240 檔的獨立 workflow 才漸進補歷史 |
| 分點歷史排程有任務但全部 `no_data` | `kline_technical.date` / `daily_chip.date` 的 SQLite 文字日期必須先正規化成 Python `date`；loader 只能請求個股有效 K 線交易日，並跳過已有日期 |
| 型態頁 static GET 404 | 前端必須讀 canonical `top_n=200&min_volume=0`，門檻在瀏覽器套用 |
| 策略實驗室 unavailable／發布被擋 | 查 `/api/market/strategy-lab`、`strategy_lab_snapshot` 與 manifest 的九個 family IDs、ready variants/families、decision gap 及 valid market-view gap；兩種 gap 都只能在 `max(5, ceil(股票數 × 1%))` 內，不要放寬發布閘門 |
| 個股策略顯示研究資料隔離 | 查 `strategy_decision.research_quality`／`market_view.quality` 的 `reason_codes`、`last_discontinuity.date`、`latest_bar_lag_days` 與界線後根數。先修 K 線長空窗、代號沿用或停更資料；隔離期間不應有進場／停損／目標，也不可用題材加分掩蓋 |
| 回測勝率異常偏高 | 先確認成交仍為訊號隔日開盤、成本與滑價仍有扣、同棒停損先發生、walk-forward 未讀取測試年；再查 OHLC 是否未還原或成交量單位錯誤 |
| 海外指標空白 | 檢查 Yahoo chart 與 Google News RSS；失敗不應阻斷正式部署 |
| 海外代號搜尋得到但 K 線 404 | 確認該 symbol 已寫入 `global_indicator_kline`，exporter 已產生 D/W/M 三個 URL，且 `/api/market/stock-index` 是在 refresh 後匯出 |
| 海外 K 線只有一根 | 舊版 cache 只存每日 snapshot；下一次 `daily` 會因少於 240 根自動抓五年，或手動以 `full/bootstrap` 強制回補 |
| 產業地圖沒有公司 | 先查 `stock_segment_map` 是否在 theme rebuild 後重建，再看 `/api/market/supply-chain-map` 的 `quality.review_queue_count` |
| 外部參考顯示成已驗證或影響訊號 | AI membership 必須是 `external_unverified`、confidence ≤0.55、`sources_json=[]`、`is_primary=0`；curated stocks 不得有 AI core rows，TPEx 只應出現在 `tpex_reference_classifications`。確認兩者未進 `themes_json`，AI candidate view 的 metrics/events/global leaders 為空，transmission/chokepoint 只讀 formal segments，segment 資金流／訊號只取具有 URL 的 `curated` verified rows |
| 產業事件全空 | 查 `industry_event`、Google News RSS 回應與 `segment_transmission.events_upserted`；無事件應顯示資料不足而非中性 |
| 瓶頸卡顯示資料不足 | 查 `backend/data/bottleneck_profiles.json` 是否有完整四因子與第一方證據，再看 `quality.bottleneck_coverage`；不可用自由文字或股價漲跌補結構分數 |
| 股票名稱搜尋查不到 | 確認 exporter 已產生 `/api/market/stock-index`，以及前端 static slug 與 API URL 完全一致 |

## 注意事項

- 正式靜態版不能從瀏覽器直接寫 DB、觸發 Oracle systemd 或 GitHub Actions，避免暴露 token。
- 不要把 Cloudflare/GitHub token 寫入 repo。
- `chip_strategy.db` 是 cache，不應提交到 git。
- 若改 static API URL，需確認 `frontend/src/stores/apiCache.js` 的 slug 規則與 `scripts/export_static_api.py` 一致。
