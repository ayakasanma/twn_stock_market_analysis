# 後台管理與維護交接手冊

> **Live 狀態更新（2026-12-25 台北）**：Oracle Tokyo A1 容量自 2026-07（waiter attempt 771 `Out of host capacity`、`releases/29864530639-1` portable bundle 驗證通過）起仍受主機池容量限制；`ops/oci/terraform/main.tf` 現已為 E2 waiter 固定 `x86_image_ocid` 與 `ignore_changes = [source_details[0].source_id]` 避免 Ubuntu 映像更新提議替換 E2。2026-12 同步修復 TWSE OpenAPI 年底切換下年度造成 12/25 誤判交易日問題（自動回退官方 TWSE RWD 指定年度日曆）、升級自管 runner pin 至 `2.339.1`、將 hosted Actions 月耗壓回免費額度內，並新增可選 $0 `ops/cloudflare-scheduler/` 準點排程橋接。若需更新 E2 的 `/etc/twn-stock-capacity/target-metadata.json`，仍須嚴格遵守「停 timer → oneshot 自然結束 → 無 success/pending/A1/volume/attachment → 原子更新並驗 hash → 重查 absence gates → 重啟 timer」，不得動 transfer bundle。

> **備份耐久性補充**：R2 copy 上限 20 分鐘、purge 上限 5 分鐘，避免網路卡住到 systemd 兩小時強殺而來不及提交本機 evidence。七日 artifact 與 30 日 evidence retention 只能在 `last-backup-verify.json` 與 historical commit marker 都成功持久寫入後執行，避免長時間關機後先刪唯一舊備份、又遇新備份 finalizer 失敗而落到零份。

> **維護者請注意**：修改資料管線、靜態匯出、估值／分點／型態邏輯、排程、環境變數或排錯流程時，請**同步更新本文件**（以及 `AGENTS.md`／`README.md`／`docs/deployment.md` 中相關章節），讓後續 agent 能接手而不靠口頭傳承。細節請見 `AGENTS.md` 的「Handover documentation」一節。

本專案正式站 <https://twn-stock-market-analysis.pages.dev/> 採「背景主機更新 SQLite，再匯出 Cloudflare Pages 靜態 JSON」架構。線上使用者開頁只讀 CDN 靜態檔，不會即時觸發抓資料。2026-07 起正在由 GitHub-hosted Actions 遷移到 Oracle Cloud Always Free A1；在 Oracle shadow 完成五個交易日觀察且 `TWN_STOCK_PUBLISH` 尚未改為 `production` 前，GitHub writers 仍是 production authority，不能提早移除其 schedule。

這是免費額度下的刻意選擇，不是忘了接資料庫。全市場約 2,000 檔、每檔多年 K 線與逐分點資料，不適合在每次頁面請求時用 Cloudflare D1 Free 掃描。D1 Free 的每日 row read/write 與 5 GB 帳戶儲存額度應留給精簡事件或使用者狀態；原始歷史與全市場運算由 GitHub Actions 的 SQLite 完成，結果再由 Pages CDN 提供。若未來改為付費動態 Worker，可把每日摘要表搬到 D1，但不要把逐筆歷史無條件全鏡像。

## 正式資料流

### 盤中速覽：授權、隔離與免費額度

`/intraday` 是**個人研究即時看盤戰情室**，與本站盤後 SQLite authority 嚴格隔離，絕不寫入 SQLite、`static-api`、日 K、估值或策略計算。

`frontend/public/_worker.js`（Cloudflare Pages Advanced Mode）與本機開發鏡像 `backend/services/intraday_feed.py`（掛載於 `backend/main.py` 並由 `frontend/vite.config.js` 代理）共同提供四條精準路由，並以 `frontend/public/_routes.json` 嚴格限定只有這四個路徑會觸發 Pages Functions（其餘 SPA 與 `/static-api/*` 維持無限流量靜態傳遞）：

1. **`GET /intraday/quotes?symbols=tse_t00,otc_o00,tse_2330,otc_8358,...`**：僅允許符合 `^(?:tse_t00|otc_o00|(?:tse|otc)_[0-9]{4,6}[A-Za-z]?)$` 的代號（明確拒絕無效跨市指數鍵 `otc_t00`／`tse_o00`，單次最多 40 檔、排序去重以最大化邊緣快取命中）。呼叫證交所／櫃買中心基本市況 `mis.twse.com.tw/stock/api/getStockInfo.jsp`，回傳即時價、五檔委買委賣深度、委買賣總量與五檔買盤比、漲跌停狀態及試撮中價；當 MIS 異常且批次 `<= 8` 檔時 fail-soft 退回 Yahoo Finance v8。快取：`s-maxage=15`（台北盤中 08:45–13:40）／`s-maxage=300`（盤後與假日），但 MIS 回傳空結果（`count=0`）時改回 `Cache-Control: no-store` 避免快取空盤。
2. **`GET /intraday/chart?symbol=tse_2330`**：查詢 Yahoo Finance v8 5 分鐘 1 日 OHLCV 走勢並計算累計盤中 VWAP（支援 `tse_t00` 加權指數與上市櫃個股／ETF；拒絕無效跨市鍵 `otc_t00`／`tse_o00`，且因 Yahoo 不支援 `^TWOII` 拒絕 `otc_o00` 回 400）。快取：`s-maxage=60`（盤中）／`s-maxage=600`（盤後與假日）。
3. **`GET /intraday/market-board`**：以 `Promise.allSettled`／執行緒池並行 fail-soft 讀取證交所 OpenAPI `STOCK_DAY_ALL`（若有效四碼股為 0 檔則 fail-closed）、`MI_INDEX`（16 個上市主要類股指數，處理 `漲跌百分比: "--"` 補算）及櫃買中心 OpenAPI 三榜（資料集 [17252](https://data.gov.tw/dataset/17252)、[17253](https://data.gov.tw/dataset/17253)、[17251](https://data.gov.tw/dataset/17251)），整合上市市場廣度（漲跌平家數、漲跌停數、總成交億元）、類股熱力與全市場／上市／上櫃四榜排行（漲幅、跌幅、成交值、成交量）。任一交易所失敗時仍回傳另一市場資料，並於 `sources.{twse,tpex}.status` 誠實標示；兩者皆失敗回 503 `no-store`。快取：雙市場正常時 `s-maxage=300`，單市場降級時縮短為 `s-maxage=60`。
4. **`GET /intraday/tpex-board`**：保留向下相容之上櫃 OpenAPI 舊版三榜契約（維持原有欄位結構與 128 KB 上限、`s-maxage=600`、三榜同日驗證與 `no-store` 錯誤處理）。

前端 `Intraday.vue` 整合大盤脈動（加權指數＋5 分迷你走勢、櫃買指數、上市漲跌廣度、權值風向球）、個股即時戰情（`IntradayChart` 5 分 K＋VWAP＋僅於 `evidence_gate.actionable === true` 才顯示的盤後策略價位線、`IntradayOrderBook` 五檔委託簿、自選股同步 `chip_strategy_watchlist_v1`／`/api/watchlist`）、單次批次監控清單（我的自選／權值風向球／盤後策略焦點／昨日飆風向上／高危險警戒）以及類股熱力與雙市場排行。

額度與防護：Cloudflare Pages Functions 與 Workers Free 共用 100,000 req/day 額度。`_worker.js` 與 `_routes.json` 必須放在 `frontend/public/` 隨 Vite 拷入 `dist`；前端僅在台北交易時段且分頁可見時才自動每 30 秒單次批次輪詢 `/intraday/quotes`（盤後／週末預設關閉自動更新）、手動刷新採 8 秒冷卻並使用 `cache: "default"`。`frontend/public/_headers` 維持 `/index.html` `max-age=0, must-revalidate` 與 `/static-api/*` `max-age=300, stale-while-revalidate=600`。若免費額度耗盡或上游異常，盤後靜態站仍完全可用，不得降低盤後資料品質閘門。驗收請執行 `npm test --prefix frontend`、`SCHEDULER_ENABLED=false ./venv/bin/python -W default -m unittest tests.test_intraday_feed`，並在瀏覽器實測 `/intraday` 桌面與行動版（`2330`、`8358`、`0050`、`TAIEX` 切換、五檔、5 分圖、無 console error、無水平溢出）。

### 2026-09-22 正式站最小修復（與 OCI cutover 分離）

9/21 正式站收盤 K 線已到當日，但完整分析／ETF 仍停在 9/17。
Hosted full run `35621897760` 的行情／法人／分點已通過，失敗在配息 coverage 0/52；
ETF run `35646588952` 的持股 52/52 已通過，官方配息 HTTP 連線被中斷。
這不是 billing zero-step。GitHub cron 還有獨立的數小時建立延遲，調整 exporter 無法承諾解決平台排程準點性。

把遷移分支中已測試的配息有限重試、公司清單完整性檢查與 ETF 工作台修正獨立發布到 hosted 正式路徑。
配息同一官方請求最多四次、30/60/120 秒退避；仍須通過 500 events／50 ETFs、80% 保留比例與逐檔完整性。
不改來源、不用舊資料冒充當日、不降低品質 gate、不切換 OCI writers，也不移除七個 hosted schedule。
ETF 增量匯出現在會同步更新現有個股 analysis 的 `etf` 區段（包括清空已退出持有），
保留 analysis 日期、策略、估值及 fallback provenance；不新增 per-stock ETF URL，也不重算全市場策略。
Manifest `incremental_updates.etf.stock_exposure_count` 記錄更新數，避免晚間 ETF 已更新但股票反查仍需等下次 full。
前端保留請求合併、舊回應失效防護，已完成的 API 快取最多 64 筆；ETF 搜尋支援名稱／代號並避免誤用先前代號。

### 2026-09-22 Copilot follow-up：股票 universe 與重疊快取閘門

正式刷新在任何 `stock_basic` upsert 前，必須先取得 TWSE 與 TPEx 的完整合併四碼股票 universe，且數量至少 1,800 檔。任一交易所請求失敗、回傳空／格式錯誤、或合併後低於門檻，都會回傳可診斷的錯誤並保留既有主檔；不可把部分 HTTP 200 回應寫入資料庫，再由後面的數量檢查補救。`run_refresh_pipeline()`、首次 bootstrap 與背景 K 線載入工作都會傳播這個失敗並停止後續刷新。只有明確傳入較小 `minimum_stock_count` 的單元測試／小型 fixture 才可使用低於正式門檻的 universe。

行情重疊刷新會涵蓋 `latest_date - 35` 日至 `latest_date`（含首尾）的日期。只要該窗口有行情、法人或 TPEx 行情列被更新，就必須以 `invalidate_range()` 清除窗口內每個 `screen_result_cache.as_of`；不可只刪最新日期，也不可讓 TPEx-only 更新略過失效。窗口外的歷史快取保留，之後由該日期的第一次查詢重新計算。

### Oracle A1 目標資料流與切換狀態

Oracle 路徑由 `scripts/ops/oci_pipeline.py` 統一協調，IaC 與 systemd 在 `ops/oci/`。主機為 Ubuntu 24.04 ARM64、A1 Flex 正式目標 2 OCPU／12 GB、50 GB boot 加 50 GB data volume；若 home region 無 2 OCPU host capacity，先只能將 shadow bootstrap 降為 1 OCPU／12 GB。當 AUTO 與三個 fault domain 仍持續只回覆 `Out of host capacity`，可再用 1 OCPU／6 GB 取得容量，但 6 GB 僅是 acquisition/shadow 事故降級組態：完整 exporter、備份還原、Chromium 與盤後時限未通過前不得切 production，不通過就原地擴回 12 GB。Python 固定 3.11.15、Node 22.23.1、Wrangler 4.112.0，Python production pins 在 `requirements-production.txt`。FastAPI 內建 APScheduler 在主機仍固定 `SCHEDULER_ENABLED=false`，唯一排程 authority 是 systemd timers，避免重複 writer。

2026-07-22 Tokyo AD-1 的 2 OCPU／12 GB、1 OCPU／12 GB 與 AUTO／三個 fault domain 全部實測 `Out of host capacity`；第 42 次後已在不重建 E2、不碰已驗證快取的前提下，將 acquisition target 改為 1 OCPU／6 GB 繼續輪詢。`capacity_waiter_enabled=true` 是唯一核准的無人值守容量事故模式：暫用一台 Always Free E2.1.Micro instance principal 每十分鐘輪替 A1 的 AUTO／三個 fault domain，成功後建立並 attach 50 GB data volume、寫入 `success.json` 並自行停 timer。它沒有使用者 API key、沒有公開 ingress，也不是資料 pipeline。Waiter 對同名 instance／volume／attachment 必須唯一，且實際 shape、image、OCPU、memory、AD、tags、volume size、attachment type/device 全部吻合才可重用；不可只以 display name 選第一筆。若再改 live target，必須先停 timer、讓中途 oneshot 自然結束（不可 kill），並同時確認無 `success.json`、pending ID、A1、volume 或 attachment；在 timer 保持停止期間，兩份遠端設定必須分別用 temp + chmod + rename 原子寫入、讀回驗證一致，再更新 ignored `terraform.tfvars`，重查上述 absence gates 後才可重啟 timer。不可為這項 live 調整執行 Terraform apply。接手者必須先按 `docs/deployment.md` 將 `success.json` 的 image／fault domain／OCPU／memory 全數寫回 tfvars，再 import A1／volume／attachment 並確認無 replace/destroy；此時不可 apply cleanup。要等 A1 收到同 hash bundle、bootstrap authority 成功且第一份 backup 通過隔離還原後，才用新的 plan 移除 E2 waiter、dynamic group 與臨時 policy；不得提早刪 transport，也不得把臨時 policy 留到五日 shadow 或 production。

若東京 home region 的 `VM.Standard.A1.Flex` 持續回報 `OUT_OF_HOST_CAPACITY`，先以 OCI Limits/Resource Availability API 與 Compute Capacity Report 確認非租戶配額或儲存限制，再維持單一 E2 waiter 自然輪詢（同時確保無孤立 `twn-stock-pipeline`、`twn-stock-data` 或 attachment）。暫存 transfer bundle 必須保持 zstd 與本機副本 SHA-256 一致、stager runner 用後即註銷，並在 A1 註冊前再次確認 GitHub runners 與 queued/waiting/in-progress 佇列為零。不要改 quota、建付費 reservation、轉非 home region 或讓第二台 1 GB E2 執行 pipeline；Compute Capacity Report 僅作診斷，最終仍以 waiter 實際 launch 是否成功為準。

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

Oracle timers 使用台北時區：平日 13:50（內建 3 次重試）／14:15 備援 market close（同日已 promote 自動略過）、16:20 mainforce、17:10 full、20:40／22:40 ETF（20:40 已 promote 時 22:40 自動略過）；Tue–Sat 02:30 與 Sat 11:00 K-line backfill；平日 23:30／週日 02:20 mainforce backfill（以台北時區判定週日 240 批）；04:30 release sync（同 SHA 自動略過且絕不原地重建 `node_modules`，並以 `oci_secure_data_dirs.py bootstrap-marker-status` 加 `db/current`/`site/current` 雙重驗證 sudoers）、01:30 backup，`notify-failure.py` 以 `ssl.create_default_context()` 驗證 TLS 並支援 465 `SMTP_SSL`，並於 14:25／14:35／17:05／19:15／23:05 驗證當日應完成階段。`AccuracySec` 小且不加 randomized delay；仍以來源實際發布時間與既有 freshness gate 為準。

遷移 bootstrap 不能靠 GitHub cache REST API 下載 archive。在 OCI 安裝帶 `oci-bootstrap` label 的 repository self-hosted ARM64 runner 前，先列出並取消所有舊的 queued mirror／bootstrap runs，再安裝 runner 並只 dispatch 一筆新 `.github/workflows/bootstrap-oci-authorities.yml`；runner 固定使用獨立 `twnrunner` 帳號，不能成為 DB/site authority owner。2026-07-22 已取消零 step 的舊 03:30 mirror run `29867037257`，避免 A1 runner 上線後先拿到早於 authority bootstrap 的 job。A1 installer 必須以 root、零 positional arguments 執行；短效 registration token 只從隱藏 TTY、立即清除的環境或會正規化 PowerShell BOM/CRLF 的 stdin 讀入，內部透過官方 `ACTIONS_RUNNER_INPUT_TOKEN` 而非 `--token` argv 傳給 config，且註冊時不得有其他 `twnrunner` 程序；token 不得進 shell argv、unit、EnvironmentFile 或 diagnostics。它每次都要求 fresh non-symlink `/opt/actions-runner`、驗官方 ARM `2.339.1` archive hash、拒絕 `twnrunner` 除 primary `twnrunner` 與 supplemental `twnstock` 以外的群組，並以 root-owned 固定 unit 讓 runner 僅以 `twnrunner` 執行；絕不能 sudo 執行 runner-owned `svc.sh`。Runner 是後續每日 mirror 仍要用的 persistent runner，不可加 `--ephemeral` 或 job 後刪 credentials；但必須加 `--disableupdate`，且 runner 版本／SHA 要在 GitHub 新版發布後 30 日內人工升版。兩個 self-hosted workflow 的第一步都要先驗 identity、groups、non-symlink canonical paths 與精確 owner/mode，再 checkout、讀 authority 或呼叫 sudo helper。預設 `authority_source=github-cache` 會在 default branch 上用 SHA-pinned `actions/cache/restore` 取得最新 `static-market-db-` 與 `static-pages-dist-`。若 A1 等待容量期間 cache 已過期，但已依下段搬出 portable bundle，可將四個檔案以 `root:twnstock`、目錄 0750／檔案 0640 放在 A1 data volume 的實體目錄 `/srv/twn-stock/bootstrap-transfer/current`，改用 `authority_source=preloaded-bundle`。`scripts/ops/restore_authority_bundle.py` 會封閉檔名集合、驗 production cache-key provenance、SHA-256、zstd、SQLite quick-check／1,800 檔／8358，並只解出正規化 regular file/directory tar；symlink、hardlink、device、路徑逃逸、重複檔名與超過 Pages 預算都會拒絕。這仍只產生 runner staging：root helper 以獨立 lock single-flight，把 DB、site 與兩份 env 的封閉集合複製到新建的 root:root 0700 sealed snapshot，拒絕 link、special file、hardlink 與 path escape；預算與 portable restore 一致，DB 8 GiB、site 20,000 files／4 GiB、每份 env 1 MiB，並須預留第二份 promotion copy 加 8 GiB。之後只對 sealed paths 執行 closed env whitelist、完整 manifest/files 驗證、安裝、promotion 與 activated authority verify；DB 必須有至少 1,800 檔四碼股、8358 正值 K 線，且網站 manifest 最新 authority target 當日至少 1,800 檔四碼股的 OHLCV 都為正值。Helper 依最新 target 實際來自 full、kline 或 ETF，用同 target 重跑對應 site contract；同日同時有 kline 與 ETF patch 時兩者皆必須通過，不得讓獨立還原的 DB/site cache 或 manifest 自身漂移。Promotion 後在同一 pipeline lock 內對 activated paths 重驗，並對 DB、site 全部 regular files/directories、release path 與 `db`/`site` current symlink parent directories 全數 fsync；這些完成前不得寫 `bootstrap-complete` marker、啟用 timers 或移除 sudo rule。不得先驗 mutable runner staging、稍後再複製。`.github/workflows/mirror-oci-caches.yml` 每日 03:30 只能 sudo-as-`twnstock` 執行無參數、固定輸出路徑的 snapshot helper，再由 runner 唯讀保存 rescue cache，沒有市場資料寫入或部署權限。Bootstrap 會刻意以 Actions secrets 覆寫成封閉 shadow public/secret 集合；R2／SMTP 與額外 non-secret controls 必須等 bootstrap 成功後才補回，然後立即手動執行第一份 backup 並要求 `/srv/twn-stock/state/last-backup-verify.json` 為 success。非機密控制放 `/etc/twn-stock/pipeline.env`（root:twnstock 0640）；Cloudflare、FinMind、R2 與 SMTP credentials 只放 `/etc/twn-stock/secrets.env`（root:root 0600），由 systemd 在降權前載入。不得 root-source runner text，也不得把 secret 放進 Terraform state、cloud-init、Git 或 Actions log。

A1 尚缺容量時，只能用 `ops/oci/bin/install-cache-stager-runner.sh` 把暫時 E2 註冊成 `oci-cache-stager` X64 runner；A1 的 ARM installer 不可共用。E2 installer 固定 Actions runner 2.339.1 與官方 Linux X64 SHA，建立沒有 sudo／`twnstock` 群組的 dedicated `twnrunner`，transfer root 固定為 `twnrunner:twnrunner 0700`，並以 `--ephemeral --disableupdate` 只處理一個 job。Installer 必須用 UID-scoped firewall 只 deny `twnrunner` 到 OCI metadata HTTP/80，不能封鎖整個 `169.254.169.254`，因為同 IP 也是 OCI DNS resolver；service 啟動前須以固定 iptables check fail closed，避免 job 借用 waiter instance principal。Token 只可由隱藏 TTY prompt、立即 unset 的 `RUNNER_TOKEN` shell environment 或非互動 stdin 傳入，不接受 positional token、不進 EnvironmentFile／unit／log；stdin 必須正規化 PowerShell 5 的 UTF-8 BOM／CRLF，config 只從官方 `ACTIONS_RUNNER_INPUT_TOKEN` 讀取且註冊時不得有其他同 UID 程序。註冊前失敗要移除 installer-owned runtime；一旦開始註冊，config/start 狀態不明就保留 runtime 供檢查 repository runner list 與明確 deregister。One-job service 正常停止時刪除 runner credentials。`.github/workflows/stage-oci-cache-transfer.yml` 第一個 step 必須再次驗證 username、非 symlink transfer root 與精確 owner/mode，不能讓 root／ubuntu runner 繞過隔離。之後才清空 workspace、還原 production prefix、SQLite backup、驗 stock/K-line count、manifest 的全部實體 JSON、1,800／8358，最後 zstd 並寫 SHA256 到 `/var/lib/twn-stock-authority-transfer/current`。它不接觸 Cloudflare secret、不建立 authority、不啟用 timer；A1 取得後先在 E2 與 A1 各驗一次 SHA256、經 VCN/Bastion 搬走 bundle，但必須保留 E2／transfer 直到 A1 bootstrap 與第一份 restore-tested backup 都成功，再以新的 Terraform cleanup plan 同時移除 runner/service/transfer、E2 boot volume 與臨時 IAM。Shadow mirror key 固定是 `oci-shadow-market-db-*`／`oci-shadow-pages-*`，絕不能匹配 hosted writers 的 `static-market-db-`／`static-pages-dist-`；只有主機明確切成 production 後 mirror 才可寫 `static-*-oci-*` rescue prefix。

E2 runner root 與 fixed service 安裝前都必須不存在；其群組集合精確只能是 primary `twnrunner`，不得有 `docker`、`lxd`、`disk` 或任何 supplemental group，stager workflow 第一個 step 同樣重驗。註冊開始後若 config／systemd start 失敗，cleanup 要先停 service，但保留 runtime 與 UID-scoped metadata deny 到明確 deregistration／teardown，不能在可能仍在線時開放 instance principal。A1 root sealer 的 promotion headroom 使用 block rounding 加 metadata allowance；實際 DB/site copy 完成後仍在 pipeline lock 內重查 8 GiB 加小額 symlink margin，未過時 current 不動並刪除本輪 partial releases。

切換順序固定為：bootstrap → `TWN_STOCK_PUBLISH=shadow` → `oracle-shadow` Pages preview 五個官方交易日並由 `twn-stock-run-stage acceptance require-ready` 核准 → `disable --now` 全部九個 OCI authority timers（六個 writer 加 verify、backup、release-sync）並確認對應 service quiescent、排空所有 hosted queued/waiting/in-progress writer → 在持久設定仍為 shadow 時由 `twn-stock@cutover.service` 做一次性 production full 與 exact-hash/browser smoke → 合併預備好的 hosted schedule-removal PR並再次確認佇列為空 → 才原子把持久設定改為 production、重啟 timers。一次性 production coordinator 在取 `pipeline.lock` 前會機械確認九個 timers disabled/inactive、service inactive/failed 且沒有 pending systemd job，重跑 fresh `require-ready` 並保存該報告的 exact hash、current DB/site release+hash 與已解析 code/runtime 路徑指紋；取得 lock 後再查一次 quiescence與全部指紋，任何 shadow writer、acceptance report 或 release-sync 在 gate 與 lock 之間發生改變都會拒絕切換。該次 production run 會把已消耗的 report SHA/session、DB/site release+hash 與 code/runtime 路徑完整寫入 `pipeline_runs.report_json.cutover_acceptance_fingerprint`，後續 collect 改寫聚合報告也不會消除稽核軌跡。只有 `full --publish production` 可走這條路，wrapper 在持久模式非 shadow、額外參數非 acceptance mode 或 stage 非 full 時都 fail closed；不能用舊 JSON、降低 session 參數、其他 stage、直接 wrapper 或先改持久 env 來繞過。任何一步失敗都保持／改回 shadow，不能讓一次失敗的 production smoke 留下後續 timer 繼續發布；`workflow_dispatch` 必須保留作救援。

五日驗收的非機密設定在 `/etc/twn-stock/pipeline.env`：`TWN_STOCK_EXPECTED_OCPUS=1`、`TWN_STOCK_EXPECTED_MEMORY_GB=6`、`TWN_STOCK_SHADOW_REQUIRED_SESSIONS=5`；session 值只能是 5–20，不能降低成一日，memory 與 `TWN_STOCK_MIN_FREE_GB` 都必須 finite，free-space 門檻不可低於 8。前兩者必須逐欄等於 waiter `success.json`／import 後實際 shape，resize 時原子更新；不能從本輪 peak 自我推定額度。`scripts/ops/oci_shadow_acceptance.py collect` 使用官方 TWSE holiday schedule（OpenAPI 年底切換下年度或新主機一月跨年缺前一年快取時，自動回退官方 TWSE RWD `?date={year}0101&response=json`；網路失敗可用 370 日內的官方 cache）；每次成功更新都會合併保留 cache 中上一個官方年度，若跨年 20-session window 仍沒有前一年 authority 就 fail closed，不可把未知休市日當普通 weekday。驗收只讀 `state/ops.db` 與 DB authority，並要求：market-close 14:30、mainforce 17:05、full 19:15、ETF 23:05 前；四輪 DB promotion，三個 site stage 另需 promotion、local/remote target+kind、candidate SHA與遠端 SHA相等、HTTP contract及首頁／8358 chart canvas／ETF Chromium；full 的 production freshness、fallback、strategy、serial worker與 phase timing；每個 writer attempt 的 memory peak <=90%、swap <=1 GiB、zero OOM、lock wait <=5 秒、free >=8 GiB，full <=7,500 秒。`kline-backfill`／`mainforce-backfill` 各須在候選連續窗口內至少一輪乾淨成功；任何 writer failed/stale/OOM/resource/storage/lock 或 malformed/future/inverted start/finish timestamp 都映射到最近官方 session並重置，無法安全映射則令整體 invalid，不能從 SQL時間篩選中消失。第一個 market-close shadow session 前固定 collecting；四階段各在自己的 deadline 後立即 terminal，不等到 23:05。每日 01:30 isolated restore 後才完成前一交易日；`restore_verified_at` 與後續 final `verified_at` 都須按序落在次日 00:00–12:00，23:59 restore／00:01 finalize 不能算次晨演練。逐份證據在 `state/backup-verifications/` 保留 30 日且不要求七日後已 prune 的歷史 artifact 仍存在。ready 前另外要求 DB/site current 為 release root 下的相對 symlink、current target 等於最新官方 session、current DB quick-check 與最新乾淨 pipeline lineage、current local/remote exact manifest，以及最新尚存在的 restore drill 精確符合 current source release/hash；這與每個 session 的歷史 next-morning evidence 分開，所以週六 full、週日新 backup 不會錯誤抹掉週五驗收。`state/shadow-acceptance.json` 是聚合報告；`collect` 對 collecting/ready 回 0、current invalid 回非 0，`require-ready` 只有 ready 回 0。手動唯讀診斷可使用 `/usr/local/sbin/twn-stock-run-stage acceptance [collect|require-ready]`，由 wrapper 安全載入 root-controlled env；mutating stage／backup／cutover 必須走 systemd unit。GitHub billing 於月底反覆用盡期間（例如 2026-07-21、2026-11-25、2026-12-25），舊 production 只作非阻擋 UI／歷史 baseline；不可假裝它是同日 comparator，也不可讓其 stale target 永久阻擋 Oracle 的官方 session gate。

補充安全契約：bootstrap 的 process single-flight 固定在 root-only `/run/twn-stock-bootstrap/bootstrap.lock`，authority writer lock 則固定在 root-controlled `/srv/twn-stock/locks/pipeline.lock`。未完成重跑在封存新輸入前，會透過 mount/release dirfd 只清理未被 current 參照、名稱嚴格為 `bootstrap-<UTC>-<pid>` 的殘留 release；任意名稱、symlink 或 current target 一律保留／拒絕。`state/bootstrap-complete` 必須是空的 single-link root:root 0644 regular file，使用 `O_NOFOLLOW` 安全檢查與 `O_EXCL` 建立後 fsync parent；unsafe marker fail closed，已完成的安全 marker 重跑則不得先停 timers。

Shadow acceptance 對備份只認 historical JSON 與其獨立 `.commit` marker 的完整 pair；marker 必須精確綁定 JSON SHA-256、release、guarded time、elapsed 與最後 cgroup sample。它還會重驗 current DB 在 exact manifest target 上有正值 8358 K 線。較晚的 unchanged-authority scheduled backup 可作 current latest，但每個交易日仍必須保留自己的 first-next-morning historical proof；這條規則取代任何把 JSON 本身 `committed` 字樣或 `evidence_committed_at` 當成 final commit 的舊說明。

### 2026-12 架構、額度與策略優化摘要

- **TWSE 休市日跨年回退與子句感知分類**：`backend/services/scheduled_refresh.py`、`scripts/ops/oci_shadow_acceptance.py`、`ops/cloudflare-scheduler/src/index.js` 與五個 scheduled workflow preflight 均驗證 OpenAPI 回傳年份是否涵蓋目標年；年底切換次年度（如 2026-12-25 僅回傳 116 年）或新主機一月跨年時，自動回退官方 TWSE RWD `https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date={year}0101&response=json`，且 `resolve_scheduled_target()` 按年快取避免迴圈重複請求。休市判定改用子句感知分類器 `is_closed_twse_calendar_row()`（JS 為 `isClosedCalendarRow()`），逐句切分 `<br>`／`\r\n`／`。`／`；`／逗號並比對 `M月D日`、`當日`/`本日` 與休市詞，確保 `2027-02-01`（`農曆春節前最後交易日`，說明提及「2月2日及2月3日市場無交易」）正確判為**開市**，`2027-02-02..10` 休市、`2027-02-11` 開市，同時仍將舊版 2021–2022 僅辦理結算交割日（如 `2022-01-27`）正確判為休市。
- **低額度 GitHub Actions 與可選 $0 準點排程**：hosted workflows 改用 Node 24 actions、快取 `.venv` 與固定版 `wrangler@4.112.0`、加上零依賴官方休市日 preflight、`market-close`/`etf`/`deploy` 當日已成功短跳、週六 TDCC 未變略過、`watchdog` 五時段＋單日重試熔斷（最多 2 次補派／3 次失敗）、`mainforce` 確定性覆蓋不足跳過重複重試與缺檔 delta 重試、`backfill` 零進展（21 天）／無歷史表（30 天）冷卻與零變更略過 cache 上傳；並提供可選 $0 `ops/cloudflare-scheduler/`（Cloudflare Workers Free 5 Cron Triggers）消除 GitHub `schedule:` 6–8 小時延遲。所有五個排程 workflow 已全面移除 shell `date -u -d` 算式，改用 Python `ZoneInfo("Asia/Taipei") -> timezone.utc` 搭配實際 `session_date`（`now_taipei >= stage_cutoff` 取今日，否則取昨日）計算 dedup UTC cutoff，消除跨過 00:00 Taipei（16:00 UTC）延遲啟動造成的重複重跑（如 2026-12-28 `market-close` 3 次重跑 `52319521968`/`52334620989`/`52340603134` 與 `etf` 2 次重跑 `52403843718`/`52412653573`）。
- **來源新鮮度前置探測、驗證中繼點保存與歷史分點缺口自癒（2026-12-28）**：
  - **P0 歷史分點缺口稽核與優先回補**：`data_quality.audit_mainforce_history_coverage()`（預設唯讀，查近 20 個交易日、95% 完整／未四捨五入 85% 嚴重缺口門檻）接入 `database_status()` 與 `refresh_daily_stage.py` 非阻擋 Step Summary 告警；`scripts/backfill_mainforce.py` Phase 1 自動由新到舊優先修補全市場缺漏歷史交易日（不受 `covered_days >= 60` 限制，嚴禁寫入 `>= as_of`），新增 `--target-dates`、`--gap-lookback-sessions`、`--gap-max-sessions`、`--gap-stock-limit`、`--gap-max-tasks`、`--ignore-cooldown`、`--audit-only`、`--fail-on-gap` 與 `same_day_only` 舊冷卻繞過／大規模中斷（`>=50` 任務且 `>50%` 缺失）抑制冷卻污染。
  - **P1a 來源前置探測與已驗證 DB Checkpoint**：永豐最新分點於全市場批次前先以 6 檔高流動指標股探測（`DEFAULT_MAINFORCE_PROBE_STOCKS`／環境變數 `DATA_REFRESH_MAINFORCE_PROBE_STOCKS`），遇舊日／半滾動／空表／連線中斷立即中止並節省 ~1,950 次無效 HTTP，通過則零重複沿用探測回應；TWSE/TPEx 同步加入目標日前置探測（`probe_market_close_sources()`）、`_TPEX_HTTP_SEMAPHORE(2)` 並發上限、暫時性 HTTP/JSON 重試、`_KLINE_UPSERT_SQL` 正值 OHLCV 防降級保護、`selective_market_target_fetch()` 僅補缺失交易所／資料流、跨夜延遲 `expected_target` 5 日短重疊修正、`run_refresh_pipeline(..., fail_fast_on_production_freshness=True)` 失敗即止，以及 `export_static_api.py --checkpoint-report` 搭配 `refresh-market-close.yml`／`refresh-mainforce-latest.yml`／`deploy-cloudflare-pages.yml` 的 `actions/cache/restore@v5` + `PRAGMA quick_check` + `actions/cache/save@v5` 驗證中繼點保存（失敗 run 仍強制 `exit 1`，絕不覆寫或保存未驗證／損毀 DB）。
  - **P2 前端策略日期一致性**：`frontend/src/models/chartModel.js` 的 `assessStrategyDecisionDate()` 接入 `strategyEvidenceModel.js`、`intradayBoard.js`、`ChartAnalysis.vue`、`Watchlist.vue`、`Intraday.vue` 與 `StrategyLab.vue`；當 K 線（個股最新 bar 或 `_manifest.json.incremental_updates.kline.as_of`）已領先策略／分析基準日時，強制關閉可執行建倉計畫與買區／停損價位疊層，改標示橘色 `歷史訊號（策略日 YYYY-MM-DD，K 線已更新至 YYYY-MM-DD）`（仍保留當日盤中對昨日盤後策略的正確判斷與最新日 `wait_*` 非執行決策顯示）。
- **資料庫、API 與安全強化**：`db_migrations.py` 新增四個熱路徑索引（`idx_monthly_revenue_stock_date`、`idx_quarterly_eps_stock_date`、`idx_custodian_stock_date`、`idx_segment_signal_segment_date`）與 `PRAGMA busy_timeout=30000`（`mode=ro` 略過 WAL 寫入 pragma）；`backend/main.py` 整合為單一 `lifespan`、以 `CORS_ALLOW_ORIGINS` 防止 wildcard credential reflection、限制 `import-tpex-broker-csv-folder` 根目錄與 20 MiB 上傳上限，並對齊動態與靜態預設值（`high_risk=10.0`、`dashboard` `500`/`2000`、`key_branch=50`、`key_branches limit=20`）；`stock_profile_web_loader.py` 阻擋私網／`169.254.169.254` SSRF 並限制回應 1 MiB；Gemini 客戶端改用 `x-goog-api-key` header；`public_data_loader.py` 於 `MI_INDEX?type=ALLBUT0999` 零額外 HTTP 請求同步寫入已追蹤 TWSE ETF；`refresh_pipeline.py` 在目標交易日已完成行情刷新與稽核時允許 `daily` 使用 5 日重疊（`market-close` 與未稽核時仍維持 35 日）。
- **策略、估值、分點與前端契約修正**：`branch_classifier`／`chip_strength` 對 `institutional_daily` 一律明確除以 `1000.0`（移除 `>100` 啟發式斷崖，`daily_chip` 絕不重複除）；`strategy_lab.py` 保留 `annual_high252`／`ma120_20d_ago` 為 `float64` 並向量化回測；`valuation_engine.py` 跨斷面同業池傳入 `tail_limit=None`（不再裁切前段權值股）並向量化 `build_monthly_pe`；前端加入 `frontend/.npmrc`（`ignore-scripts=true`）、`_headers` 與 `Intraday.vue` 額度保護，驗證包含 `npm test` 與雙模式 `npm run build`。
- **靜態匯出逐股熱路徑加速（2026-12-31）**：修正 12/31 逐股分析匯出（`taiwan_stock_loop`）隨分點歷史回補暴增至 64–99 分鐘的瓶頸——根因是正式 DB `branch_point_nature` 為空、`stock_analysis_payload()` 未傳入跨股共享 `nature_cache`，導致每個券商分點的 90 天全市場 `daily_chip` 掃描與 Pandas `groupby` 被逐股重算最高 ~2,004 次，加上 `analyze_stock_key_branches()` 內部大量 Pandas `.iterrows()`／`.loc[]` 與全部分點（非僅輸出前 20 名與近 5 日買賣超）皆算 60 日 `history`，以及 `get_valuation()` 逐股重複執行 `PRAGMA table_info`、5 年分割跳價 SQL window 掃描與兩次 `monthly_revenue` 查詢。現已於 `prepare_taiwan_export_context()` 建立依 `as_of` 分桶且 thread-safe 的 `branch_nature_cache_by_as_of` 與精簡唯讀 `valuation_export_cache`（`prepare_valuation_export_cache()` 預載 schema、snapshot、主基準日 `split_cutoffs`／`consensus`／`catalysts`／`capital`／`dmv`／`eps_by_sid`，非主日期個股自動回退既有逐股 PIT 查詢）；`classify_branch_from_history()` 與 `analyze_stock_key_branches()` 改為純 Python／`bisect_right` 單次掃描、沿用已載入 K 線／股名並僅對實際輸出分點（top `limit`／`recent_buying`／`recent_selling`）建構 `history`；`get_valuation()` 合併單次 `monthly_revenue` 查詢。維持 `--stock-workers 1` 與既有 `static_export_stock_phase_seconds` 契約不變，另新增 `static_export_analysis_subphase_seconds`（`patterns`/`chip`/`key_branches`/`institutional`/`valuation`/`other`）與每 100 檔子階段耗時 log；80 股逼真基準測試（`121,660` 筆 `daily_chip`、220 分點）耗時由 `192.4s`（`2,405 ms/股`）降至 `3.9s`（`49 ms/股`，~50×），輸出 SHA-256 100% 位元一致（見 `tests/test_static_export_hotpath_parity.py`）。

### 舊 GitHub-hosted 路徑（切換前 production／切換後 rescue）

1. GitHub Actions workflow：`.github/workflows/deploy-cloudflare-pages.yml`
2. 入口腳本：`python scripts/export_static_api.py --refresh-mode daily --out frontend/public/static-api`
3. 背景 pipeline：`backend/services/refresh_pipeline.py`
4. SQLite cache：`chip_strategy.db`、`chip_strategy.db-wal`、`chip_strategy.db-shm`
5. 前端 build：`VITE_STATIC_API=true npm run build`
6. 部署：快取固定版 `wrangler@4.112.0` Direct Upload 到 Cloudflare Pages

`kline_technical.volume` 的唯一合法單位是「張」，不是股。TWSE `MI_INDEX` 與 TPEx `TradingShares` 都回傳股數，必須在來源解析時除以 1000；永豐 DJ 日 K 已是張，不可再除一次。`_KLINE_UPSERT_SQL` 以 `WHERE` 條件保護既有完整正 OHLCV，不允許暫時性 NULL／零量回應降級覆寫已驗證日 K，同時仍允許合法正值修正（如股轉張）覆寫。`market-close` 每日重抓最近 35 個日曆日並以官方資料覆蓋末端舊列（同時零額外請求擷取 `MI_INDEX` 內已追蹤 TWSE ETF）；當目標交易日已完成刷新與稽核，`17:10 daily`（含跨夜延遲啟動且帶入 `expected_target` 時）改用 5 日重疊避免重複抓取。

正式平日拆成四個發布／維護階段（台北時間；GitHub cron 是 best-effort，可能延後數小時，需要準點可改以 `ops/cloudflare-scheduler/` 觸發 `workflow_dispatch`）：

1. `.github/workflows/refresh-market-close.yml` 於 13:45、14:05、14:20 嘗試（休市日或該 `session_date` 已有成功 run 時由 Python `ZoneInfo("Asia/Taipei")` preflight 數秒內略過）。執行 35 日重疊抓檔前，先以 `probe_market_close_sources()` 探測目標日 TWSE/TPEx 收盤是否皆已公布；若任一交易所尚未滾日（例如 TPEx 仍為前一日）即中止該輪並省下 35 日批次請求，通過時直接沿用探測所得的當日資料再跑 60 日 K 線品質稽核。13:30 cutoff 後要求「最新應公布交易日」有有效正 OHLCV，法人欄位會寫入與記錄但不作此階段硬閘門。`refresh_daily_stage.py` 通過後立即執行 `PRAGMA quick_check` 並以 `actions/cache/save@v5` 保存已驗證 SQLite DB（避免後續增量匯出或 Wrangler 暫時失敗連帶丟失已驗證行情；若 `market-close` 本身失敗則絕不保存），接著還原最後一次成功完整部署保存的 `static-pages-dist-` 快照，以 `scripts/export_incremental_static.py --kind kline` 只重算全台股 D360/W200/M120，通過 1,800 檔與 required stock 8358 閘門後以固定版 `wrangler@4.112.0` 上線。正常排程的操作目標是 14:30 前可見當日 K 線（此窗口內全站分析／策略仍停留在前次完整匯出日，前端自動將舊日策略降為不可執行的「歷史訊號」）。
2. `.github/workflows/refresh-mainforce-latest.yml` 於 16:20 執行（具 Python `ZoneInfo` 休市日與 `session_date` 已成功 preflight）。先透過 `selective_market_target_fetch()` 檢查當日行情與上市／上櫃法人：若 SQLite 已通過嚴格 K 線＋法人驗證則直接沿用、不重複打 TWSE/TPEx；若僅缺單一交易所或法人流（例如 TPEx 法人逾時）則只補缺口，不覆蓋既有正值列。通過 `market_prerequisite` 後，永豐最新分點先以 6 檔高流動指標股做前置日期探測（`probe_before_batch=True`）：若來源仍為前一日、半滾動、空表或無法連線，即於 6 次請求內中止（不發 1,950+ 無效請求）並記錄 `source_probe` 交由重試等待；探測通過則零重複沿用該 6 檔並續抓剩餘個股，且在來源確認上線後才以 history endpoint 修補緊鄰前一交易日整檔缺資料。若第一輪 `failed_count=0` 且全為 target 日但覆蓋不足則跳過無效重試；遇暫時網路錯誤或來源落後才等 10 分鐘（暫時錯誤只 delta 補抓缺檔；前置探測中止則第二輪重新完整探測）。結束前附加非阻擋的近 10 日 `audit_mainforce_history_coverage` Step Summary 警告，並計算 `database_checkpoint_ready`：即使永豐分點失敗，只要本輪新推進並通過嚴格 K 線＋法人驗證、`target_mainforce_below_required_stocks == 0` 且 `PRAGMA quick_check == ok`，workflow 仍會保存該驗證 DB checkpoint 供 17:10 接續，接著執行 `Enforce stage exit status` 強制以非零失敗收尾，絕不掩蓋失敗或誤導 watchdog。它同樣不做靜態匯出。
3. `.github/workflows/deploy-cloudflare-pages.yml` 保留 17:10 `daily` 全功能 refresh、static export、build 與 Pages upload（平日由 `ZoneInfo` preflight 處理休市與同 `session_date` 已有成功 `mode:daily`/`mode:full` run 的 dedup 略過）；週六 09:30 以 `github.event.schedule == "30 1 * * 6"` 精準辨識（不因跨夜誤判週五延遲排程），並以 Sunday-safe 週五 cutoff 檢查若週五 deploy 已成功且 TDCC CSV 最新日期未變即略過全量匯出與 DB cache 重寫。正式 deploy 固定設 `DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT=0`，不在發布 critical path 逐日補歷史。`export_static_api.py --require-production-freshness --checkpoint-report artifacts/deploy-refresh-checkpoint.json` 啟用 `run_refresh_pipeline(..., fail_fast_on_production_freshness=True)`：行情階段前先探測目標日來源、稽核後若 K 線／法人未達標只做一次單日選擇性補抓，仍失敗即在 `market_freshness_gate` 提前中止（不再白跑 7+ 分鐘分點／ETF／估值／暖快取）；分點若於前置探測或覆蓋失敗亦在 `mainforce_source_probe`／`mainforce_freshness_gate` 提前中止。若下游失敗前已新推進並通過嚴格 K 線＋法人驗證與 `PRAGMA quick_check`，workflow 會保存驗證 DB checkpoint、上傳 14 日 `deploy-refresh-checkpoint.json` artifact，再由 `Enforce export exit status` 強制在 build／Cloudflare 上傳前以非零失敗結束（未驗證或無進展的 DB 絕不保存）。
4. `.github/workflows/refresh-etf-holdings.yml` 於 20:40、22:40 更新 TWSE ETF 清單、全部國內主動式與規模前 30 的國內被動式 ETF 持股（休市日或同 `session_date` 已有成功 run 時由 `ZoneInfo` preflight 自動略過）。ETF master 每次先 staging，必須至少 100 筆且不得低於前次 80%，通過後才在同一 transaction upsert 並刪除來源已不存在的舊列。它另以 TWSE `STOCK_DAY` 補齊／重疊刷新主動式 `00981A` 等非四碼 ETF 的官方 OHLCV，並從證交所 ETF e添富 `https://wwwc.twse.com.tw/zh/ETFortune-institute/dividendList` 同步近五年（對齊 `HISTORY_CUTOFF_BUFFER_DAYS=45` 緩衝，確保 `5y` 日曆錨定報酬與 1–2 月邊界完整）到次年的除息、收益分配基準日、發放日與每單位現金收益分配。價格刷新固定先對全部 tracked ETF 只抓 expected target session（最多兩 workers），空白或例外只重試缺檔並降成單 worker/backoff；立即寫入成功列並先跑原 90% gate，未過便跳過歷史且 fail closed。只有 gate 通過才 best-effort 回補 target 前一日以前的既有 5y（含 `+45` 天緩衝）/400d/65d 歷史範圍，歷史失敗不得撤銷 target K 線；`target_fetch`、`history_backfill` 是正式診斷契約。配息先在記憶體 staging；冷啟動至少要有 500 筆事件、50 個 ETF 代號，後續來源與同一 universe 的列數都不得低於前次 80%，所有檢查通過後才於同一 transaction 取代 covered range、`etf_dividend_coverage` 逐檔 authority 與記錄精確 universe 的 sync state；新增 ETF 在下一次成功同步前必須是 `資料待補`，過往 `[first_date, last_date]` 區間內若有 `cash_distribution IS NULL` 亦會降級該檔 `coverage_ready`（不改寫 `coverage_by_etf`）。任何一個新 gate 失敗都保留既有 cache、令 stage 非零結束，且 17:10 daily/full production export 也會停止；完整與增量 exporter 還會要求 `/api/etf/toolkit` 是 computed、非空、價格 freshness 通過且配息完整，不能用 fallback 空資產取代。不讓舊價或殘缺工具頁綠燈上線。持股主閘門仍要求至少追蹤 20 檔、本輪成功載入至少 20 檔且達 requested 的 80%、至少 80% 持股揭露距市場日不超過兩個交易日（`valid_kline_session_dates`＋`classify_holding_freshness`，`recent_disclosure_max_lag_sessions=2`，無有效 K 線交易日時才回退日曆日）；通過後以 `--kind etf` 更新 ETF 市場資產（含不截斷的 `/api/etf/recommendations`、`+1` 全市場資產 `/api/etf/top-holdings?only_active=false`）並原地修補既有 computed `/api/stocks/{stock_id}/analysis` 的 `.etf`（含 `recent_exits`／`exited_etf_count` 與清倉歸零，不新增逐股 ETF URL、不把 `fallback` 升格為 `computed`），不重跑前端 build。MoneyDJ 揭露可能晚於收盤，故不能硬要求每檔都與 K 線同日；實際 target／最新揭露、價格／配息刷新結果與日期分布保存在 `etf-refresh-*` artifact。注意 13:45–14:20 的快速 market-close patch 仍只匯出四碼台股 K 線；尾碼主動 ETF 的 toolkit 價格目前最早由 17:10 完整 run 更新，若要承諾 14:30 必須另接 dedicated suffix-ETF refresh 與 toolkit incremental export。

`.github/workflows/daily-refresh-watchdog.yml` 是不寫 SQLite 的獨立自癒守門員，平日 14:35、16:55、18:35、22:05、23:05 依序檢查收盤 K 線、16:20 分點、17:10 完整部署、ETF 與分點歷史回補，具 Python `ZoneInfo` 休市日略過、跨夜 `session_date`／`session_dow` 復原（即使 23:05 延遲至隔日 01:00–08:00 啟動仍會檢查前一個應完成交易日與週三回補）與單階段每日最多 2 次補派／3 次失敗熔斷保護（`circuit_open`）。它只看 default branch；若 cutoff 後沒有成功或仍在執行中的 run，便以 `workflow_dispatch` 在 default branch 補派「最早缺失的前置階段」，每次最多一個，避免共享 SQLite concurrency queue 的 pending writer 互相取代。23:05 會先補缺失／失敗的 ETF 排程，前置皆健康後才以 `stock_limit=60` 補派缺失的 `backfill-mainforce.yml`；active 前置任務會讓下游等待下一輪，失敗 run 不算健康。deploy run name 固定帶 `pages:<project>`，守門員只接受 `pages:twn-stock-market-analysis`，測試專案的手動成功不會壓掉正式站復原。手動執行 watchdog 時仍只補派已過 cutoff 的階段。它增加同日最終復原機會，但仍受 GitHub schedule best-effort 限制，只補「任務未建立／已失敗」這一層，不取代各資料 workflow 內的日期、覆蓋率與品質閘門。

`scripts/refresh_daily_stage.py` 依台北 13:30／16:00 cutoff 與 TWSE 官方 `holidaySchedule`（含 RWD 年度回退與子句感知分類）往前解出「此刻應已公布的最近交易日」；cron 跨夜延遲、週末與官方休市不會拿尚未收盤的今天誤判。官方日曆本身失敗時才退到 weekday 規則，後續資料日期／覆蓋閘門仍會 fail-safe。JSON diagnostic artifact 保留 14 日，Actions Step Summary 同時列出 target、K 線／法人／分點最新日期、stock/row coverage、source pre-probe、validated DB checkpoint 狀態、近 10 日歷史分點缺口告警及失敗原因。

Coverage 不是固定低比例放行，而是以 target 前五個有效市場日的股票數中位數為動態基準：K 線至少 `max(1800, ceil(歷史中位數 × 95%))`；法人至少 `max(1600, ceil(歷史中位數 × 90%))`；分點至少 `max(1700, ceil(當日有效 K 線股數 × 95%), ceil(歷史中位數 × 95%))`。分點另要求本輪 loaded/requested 至少 95%、來源日期等於 target、HTTP/parse failures 與 empty/untrusted 各不超過 5%，且每檔成功快照必須通過成交量可行的有效分點列門檻：一般為八列；當日 K 線成交量低於八張時才用 `min(8, max(1, floor(volume_lots)))` 作為保守的低流動性例外，不宣稱成交張數在數學上限制分點數；無效或缺少成交量時 fail closed 回八列。高量股仍固定八列，95%／5% 全市場閘門也不變。latest loader 在任何 delete/insert 前必須驗證網頁來源日等於 target；override 不得掩蓋錯日或缺日頁面。`row_floor_policy`、`row_floor_counts`、`full_density_stocks`、`sparse_valid_stocks`、`stocks_below_required_rows`、`target_mainforce_full_density_stocks`、`target_mainforce_sparse_valid_stocks` 與 `target_mainforce_below_required_stocks` 讓排程及部署閘門檢查同一套單檔密度。coverage SQL 與 request universe 都 join `stock_basic`，並只計入同股同日完整正 OHLCV，zero-volume placeholder、額外代號與尚未進主檔的代號不在分母或分子。14:20 與完整 `daily` 會先刷新 TWSE／TPEx 公司主檔，讓新上市與更名能進入下一步。門檻保留少數停牌、來源個股缺頁與短暫錯誤，但會攔住單一交易所消失或 parser 全面退化；不要把某一天的股票數硬寫成永久預期值。這些是發布閘門，不代表第三方排行是官方全量逐分點 feed。

17:10 `daily + --require-production-freshness` 會把初檢證據傳入 refresh pipeline；股票主檔、行情與品質稽核等可能改寫 SQLite 的階段完成後，必須以當下重新解析的 production target 再驗一次。只有初檢、分點前複檢及 exporter 終檢三者 target 相同且完整通過時，才可沿用 16:20 已驗證的最新分點並跳過重複的全市場 latest HTTP。歷史分點補抓已完全移到獨立 workflow，17:10 不再執行；這不改變最新分點日期、覆蓋率或最終 freshness gate。初檢／複檢失敗、證據不完整，或分點階段前跨過 16:00 造成 target 漂移時，必須回到既有最新資料抓取／修復路徑；若修復完成後到 exporter 終檢之間 target 才改變，則 fail closed 並重跑，不會在同一 exporter 內再次 refresh。兩種情況都不能拿昨日快照冒充今日資料或放寬最終閘門。

另有兩個漸進回補 workflow：`.github/workflows/backfill-mainforce.yml` 週三 22:20（台北）輪替 60 檔、每週日 02:20 輪替 240 檔，兩者都以 60 個實際交易日分點為目標，歷史回補範圍強制止於 `as_of - 1 天`（`history_end_date`，嚴禁對當日 `as_of` 寫入寬鬆低密度分點，當日僅由嚴格最新分點載入器負責）。`scripts/backfill_mainforce.py` 現分為兩階段：Phase 1 透過 `audit_mainforce_history_coverage()` 自動偵測近 20 個歷史交易日（`--gap-lookback-sessions 20`）低於 95% 覆蓋的缺口日期，依由新到舊優先修補全市場所有缺失四碼股（不受 `covered_days >= 60` 限制，每輪預設最多 `--gap-max-sessions 2` 日、`--gap-max-tasks 5000` 任務、`--gap-stock-limit 0` 不限檔數），並在 `severe_gap`（未四捨五入覆蓋率 `< 85%`）或指定 `--target-dates` 時套用 `same_day_only` 冷卻繞過（完整繞過可用 `--ignore-cooldown`）、回補成功後呼叫 `_clear_recovered_misses()` 清除舊 miss，且於單日 `>=50` 任務且 `>50%` 缺失的大規模中斷時抑制寫入 30 天冷卻以免污染後續修補；Phase 2 則維持原本 60 日漸進輪替與 `mainforce_history_miss` 30 天無歷史表日期冷卻。`backfill-mainforce.yml` 支援 `workflow_dispatch` 輸入 `stock_limit`（預設 `240`）、`target_dates`（逗號分隔 `YYYY-MM-DD`，嚴格 `< as_of`）、`gap_lookback_sessions`（`20`）、`gap_max_sessions`（`2`）、`gap_stock_limit`（`0`）、`ignore_cooldown`（`false`）與 `audit_only`（`false`），並上傳 14 日 `artifacts/mainforce-backfill.json` 與 Step Summary。`.github/workflows/backfill-kline-history.yml` 改為每週六 11:00 輪替 240 檔，對零進展 `partial_retry` 稀疏股設 21 天冷卻，使用 FinMind `TaiwanStockPrice` 把台股歷史往十年／約 2,520 根擴充。兩者皆僅在 `database_mutated=true` 時才上傳新 DB cache。六個 SQLite writer 共用 `market-database-writer` concurrency group，避免同時寫 SQLite；watchdog 不寫資料庫，所以不計入 writer 數。cache key 固定包含 `${{ github.run_id }}` 與 `${{ github.run_attempt }}`，所以同一 run 的 rerun 也不會撞 immutable key；以 `static-market-db-` prefix 還原最近快照。三個輕量與兩個回補 workflow 使用 `fail-on-cache-miss: true`，只有 deploy 可 cold bootstrap。成功後的 best-effort 清理會先留 7 份舊 SQLite cache，post-save 後總數約 8 份；Pages 快照以 `static-pages-dist-` 保存最近 3 份。不要移除 `actions: write`、清理步驟或其 `continue-on-error`，否則 cache 可能逼近 repo 10GB 配額。

每次成功完整部署會在 Wrangler 成功後保存 `frontend/dist` 為 `static-pages-dist-${run_id}-${run_attempt}`；快速 K 線／ETF 發布必須還原此快照、驗證 `_manifest.json` 的 1,800 檔、8358 四資產與既有 fallback gate，才可覆寫自己的 URL 並合併 manifest。快速發布不是完整匯出的替代品：K 線 patch 不重算 `/analysis`（前端於 `ChartAnalysis`／`Watchlist`／`Intraday`／`StrategyLab` 以 `assessStrategyDecisionDate()` 偵測 K 線日領先策略日時自動抑制可執行建倉並顯示「歷史訊號」），ETF patch 不重算策略；17:10 完整 deploy 仍是全站契約與 freshness 的權威。若 Pages 快照 cache miss 或基底已超出 gate，必須 fail closed，不可從空 `dist` 部署。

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

### 估值資料品質稽核與唯讀 `/api/data/status` 覆蓋摘要

`backend/services/data_quality.py` 另提供 `audit_valuation_data(db, *, as_of=None, record_audit=False)` 與 `latest_valuation_quality_audit(db)`：`record_audit=False` 時完全唯讀且相容 SQLite `PRAGMA query_only=ON`，並以遞迴 `_sanitize_json_finite()`（`allow_nan=False`）保護稽核輸出。`GET /api/data/status`（`backend/services/data_status.py`）亦為嚴格唯讀：

- `coverage` 與 `categories` 新增 `quarterly_eps`（含 `real_rows`、`pe_implied_rows`、`stocks_ge_4q`、`stocks_ge_16q`、`avg_quarters_per_stock`、`under_4q_stocks`、`shallow_eps_stocks`、`quarter_gap_stocks`、`source_counts`）、`monthly_revenue`、`monthly_pe`、`daily_market_valuation`、`stock_capital_snapshot`（含 `tdr_rows`）、`forward_eps_estimate`、強化版 `valuation_snapshot`（`status_counts`、`ok_stocks` 與曆法驗證 `latest_date`），以及 `valuation_audit` 與 `valuation_quality_audit`（稽核例外時乾淨 fail closed）。
- `stock_data_coverage()` 的 `etf_holder_count` 改以每檔 ETF 各自經曆法驗證的 `MAX(date)` 計算，避免單一較新 ETF 快照導致其餘 ETF 在覆蓋率統計中暫時歸零。

## 估值資料

估值頁 `/valuation` 使用：

- `quarterly_eps`：多源驗證單季 EPS——含 MOPS 5 年 20 季深度（`load_real_eps_mops`，連 4 空回應 WAF 熔斷）、永豐 DJ 季損益（`sinotrade_market_loader._parse_dj_quarterly_eps_html`，具表頭 `colspan` 展開與欄位校驗、`verify=True`）、FinMind（`_pick_eps_from_fs` 確定性優先序，排除 `停業`／`稅前` 與基本 EPS 中的 `稀釋`，取代舊 `.max()`），以及 12 組官方 TWSE／TPEx OpenAPI 產業模板（`OPENAPI_EPS_URLS`：`t187ap06_L_{ci,basi,bd,fh,ins,mim}` 與 `mopsfin_t187ap06_O_{ci,basi,bd,fh,ins,mim}`，`verify=True`）。OpenAPI 對 Q2／Q3／Q4 累計 YTD EPS 會扣除前 `1..(q-1)` 季已驗證非 `pe_implied` 單季值（任一前季缺失即拒絕寫入 `skipped_missing_prior`），且 `twse_openapi` 優先序低於 `mops`／`finmind`／`sinotrade`、絕不覆寫既有單季驗證列。舊版 `financial_loader._load_eps_by_per_quarter()` 已降級為不寫入任何列的 deprecated no-op（回傳 `0`），所有估值查詢路徑亦於 SQL 與 Python 雙層防禦排除 `source='pe_implied'`。
- `monthly_revenue`：最新公告月營收與 YoY，來源為 TWSE/TPEx OpenAPI（`verify=True`）；`load_latest_monthly_revenue()` 會自動呼叫 `_recalc_monthly_revenue_yoy(db)` 補算缺失 YoY。`_extract_revenue_signals()` 嚴格要求連續 12 個月且非過期（`MAX_REV_STALE_MONTHS=3`，套用次月 10 日法定揭露延遲）才算 TTM 營收，並於 `LIMIT 3` 前先過濾 `yoy_pct IS NOT NULL` 與有限值（跨距 `<= 4` 個月）。
- `kline_technical`：日 K；`full/bootstrap` 基線為每檔 1,280 根，獨立平日與週六回補再漸進擴至十年／約 2,520 根。
- `monthly_pe`：月均價除以當時嚴格連續 4 季 TTM EPS（`_ttm_eps_at()`、`build_monthly_pe()` 與 `_compute_monthly_pe_pit_in_memory()` 一致要求 `len == 4`、精確相鄰 `(year, quarter)` 且距最新法定財報季不超過 2 季），並具 PIT 邊界 `>35%` 原始 K 線除權／減資跳價隔離（`SPLIT_JUMP_THRESHOLD=0.35`，隔離 `ym <= jump_ym` 並輸出 `split_discontinuity_quarantined` 品質旗標）。
- `daily_market_valuation`（`db_migrations.py`：`PRIMARY KEY (date, stock_id)`＋`idx_daily_market_val_stock_date`）：每日 fail-soft 兩次呼叫同步（`sync_daily_market_valuation`，`verify=True`）自官方 TWSE `BWIBBU_ALL` 與 TPEx `tpex_mainboard_peratio_analysis`（四碼非 `91xx`，保留 `dividend_yield == 0.0` 及虧損股 `pb_ratio`／殖利率），提供附加 `pb_ratio`、`dividend_yield`、`official_pe` 與 `pb_reference`。
- `valuation_snapshot`：每檔最新估值快照（含 16 個預計算附加欄位與 `quality_flags`）。
- `stock_theme_cache`：精細族群與熱門題材 tag。
- `company_profile_cache`：每檔股票一筆 `profile_json`、`themes_json` 與來源狀態；固定 precedence 是 `curated` 第一方內容 → `official_website` 官網 metadata → 使用者提供且明標未逐檔覆核的 AI Stock Map 離線 `reference` → 既有 Yahoo `reference` 摘要 → `taxonomy_fallback`。API／UI 的 `profile_source_status` 合法值仍只有 `curated`、`official_website`、`reference`、`taxonomy_fallback`；AI 與 Yahoo 同屬 `reference`，要用 profile 內的 `reference_source`、`reference_notice`、`reference_verified=false` 區分，不能新增第五種狀態讓既有 consumer 失效。
- `kline_history_backfill`：FinMind 十年區間回補稽核，狀態為 `complete`、`full_range_complete`、`recent_listing_complete`、`partial_retry` 或 `failed`。候選先完成全市場未嘗試股票，再重試最舊的 partial/failed；已有完整區間或可證明近期上市的 cache，即使本輪 `loaded=0` 仍應標成相應 complete，而不是 failed。完成判定除首末日期外還要檢查有效交易日密度：20 檔以上的資料庫以每天至少涵蓋 `max(10, ceil(股票池 × 5%))` 檔的日期作為休市感知市場日曆，個股需覆蓋其中至少 80%；市場日曆太小、未橫跨完整區間或長區間本身過度稀疏時，退回至少 70% 平日的保守門檻。這不是強迫每股精確 2,520 根，但只有區間首尾少數幾根的 partial response 絕不可標為完成。
- `forward_eps_estimate`：自動發現與人工覆核的逐機構前瞻 EPS。
- `stock_capital_snapshot`：TWSE/TPEx MOPS OpenAPI 公開普通股數，供 P/S 與題材增量 EPS 使用；`sync_capital_snapshots()` 排除 `91xx` TDR 與 `industry_code == "91"`，`latest_capital()` 保留 `issued_common_shares`／`diluted_shares` 並附加可轉債稀釋上下文（`convertible_dilution_possible`、`active_convertible_bonds`、`convertible_bonds_outstanding_ntd`、`estimated_cb_conversion_shares`、`estimated_cb_dilution_pct`、`convertible_bonds`）。
- `catalyst_scenario`：新產品／訂單低、中、高假設；永遠獨立於自動推薦。

核准資料的 production authority 是版控檔 `backend/data/valuation_estimates.json` 與 `backend/data/valuation_catalysts.json`。資料庫可保存 `pending` 發現結果，但只有 JSON 同步進來的 `approved` 資料可以影響正式 API；`sync_curated_valuation_inputs()` 亦會在非空有效 JSON 前提下清理自 JSON 移除之舊 `approved` 列，同時保留 `pending` RSS 與 `rejected` 列。核准前必須確認公開來源同時指出股票、目標年度、具名機構與 EPS；不可保存付費報告全文。

維護順序在 `refresh_pipeline.ensure_valuation_inputs()`（`valuation_engine.py` 與 `valuation_inputs.py` 全面改用 `taipei_today()`，零 `date.today()`）：

1. `sync_curated_valuation_inputs()` 將版控核准資料同步到 DB（並清理已自 JSON 移除的 `approved` 列）。
2. `discover_forward_eps_candidates()` 從公開新聞 RSS 發現候選，只寫 `pending` review queue。
3. `sync_capital_snapshots()` 從 TWSE `t187ap03_L` 與 TPEx `mopsfin_t187ap03_O` 同步股本（排除 `91xx` TDR）。
4. `sync_daily_market_valuation()` fail-soft 同步官方 TWSE `BWIBBU_ALL` 與 TPEx `tpex_mainboard_peratio_analysis`（P/B、殖利率、官方 PE）。
5. `load_latest_monthly_revenue()` 同步最新公告月營收並自動重算缺失 YoY（`_recalc_monthly_revenue_yoy`）。
6. 偵測有效非 `pe_implied` 單季 EPS 少於 16 季（新上市依 `list_date` 動態封頂）、未更新到應已公告季度或仍含 `pe_implied` 列的股票，先以 fail-soft 5 年 `load_real_eps_mops(db, years=5)` 回補深度，再對剩餘缺口／過期／受汙染股票跑 `load_real_eps_sinotrade()`。
7. 以統一 `as_of = latest_kline_date(db) or taipei_today()` 呼叫 `build_monthly_pe(years=5, as_of=as_of)` 與 `rebuild_valuation_snapshot(as_of=as_of)`（`POST /api/valuation/rebuild` 採相同 `as_of`）；快照重建同時過濾 `monthly_pe.ym <= as_of_ym`、將 `cycle_bounds` 統一四捨五入至 2 位小數並清除下市／已移除舊列（`purged_stale`）。

`estimate_eps()` 的雙期共識與對稱前瞻規則：
- 雙期法人共識：Q1–Q3 獨立評估當年（`as_of.year`）與次年（`as_of.year + 1`）不跨年混池（`>= 3` 家核准推薦優於僅參考；兩年皆推薦時優先當年，僅次年達標時回退次年），Q4 僅評估次年；輸出 `horizon_years_ahead`、`horizon_type`、`horizon_label`、`forward_consensus_vs_ttm_multiple`、`alternate_horizons`。少於三家共識只顯示參考，不可推薦。
- 對稱下行感知與季節化：移除單邊上修棘輪，當多項獲利／營收收縮訊號同時成立（`downside_signal_count >= 2`）可下修為 `deteriorating_run_rate`／`downward_revenue_run_rate` 並標記 `earnings_deceleration`；連續 `Q1..Qk` 的 `ytd_annualized` 在具 `>= 2` 年完整正 4 季歷史時採歷史季度占比季節化調整；`revenue_adjusted` 倍數上限保守限制於 `[0.45, 3.0]`（`建材營造`／`生技醫療` 等 lumpy 產業 `[0.45, 2.0]`）；最新單季虧損（`latest_eps <= 0`）禁止累積正向加速訊號；非共識正前瞻模型（含 `ttm`）一律產出非退化區間 `0 < forecast_low_eps < forecast_eps < forecast_high_eps`。每個模型都回傳 `applicability`、`limitations`、`target_period`、`confidence` 與 `source_count`。

估值帶 v2.1 保留穩健六錨點契約，也不把 null 轉成 0：

1. 自身 PE 保留嚴格 4 季連續 TTM、排除分割隔離且 `0 < PE < 200` 的最近 60 個月，至少 20 個月（`MIN_PE_MONTHS = 20`）；`pe_percentile` 僅於 `band_metric == 'pe'`、`months_covered >= 20` 且 `ttm > 0` 時以當下 TTM PE 對照自身歷史 TTM PE 計算（否則為 `null`），同業前瞻 PE 分位另獨立置於 `peer_pe_percentile`。
2. 排序後移除頭尾各 10%，低端與高端各取 `min(10, max(4, 20%樣本))` 平均。
3. 在低高端間等距建立六個錨點；第 2 至第 6 錨點是五個檔位 boundary。
4. 自身不足時，以 `normalize_industry(COALESCE(NULLIF(TRIM(t.industry), ''), TRIM(s.industry)))` 正規化中文產業並建立**嚴格排除自身（leave-one-out，`tail_limit=None`）**同業池：正 EPS 優先用精細族群至少 8 家「其他」同業（`MIN_PRECISE_PEERS = 8`）的前瞻 PE，再退到原產業至少 12 家「其他」同業（`MIN_INDUSTRY_PEERS = 12`）。
5. EPS 非正時，使用同業 P/S：`價格 = 同業 P/S × (MOPS TTM營收千元 × 1000) ÷ 普通股數`。此時 `band_metric=ps`，`current_ps` 保存有限正倍數，且 `current_pe` 與 `pe_q1..pe_q5` 皆必須維持 `null`（SQL `list_valuations`、`get_valuation` 與 PIT 路徑一致）；不可混用千元營收與元市值。
6. 六個價格錨點四捨五入到 0.01 元後仍須全為正且嚴格遞增；否則退回資料不足，不得輸出 0–0 或重複 boundary。

狀態值維持 7 種：`ok_own_pe`、`ok_peer_pe`、`ok_peer_ps`、`no_eps`、`no_shares`、`insufficient_peers`、`no_price`（6 檔位 `TIERS` 不變）。每筆快照與 `/api/valuation`／`/api/valuation/{stock_id}` 另帶 `status_reason`、`band_source`、`peer_count`、六個 metric/price anchors JSON，以及 16 個預計算附加欄位：`fair_price`、`upside_to_fair_pct`、`current_ps`、`peer_pe_percentile`、`pb_ratio`、`dividend_yield`、`official_pe`、`market_cap_billion`（億元 = `TWD / 1e8`）、`revenue_avg_yoy`、`latest_eps_quarter`、`eps_quarters_count`、`eps_source`、`has_consensus`、`has_catalyst`、`quality_flags`（如 `short_history_peer_fallback`、`earnings_deceleration`、`split_discontinuity_quarantined`、`forward_consensus_vs_ttm_multiple`、`convertible_dilution_possible`）與附加 `pb_reference`（`own_history >= 20m` → LOO `precise_group` → LOO `industry` → `spot_only`，永不改寫 7 種 `status` 或 `pe_q1..pe_q5`）。

題材增量 EPS 公式為 `數量 × ASP × 匯率 × 公司承接比例 × 淨利率 ÷ 稀釋股數`。上詮 CPO/FAU 初始情境只根據公司公開量產時程設定研究假設；UI 必須同時顯示「非公司財測」與來源，且不得加進 `forecast_eps`。

原有公告與營收模型仍保留。API 會同時回傳自動推薦、TTM、公告季年化、營收動能與景氣上緣情境；每個情境都有自己的未來四季虛線指引與重算後價格邊界（全數套用 `valid_price_anchors()`，且 `get_valuation()` 與 `stock_analysis.py` `.valuation` 一致對齊 `valuation_snapshot.as_of`，同時 `pe_hist` 過濾 `pe < 200` 且 `ym <= as_of`、`rev_hist` 過濾 `date <= as_of`，個股 `/analysis` 頂層 `as_of` 仍保留 `bars[-1].date`）。每檔快照會保存：

- `forecast_eps`：估值帶使用的基準前瞻 EPS。
- `forecast_low_eps` / `forecast_high_eps`：保守與上緣情境，不應當作已實現盈餘。
- `forecast_method`、`forecast_confidence`、`forecast_signal_count`：模型可追溯性。
- `cycle_tier`：使用上緣 EPS 時的情境估值帶，須與基準 `tier` 分開解讀。

例如記憶體上行週期中，Q1 已公告 EPS 與月營收 YoY 會比落後四季 TTM 更快反映獲利；模型仍會在 UI 顯示情境區間與信心，不會把上緣值偽裝成公司指引或法人共識。

靜態匯出維持既有 3 組全市場估值資產（不新增任何 `/api/stocks/*` 檔案，且 `write_json()` 在主路徑與 fallback 路徑皆強制 `allow_nan=False`）：

```text
/api/valuation?sort=stock_id&direction=asc&limit=5000
/api/valuation/detail-index?quarters=8
/api/valuation/review-queue
```

動態後端 `GET /api/valuation`（`list_valuations()` 100% 唯讀、`PRAGMA query_only=ON`-safe；`'未知'` 檔位統一輸出 `tier_rank=None`，與 `get_valuation()`／PIT 等價並確保 `sort=tier&direction=desc` 維持 `NULLS LAST`）另支援選用篩選參數 `industry`、`precise_group`、`forecast_method`、`confidence`（空白正規化為 `None`）及 9 組擴充排序鍵（`fair_price`、`upside_to_fair_pct`、`current_ps`、`pb_ratio`、`dividend_yield`、`official_pe`、`market_cap_billion`、`peer_pe_percentile`、`revenue_avg_yoy`，皆 `NULLS LAST`）。前端 `/valuation`（`Valuation.vue`、`ValuationRiverChart.vue`、`ValuationInspector.vue`、`ValuationCompareTray.vue`、`valuationModel.js`）提供 60 個月歷史本益比河流圖與近 12 月營收 YoY 迷你圖、桌面凍結分欄／行動滑出抽屜與行動版位置膠囊、可展開 `計算明細／公式拆解` 與 `quality_flags` 標籤、6 組一鍵預設＋URL 雙向同步＋`+自選`、2–5 檔比較清單、具試算表公式注入防護（文字欄前導 `=+-@\t\r` 加前綴 `'`、保留負數數值）之 UTF-8 BOM CSV 匯出及可收合 `/api/valuation/review-queue` 覆核佇列；點選列時於動態模式讀輕量 `/api/valuation/{stock_id}`、靜態模式維持讀 `/api/stocks/{stock_id}/analysis#.valuation`。跨頁端 `ChartAnalysis.vue` 支援時變本益比歷史河流圖疊層（依模式顯示「本益比歷史河流」／「現行前瞻估值帶（穩健六錨點）」／「同業前瞻 P/S 估值帶」，移除舊「近五年 PE 分位數」文案）與強化估值卡，`Watchlist.vue` 整合 `/valuation?stock_id=...` 快捷連結及 null-safe `PE/P/S` 與 `合理價空間 %`。每檔台股只匯出 D/W/M K 線及整合 analysis 四個 JSON；ETF 頁靜態模式亦從 analysis 取 `.etf`（動態模式僅在 `/api/stocks/{id}/analysis` 回 404 時回退 `GET /api/etf/stock/{id}`，該端點回傳完整 13 鍵 `stock_etf_exposure()`），不可再建立 `/api/etf/stock/{id}` 與兩個 `/api/chip-strength/{id}` 冗餘靜態檔。Exporter 對每個 symbol 只讀一次最多 2,880 根日 K，再用與 API 相同的 aggregation 衍生 D360/W200/M120。策略回測只新增單一 `/api/market/strategy-lab` 全市場資產，不可改成每股 × 每策略檔案。這項 7→4 檔／股變更把約 1,974 檔市場的逐股資產從約 13,818 降至約 7,896，並保留 Pages 20,000 asset 餘裕。

ETF 頁的靜態契約包含不截斷的 `/api/etf/recommendations`（靜態匯出 `limit=0`；動態 API 預設 `limit=200`、`ge=1, le=500`）、單一市場級 `/api/etf/toolkit`、overview 全部／主動／被動、`flow-ranking` 的 1/5/20/60 個快照日 × 主動／被動、top holdings（既有預設主動 `/api/etf/top-holdings` 加上 **`+1` 全市場資產 `/api/etf/top-holdings?only_active=false`**，對應 `api_etf_top-holdings_only_active_false.json`；前端絕不送 `?only_active=true`）、daily changes，以及每個已追蹤 ETF 的一個 diff。`toolkit` 固定只增加一個 Pages asset，不得拆成每檔 ETF 或每個比較組合：`performance.items[]` 含最多五年的週末有效交易日 close／現金收益分配總報酬指數、以日曆錨定（`MAX_ANCHOR_LAG_DAYS=14`）＋三處對齊 `+45` 天緩衝（`HISTORY_CUTOFF_BUFFER_DAYS=45`）計算的 YTD/1m/3m/6m/1y/3y/5y 報酬（解決台股 ~1,215 交易日 `5y` 長期 `null`）、年化報酬，以及 price/total-return 各自的波動與 MDD；逐檔 `freshness` 不符合 expected date 時頂層與該列都標 `stale`／`資料待補`。YTD 必須以當年首根之前一根有效 close 為基準，沒有前根就維持 unavailable。`similarity.pairs[]` 由各 ETF 最新持股權重正規化後計算 weighted overlap，另附 cosine、持股集合 Jaccard 與前五大共同持股；共同持股 `left/right_weight_pct` 也是正規化權重，原始揭露值只能放 `raw_left/right_weight_pct`；`best_similarity_matches` 僅收錄 `quality=="ready"` 配對並優先排序同日配對。`dividend_calendar.items[]` 輸出完整涵蓋歷史官方除息／基準／發放日與現金收益分配（移除舊 90 日截斷、保留 `days_until_ex_date`／`source_url` 並加 `is_active`；前端以台北時區即時計算倒數），`coverage_by_etf[]` 才是逐檔完整性 authority；過往 `[first_date, last_date]` 區間內出現 `cash_distribution IS NULL` 會降級該 ETF `coverage_ready`（`total_return_unavailable_reason="missing_cash_distribution"`，不誤當 0 現金且不改寫 `coverage_by_etf`），數值溢位則降級為 `numeric_overflow`。`retirement_calculator.items[]` 與 `performance.items[]` 同步三態配息語意（驗證 0 配息：`dividend_data_status="ready"`、`has_trailing_distribution=False`、`distribution_events_365d=0`、`trailing_cash_distribution_twd=0.0`、`distribution_frequency=None` → UI 顯示「近 12 月無現金配息」，與「配息資料待補」區隔），CAGR 仍需至少三年且價格 current 才能自動填入，短樣本只作 reference 並保留 6% 預設。原始 K 線未調整分割，遇單日原始價格跳動超過 35% 或日曆中斷超過 14 日必須從最新界線重啟比較，不可把錯誤長期報酬刊出。只有該 ETF 在 `etf_dividend_coverage` 有 authority、同時存在於 sync state 精確 universe，且 coverage 完整包住該連續價格區間時，才能稱為 `cash_distribution_total_return`；否則是 `unadjusted_price_return`。`estimated_units_market_value_twd` 只是發行單位數乘最新收盤，不是官方 NAV/AUM。`etf_recommendations()` 以最新持股權重聚合成分股：多空觀點 35%、20 交易日動能 25%、偏多廣度 15%、分散度 15%、持股新鮮度 10%（依 `valid_kline_session_dates`／`classify_holding_freshness` 交易日落差判定：`0 -> current`、`<=2 -> recent`、`>2 -> stale`，並附 `holding_lag_sessions`），市場顯著偏空時另減 4 分；新增精確 5 因子 `score_breakdown`（`view`/`momentum`/`breadth`/`diversification`/`freshness`/`bearish_penalty`/`total`），0% 覆蓋時 `bullish_weight_pct`／`weighted_view_score`／`weighted_return_20d_pct` 回傳 `null` 而非 `0.0`。全 ETF 聚合（overview/recs/flow-ranking/top-holdings/daily-changes/stock_etf_exposure/preload_etf_exposure_by_stock/`stock_data_coverage`）統一以追蹤 universe 範圍過濾（`_has_twse_classified_etf_basic`／`_scoped_etf_ids`），`returns_20d` 加近期地板，投信名稱支援三／四字發行商（`_KNOWN_MULTI_CHAR_ISSUERS`／`_parse_etf_issuer`）與擴充 `_ETF_THEME_RULES`（純英數字詞採邊界比對），`etf_holdings_diff` 採權重降冪 tie-break 且無價回 `net_buy_value=None`，`stock_flow_ranking` 保留無價股數變動（`has_price`、可空 `total_value`），`daily_etf_changes` 取最大 `as_of` 與確定性排序，`load_etf_holdings` 具受控重試與同日舊列清理（`stale_rows_pruned`）。本機動態後端提供 `POST /api/etf/refresh-toolkit-job` 與擴充版 `POST /api/etf/ensure-history-job`（預設 `include_toolkit=true`、支援 `as_of`、當請求 ETF 100% 失敗時即使 `include_toolkit=false` 亦 fail-closed；前端 `EtfFlow.vue`「回補持股歷史」直接輪詢此 job）。`優先布局`／`分批觀察`／`中性配置`／`暫緩` 是相對盤面匹配層級，不是保證報酬；策略覆蓋低於 45% 或持股揭露 stale 必須顯示 `資料待補`。前端 `/etf-flow`（`EtfFlow.vue`、`EtfExplorerWorkbench.vue`、`EtfToolSuite.vue`、`EtfPerformanceChart.vue`、`EtfCompareTray.vue`、`etfWorkbenchModel.js`、`etfToolModel.js`）與 `ChartAnalysis.vue` 實作 A/B 對齊相似度（`alignSimilarityPair`）、以既有 `weekly_series` 繪製多 ETF 累積報酬走勢圖（零新靜態檔）、全部／僅主動重倉切換、常駐比較清單、URL 雙向深度連結（`?tab=&etf=&stock_id=&compare=`）、實質／名目退休提領與投入頻率切換、統一「張」單位與精確股數提示，同時維持 OCI Playwright smoke 錨點（`"ETF 探索工作台"`、`"盤面"`、`"績效"`、`"配息"`、`"退休"`、零 `.error`）及 `fetchToolkit`／`fetchTopHoldings` 延遲載入。回傳必須保留 `theme`、`score`、`action`、`confidence`、`freshness`、coverage、加權動能、偏多權重、前十大集中度、理由、風險與前五大持股，並明示 ETF 持股增減是經理人調整，不等同投資人申購資金流。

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

- `backend/data/industry_chain.json` v2：10 個 topics、83 個 segment、194 條明列有向 relation（無環 DAG）、明確 `pricing_power_level`、議價邏輯、瓶頸說明與海外龍頭（已移除無來源 inline 瓶頸因子）。除既有電子／AI 鏈，包含金融、運輸、生技醫療、綠能環工、機械自動化、資訊服務與基礎材料入口；CPO／矽光子鏈另拆出 `iii_v_optical_epitaxy`、`optical_active_components`、`silicon_photonics_pic`、`optical_engine_packaging` 四個角色節點，並保留 `semiconductor_analysis_verification`、`silicon_photonics_test_metrology` 測試驗證節點。`semiconductor_fabless` 仍是不可掛股票的抽象總覽；不得拿它代替 ASIC、MCU、電源管理等細分類。
- `backend/data/stock_segments.json`：個股多標籤歸屬（2026-12-27 起為 245 檔全數 verified curated 台股、365 筆 verified 環節歸屬，涵蓋全部 10 個 topics）。每檔均附第一方 `profile{positioning,summary,products,status,reviewed_at,sources}` 與 `product_role`、`confidence`、`review_status`、`sources[]`，可另加第一方 `themes[{name,status,confidence,note,sources}]`，並嚴格區分既有本業、已確認產品曝險與尚在驗證／放量觀察的題材。
- `backend/data/bottleneck_profiles.json`：高影響環節的結構瓶頸覆核檔。每筆必須完整提供供應集中度、認證／驗證摩擦、擴產時間與替代難度四項 ordinal 因子、覆核日期、信心與可點擊第一方證據；分數只使用固定級距，避免小數假精準。`load_industry_chain()` 會把它合併到 segment，API 同時回傳方法與來源。
- 未附來源的舊 curated 列預設 `confidence=0.65`、`needs_primary_evidence`；keyword fallback 為 `0.35`、`automatic_unverified`。`audit_industry_taxonomy()` 會產生待覆核清單（2026-12-27 全 curated 覆核後 curated review queue 為 0）。
- `industry_event`：漲價、降價、缺貨、擴產、庫存與需求事件，保存方向、來源、發布日、信心與新鮮度；超過 30 日仍可顯示但標為過期。
- `backend/services/industry_sources.py`：自動化來源白名單與禁止清單。財報狗、`ic.tpex.org.tw`、AI Stock Map 禁止排程爬取；自動分類應使用 data.gov.tw、TWSE/TPEx OpenAPI、MOPS 與允許的公司公開資料。使用者明確提供的離線 SQLite／JSON 快照可經人工執行的 read-only 產生器批次刊登，但必須走下述 `external_unverified` 隔離契約；這不是授權新增網路 crawler。
- `supply_chain_snapshot()`：依個股多 segment 組裝 `views[segment_id]`、`active_path`、`map_link`、結構化 `transmission[]`。傳導沿 relation 一至兩跳運算，必須回傳 path、confidence、as_of、sources；無資料時回 `insufficient`，不可冒充中性。
- `global_indicator_kline`：海外指標的完整日 OHLCV、名稱、市場、幣別、MA20/MA60 與最新趨勢分類（`strong_up/up/neutral/down/strong_down`）。首次或現存少於 240 根的代號使用 Yahoo `range=5y` 建檔，既有代號在每次 `daily` 更新時以 `range=6mo` 重疊 upsert，`full/bootstrap` 一律抓五年。此表成交量保留來源市場原生單位，不是台股「張」，不可套用 `data_quality` 的 x1000 修復。
- `segment_metrics` / `segment_news_signal`：族群營收 YoY、台股 20 日動能、龍頭趨勢與新聞摘要；新聞事件另正規化寫入 `industry_event`。
- `segment_capital_flows()`：從最近 5 個 K 線交易日計算各 curated segment 的法人淨買金額、成交額與資金強度。有效 membership 必須是 `source=curated`、`confidence>=0.8`、`review_status` 以 `verified` 開頭且至少有一個來源 URL；AI／TPEx `external_unverified` 列不得進分母或分子。`institutional_daily.buy/sell` 單位是股，`kline_technical.volume` 單位是張；淨買金額為 `股數 × 收盤價`，成交額為 `張數 × 1000 × 收盤價`。首頁熱力圖的同一股票可重複出現在多個環節，畫面必須保留此限制說明。
- `segment_signal_snapshot`：每個資料日、每個 segment 一筆綜合方向、分數、信心、訊號類型與驅動因子 JSON。來源是法人資金／成交額、20 日動能、營收 YoY／加速度、海外龍頭與 30 日內事件；少於兩個有效元件只能是 `insufficient`。`warm` 也會以 `scan_news=False` 重算並落庫，避免靜態部署的訊號永遠空白；`daily/full/bootstrap` 才額外掃描允許的新聞來源。
- `bottleneck_factors`：瓶頸分數只使用供應集中度、認證／驗證摩擦、擴產時間與替代難度四個明確因子，再疊加 30 日內缺貨、漲降價、擴產、需求事件、營收加速與海外指標。`structural_score` 上限 60、`cyclical_score` 範圍 -20 到 40；沒有結構因子時回 `insufficient`，不可因自由文字備註直接加分。`price_outlook` 可為 `rising`、`easing`、`latent`、`balanced` 或 `insufficient`。`audit_industry_taxonomy().bottleneck_coverage` 會列出 eligible、calibrated、evidenced、fully evidenced 與逐環節證據缺口；2026-12-27 基準為 82 個可呈現環節（83 個 segment 扣除 1 個 abstract）、40 個有結構因子、40 個有第一方瓶頸證據、38 個四因子均有來源支持，後續只能提高覆蓋率，不可用無來源推論填滿。API 的 `evidence_coverage` 會折減信心。

排程：`refresh_stock_themes()` 會 build taxonomy、重建 `company_profile_cache` 並執行 audit。公司網址的官方清單端點是 TWSE `https://openapi.twse.com.tw/v1/opendata/t187ap03_L`、`https://openapi.twse.com.tw/v1/opendata/t187ap03_P` 與 TPEx `https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O`；接著才抓各公司官網 title／description metadata。解析器依序接受一般 description、Open Graph、Twitter card 與 JSON-LD，支援 UTF-8、Big5／CP950 並拒絕明顯亂碼；`meta_desc` 少於 24 字仍視為待補，不可因抓到整頁 body 關鍵字就永久跳過。`daily` 最多處理 400 家，先選從未嘗試者，再按最舊失敗時間輪替；`full/bootstrap` 可刷新全部公司官網，`warm` 只用既有 cache 與 curated/reference/fallback。回傳 diagnostic 的 `descriptions_filled` 與 `cached_profile_descriptions` 用來確認本輪新增與目前可用描述數。官網請求失敗不得清掉既有 title／description；完全沒有可信摘要時也必須回傳 `taxonomy_fallback`，不能讓個股介紹契約消失。Profile precedence 固定為 curated → official website → AI 離線 reference → Yahoo reference → taxonomy fallback；curated／official 勝出時，AI 內容只能放在 `external_reference_summary`、`external_reference_notice`、`external_reference_snapshot`、`external_reference_classifications` 等分離欄位，TPEx 階層只放 `tpex_reference_classifications` 與其 total/more count。這些 reference 欄位保留於 `company_profile_cache` 與個股 `/analysis`（`/chart`），而 `/api/market/supply-chain-map`（`supply_chain_map_payload()`）僅投影已驗證 curated 股票（`source=curated`、`confidence>=0.7`、`verified*`、具來源 URL）並於地圖投影中剔除 `external_reference_*`、`tpex_reference_*` 與 `market_narrative_watch`，不新增靜態 URL 或資產。`daily/full/bootstrap` 另跑海外指標、segment metrics 與事件更新。平日 17:10 及週六 09:30 都會輸出 audit，外部來源失敗保留既有快照。靜態匯出只有 `/api/market/supply-chain-map` 與 `/api/market/stock-index` 兩個市場地圖／搜尋資產；每檔台股 `/analysis` 內嵌個股 supply chain、profile 與 themes，不建立每題材／每關係檔案。海外上市領先股（排除 `market=TW` 重複代號及 `COMEX` 期貨）各匯出 D/W/M 三個 `/api/stocks/{symbol}/kline` 檔，不匯出籌碼、ETF 或 `/analysis`，仍須連同台股四檔／股守住 Pages 20,000 檔上限。

前端首頁直接讀 `/api/market/supply-chain-map` 顯示五日法人資金／20 日動能熱力圖，並與 `/api/dashboard` 組合今日訊號；不要另建首頁專用快取。`/industry-map`（`IndustryMap.vue`、`IndustryFlowGraph.vue` 與前端防禦濾器 `frontend/src/utils/industryMapFilter.js`）只顯示已驗證 curated 股票與第一方題材，不再顯示任何覆核／候選徽章或外部參考區塊；桌面使用 Vue Flow + Dagre，節點是可操作的細分 segment（自動跳過抽象節點），不是公司或抽象總覽，並可切換供應鏈／資金熱度；右側顯示公司 profile、題材成熟度、來源、瓶頸分數、四項結構因子與價格展望。手機不掛載 Vue Flow，改用上中下游清單，避免隱藏畫布仍初始化造成警告。K 線、關鍵分點、自選股、估值與 ETF 個股查詢共用 `StockSearch.vue`，實際 API 與 route 一律仍傳股票代號。

分類覆核範例：`3163` 波若威主分類為 `fiber_optic_components`，不是 `networking_ic`；`3558` 神準為 `networking_equipment`；`8086` 宏捷科為 `compound_semiconductor_foundry`；`2455` 全新為純 III-V MOCVD 磊晶（`iii_v_optical_epitaxy`），不是 `led_epitaxy`；`3228` 金麗科為 `mcu_embedded_ic`，不可掛在抽象 `semiconductor_fabless`；`6217` 中探針是 `connector`，不是 PCB；`8210` 勤誠與 `2059` 川湖是 `server_chassis`；`3044` 健鼎是 `pcb`／`hdi_pcb`，不是 EMI 遮蔽；`2397` 友通是 `industrial_pc`；`2413` 環科是 `inductor`／`power_supply`；`6139` 亞翔是 `cleanroom_facility_engineering`；`6277` 宏正是 `kvm_datacenter_management`。`6830` 汎銓、`3289` 宜特、`3587` 閎康主分類為半導體分析驗證，三家均具第一方矽光子／CPO 檢量測證據（`3587` 依 `matek.com` 2026-07-12 矽光子 PIC／IL 分析檢測平台公告納入 `silicon_photonics_test_metrology`），`6223` 旺矽與 `6515` 穎崴也有第一方 CPO 測試證據。`2360` 致茂以公司產品／新聞證據歸入 `semiconductor_equipment` 與 `silicon_photonics_test_metrology`；`3711` 日月光投控以官方矽光子、光學實驗室與 CPO 封裝資料歸入 `semiconductor_osat`、`cpo_optical` 與 `silicon_photonics_test_metrology`。CPO 細鏈另以第一方資料修正 12 檔：`3081` III-V 磊晶、`3234` 光主動元件／光模組／耦光、`3265` OSAT／矽光子封裝、`3450` OSAT／光模組／光引擎、`4971` III-V 磊晶、`4977` 眾達-KY 光收發模組 + CPO ELSFP（`pcltech.com`，`verified_theme_not_revenue`，不可錯用 `centera-photonics.com`）、`4991` 化合物代工／光主動元件、`6257` OSAT／矽光測試（明確不是光收發模組）、`6442` 光纖元件／光主動元件／CPO、`6451` 光模組／光引擎、`6588` 光學濾光片／CPO 研發、`6715` 連接器／AOC。`3363` 上詮的 CPO/FAU 為 `qualification_and_ramp_watch`。`3481` 群創保留 `display_panel` 主分類，FOPLP／先進封裝與 TGV 玻璃基板為次分類，TGV 也標記 `qualification_and_ramp_watch`；這些未實現題材可作機會觀察，但不可直接寫成已貢獻主要營收。櫃買產業價值鏈網頁不得加到排程抓取。自動二次分類只能讀可用的 `meta_desc`，並要求既有規則中的 silicon photonics、optical transceiver／communication、fiber optic、400G／800G 或等價中文詞；CPO、PIC、optical engine 等 verified 曝險仍須 curated 第一方證據。泛稱 `optical` 或整頁導覽文字不足以把公司掛入光通訊鏈。

2026-07-14 起，使用者明確授權將其提供的 AI Stock Map 與 TPEx 產業離線快照大量刊登為「外部參考，未逐檔覆核」，保留於 DB `stock_segment_map`、`company_profile_cache` 與個股 `/chart`（不進入 `/industry-map` 顯示或 verified／curated 訊號門檻）。AI reference 產業候選固定 `source=aistockmap_reference`、`review_status=external_unverified`、`confidence<=0.55`、`sources_json=[]`、`is_primary=0`；它永遠不是 core primary。`build_stock_segment_map()` 必須先保留 curated／既有 keyword taxonomy primary，再只為完全沒有 curated rows 的股票附加 AI candidate；curated 與 AI core rows 的股票集合不得重疊。Curated 股票的 AI 標籤仍可在 `company_profile_cache` 的 `external_reference_classifications` 保存，不可複製進 core `stock_segment_map`。`sync_precise_group_from_primary()` 必須排除 `aistockmap_reference`，AI 不得改寫 `stock_theme_cache.precise_group`，因為該欄位會進估值同業選擇與篩選族群。

Per-stock supply chain 只把非 display-only membership 當 formal segment。沒有正式 primary 時，active primary 必須是 `unknown`／原 taxonomy fallback，不得按 AI candidate 排序挑一個替代。AI candidate view 可供使用者切換查看位置，但固定 `reference_only=true`、`signal_eligible=false`，且 `metrics={}`、`events=[]`、`global_leaders=[]`；`transmission_for_stock()` 與 chokepoint 必須先剔除所有 display-only candidates。TPEx reference 只保留原始產業階層標籤，不直接寫入正式 segment membership。兩者都不得進 `themes_json`、策略題材加分、歷史標籤／回測、估值、segment 資金流、`segment_signal_snapshot`、瓶頸評分或 evidence coverage。要升格為 curated，仍必須逐檔取得第一方來源並寫入 `stock_segments.json`；例如既有矽晶圓、玻纖布、導線架、載板與上述 CPO 修正仍維持 verified 路徑。`5483` 中美晶保留 `green_energy_environmental` 主分類，其 `silicon_wafer` 仍維持 `holding_exposure_only`、`confidence=0.78` 集團持股曝險，不可納入資金流或綜合訊號。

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
- `DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT`：應用程式本機預設 `24`；正式 Pages deploy 明確覆寫為 `0`，所以 `daily/full/bootstrap` 的發布 critical path 都不做歷史分點補抓。獨立 `backfill-mainforce` workflow 週三 22:20 的 CLI batch 是 `60`，週日 02:20 是 `240`（Phase 1 先自動修補近 20 日全市場缺口，Phase 2 跑 60 日輪替並具 `mainforce_history_miss` 30 天冷卻），手動 dispatch 可覆寫。
- `DATA_REFRESH_MAINFORCE_PROBE_STOCKS`：可選逗號分隔代號清單，覆寫永豐最新分點批次前探測的指標股，預設 `2330,2317,2454,2308,8358,3293`（批次達 20 檔或明確指定 `probe_before_batch=True` 時自動啟用）。

免費來源是永豐金證券公開的最新頁 `zco_{stock_id}.djhtm` 與指定日 `zco.djhtm?a={stock_id}&e=YYYY-MM-DD&f=YYYY-MM-DD`。解析券商連結時必須優先取 `b=` 分點代碼（含 4 碼原文與 `00XX...` UTF-16BE hex 解碼，如 `0039004200320051` → `9B2Q`），僅在缺少 `b=` 時才回退 `BHID=` 總公司代碼，否則同券商不同分點會被合併成同一筆並壓低實際有效分點列數。它是第三方公開買超／賣超券商排行，不是 TWSE／TPEx 官方免費全量分點 feed，也沒有 API SLA；HTML 變更、排行不含全部分點或歷史頁缺資料都要明示 coverage。TPEx 人工券商 CSV 只作備援與交叉檢查，不得自動繞過人機驗證。前端關鍵分點頁只把有覆蓋的結果當成訊號，並標示隔日沖與歷史不足；不能把沒有分點歷史誤讀成分點為中性。

回補達標日數是 `min(60, 該股在回補日曆視窗內的有效 K 線交易日數)`。近期上市股沒有不存在的上市前歷史；若已覆蓋全部有效交易日就視為暫時完成，避免每輪重選並排擠其他股票。

**2026-12-22／12-23 歷史分點缺口事故與修復 Runbook**：PR#55（`931c606`）修復 `BHID=` 分點合併前，12/22–12/24 `refresh-mainforce-latest.yml`（`51102528380`、`51373964643`、`51617727403`）因 ~106–131 檔落於 8 列門檻下而失敗且未保存 cache；當時的 `backfill-mainforce.yml` 只挑 `covered_days < 60` 的 ~25–41 檔低歷史 IPO 股，導致 12/22 僅 38 檔、12/23 僅 29 檔（同類根因亦留下 12/08=30、12/09=28、12/14=31 缺口），而 12/26 deploy（`51972154148`）只補了 12/24、12/28 `previous_session_catch_up` 只檢查 `baseline_dates[0]`（12/24）。現已於 `data_quality.audit_mainforce_history_coverage()`（`database_status()` 與 `refresh_daily_stage.py` 非阻擋 Step Summary）全面顯露歷史缺口，並於 `scripts/backfill_mainforce.py` Phase 1 優先全市場補齊。合併至 `main` 後的線上補救步驟（絕不可合併前執行）：
1. 唯讀盤點（不寫 DB、不存 cache）：`gh workflow run backfill-mainforce.yml --ref main -f audit_only=true -f gap_lookback_sessions=20`
2. 修補 12/22 與 12/23（約 3,824 筆請求，~5–7 分鐘）：`gh workflow run backfill-mainforce.yml --ref main -f target_dates=2026-12-22,2026-12-23 -f gap_stock_limit=0 -f ignore_cooldown=true`
3. 若步驟 1 確認仍有較早缺口，補跑：`gh workflow run backfill-mainforce.yml --ref main -f target_dates=2026-12-08,2026-12-09,2026-12-14 -f gap_stock_limit=0 -f ignore_cooldown=true`
4. 從已補齊 DB cache 重建靜態分析與 5 日分點／策略快照：`gh workflow run deploy-cloudflare-pages.yml --ref main -f refresh_mode=warm`
本機等價指令為 `SCHEDULER_ENABLED=false ./venv/bin/python scripts/backfill_mainforce.py --audit-only --fail-on-gap` 與 `--target-dates 2026-12-22,2026-12-23 --gap-stock-limit 0 --ignore-cooldown`（在 OCI 主機上必須透過 `oci_pipeline.py`／systemd candidate 執行，絕不可直連 `db/current`）。

**2026-12-28 來源尚未發布與快取遺失事故**：`refresh-market-close.yml`（`52235328488`）於 TPEx 仍回傳 `2026-12-24` 時連續跑了兩輪 35 日抓檔；`refresh-mainforce-latest.yml`（`52256401451`）好不容易通過 1,955 檔 K 線與 1,791 檔法人驗證，卻未探測就對永豐發出 1,955 次請求（1,943 檔回傳 12/24），失敗退出後連帶丟失已驗證 K 線與法人；接著 17:10 `deploy-cloudflare-pages.yml`（`52264096152`）從舊快取重打 35 日造成 TPEx 11+ 次逾時、K 線停在 1,081 檔，仍白跑 7+ 分鐘才在 exporter 失敗。對應防護為：TWSE/TPEx 與永豐 6 檔前置探測（不通過不發批次、通過零重複沿用）、`_TPEX_HTTP_SEMAPHORE(2)` 與暫時性重試、`_KLINE_UPSERT_SQL` 正值防降級、`selective_market_target_fetch()`、`run_refresh_pipeline(..., fail_fast_on_production_freshness=True)`，以及上述三條 workflow 的驗證 DB checkpoint 保存（保留 `exit 1` 失敗訊號）。

上市法人來自 TWSE，**上櫃法人必須同時由 TPEx `dailyTrade?type=Daily&sect=EW` 載入**。`public_data_loader._fetch_tpex_institutional()` 會拆成外資、投信、自營自行買賣與自營避險四列（並受 `_TPEX_HTTP_SEMAPHORE(2)` 與 2 次暫時重試保護）。若金居等上櫃股沒有法人，先檢查此 endpoint，不要只查 TWSE。

分點分類與分數的限制：

- 摩根大通、摩根士丹利、美林、瑞銀、花旗、野村、高盛等只標為「外資券商通道」，不等同外資帳戶本人。
- `events < 8` 不可列為關鍵；分數用 `events / 12` 收縮，UI 同時顯示 confidence。
- API 回傳 `recent_5d_net`、`recent_20d_net`、`latest_activity_date`、`latest_net`，並另列 `recent_buying` / `recent_selling`，讓賣方不會因累積淨賣而被整列排除。
- 每個前 20 名分點另附最多 60 筆 `history[{date,buy,sell,net}]`。靜態匯出直接放在既有 `/api/stocks/{stock_id}/analysis`，不要建立「每檔股票 × 每個分點」的新檔案，否則會超過 Pages 20,000 asset 限制。
- `recent_battle` 使用最近 5 個實際交易日，不用日曆日近似。單方強度為「50% 淨額占全股五日量能 + 35% 關鍵度×樣本信心 + 15% 主導分點集中度」，最後乘以五日分點資料覆蓋率；覆蓋少於 3 日必須回傳 `winner=insufficient`。
- `/chart?stock_id=...&branch_id=...` 會把該分點的日別淨買賣疊在日 K；型態 markers 與分點 markers 必須分開保存再合併，清除型態時不可連分點標記一起清掉。
- 投信作帳與疑似認賠壓力由 `institutional_behavior.py` 判斷，條件、成本估法和季底窗口都要保留在 payload，不能只輸出一句沒有依據的 AI 文案。

ETF 持倉由 `stock_etf_exposure()` 加入個股 `/analysis` payload，包含持有 ETF、權重、最近增減、`recent_exits`（9 欄完整清倉紀錄）、`exited_etf_count`、`selling_etf_count`（含完全清倉）與合計方向。只有一期快照時必須回傳 `signal="insufficient_history"` 且 `net_change_shares=None`（無持倉與無退場時 `signal="none"`、`net_change_shares=0`），不得把整個持倉誤算成當日買超；`stock_etf_exposure()`、`preload_etf_exposure_by_stock()`、`empty_etf_exposure_payload()`、`build_stock_etf_exposure()`、`stock_analysis.py`、`stock_analysis_fallback_payload()` 與 `scripts/export_incremental_static.py --kind etf` 必須維持嚴格 1-to-1 dict 等價。

ETF 獨立排程使用 `scripts/refresh_etf_stage.py`：每次先同步 TWSE 清單，再抓全部國內主動式及規模前 30 的國內被動式 ETF；只有 cache 少於兩個快照日時才匯入公開 GitHub 主動式歷史。持股完成後，`refresh_etf_price_history()` 用 TWSE `STOCK_DAY` 補非四碼主動 ETF（cold cache 從上市日、最多五年並含 `+45` 天 `HISTORY_CUTOFF_BUFFER_DAYS=45` 緩衝；既有 cache 重疊 65 日；不足的被動 ETF 只先補 400 日），成交股數仍換算成張並只保存完整正 OHLCV；fetch 有寫入不代表成功，必須另通過 exact target date/90% universe gate。`load_etf_dividend_calendar()` 一次抓取 ETF e添富年度清單（同樣對齊 `+45` 天緩衝）並只保存追蹤 universe，寫入 `etf_dividend_calendar`、逐檔 `etf_dividend_coverage` 與 `etf_dividend_sync_state`；不得改抓 xiaoyu、CMoney 或用 ETF 名稱推估配息日，也不得用全域 coverage 讓未包含在本次 universe 的新 ETF 自動變成 covered。`load_etf_holdings()` 收到顯式 `etf_ids` 後不得再次依 active flag 縮小清單，並含受控瞬時重試與同日舊列清理（`stale_rows_pruned`）。驗證以本輪 requested/loaded、兩個交易日內揭露率（`valid_kline_session_dates`／`classify_holding_freshness`，`recent_disclosure_max_lag_sessions=2`）與 active/passive 分布為準；MoneyDJ 某檔延遲應標成近期或 stale 並降分，不可把舊日期覆寫成 target。完整 `daily` 也使用同一個 active + passive 30 universe，並由 production exporter 對 price/dividend 證據再 fail closed，避免 17:10 又把 ETF 範圍退回只有主動式或發布舊價。

2026-09-22 官方 ETF 配息來源故障排查：GitHub-hosted runner 對 `wwwc.twse.com.tw` 可能回 `RemoteDisconnected`，使刷新報告顯示 `ETF dividend coverage gate failed: 0/52`，即使股價與持股已成功。配息抓取最多四次，依序嘗試證交所 `wwwc.twse.com.tw` 與 `www.twse.com.tw` 上完全相同的機構投資人配息清單，成功報告及逐檔 authority 要記錄實際網域。兩個網域都失敗、版型不可解析，或來源筆數／ETF 數／既有資料保留率不足時，仍保留舊快取並讓正式匯出失敗；不得以舊快取冒充本次新鮮成功。官方頁面兩個網域都經實際 HTTP 200 與同一 parser 驗證為 1,309 筆、117 檔（2021–2027 查詢窗）；部署仍須在 runner 上重新證明完整 gate。

## 技術型態母快取

正式站沒有動態 FastAPI，所以 `/api/screen/pattern-rankings` 採一次全市場運算、資料庫保存、瀏覽器即時篩選：

1. `pattern_ranker.py` 以最新 K 線建立 `min_volume=0` 的每型態前 200 名母排行。
2. `scripts/export_static_api.py` 只匯出 canonical URL：`top_n=200&force=false&min_volume=0`。
3. `PatternRankings.vue` 依成交量、週期、方向在本機即時過濾並重新排名前 20。

不要再為 `min_volume=500/1000` 各建一個 URL；任意門檻都應讀同一包母排行。若前端要顯示超過前 20，需同步提高母排行與靜態檔大小並重新驗證 Pages 資產限制。

`backend/services/entry_signal.py` 是自選股快速建倉的統一模型，輸入包含：前瞻估值、MA20/乖離、成交量、近 8 日法人、ETF 持有數、關鍵分點與分點覆蓋。輸出包含可解釋分數、分批掛價、風險停損、理由與風險旗標。靜態站匯出 `/api/market/entry-signals?limit=5000`，自選股清單則只儲存在使用者瀏覽器 localStorage；這是完全免費靜態架構下的預期行為。

## 策略實驗室與回測快照

`backend/services/strategy_lab.py` 建立量價突破、布林窄帶、月線拉回、地板反轉、高檔轉弱、報酬持續性動能、signed-volume 延續，以及上升趨勢短線超跌與年度高點附近趨勢九個家族，保留公開規則基線、預先定義的條件過濾與出場版本。Model v9 新增兩個假說的 base/strict 版本、獨立的樣本外成本壓力與年度穩定度診斷；這不是獲利保證。新家族收盤後訊號只給 `wait_entry_open`，不能拿未知的隔日開盤價造 entry/stop/target。20 日時間出場＋災難停損版本沒有固定停利或移動停利，既有多方版本使用 bracket＋達 +8% MFE 後自次根 K 棒生效的移動停利（停損上移至 max(原停損, 進場價 +1% 保本下限, 區間高點回撤 7%)）。高檔轉弱避跌版本明確使用 `avoidance_horizon`：只衡量固定觀察期避跌效益，不模擬放空或輸出 trailing policy。完整方法、成本與欄位契約見 `docs/strategy-backtest.md`。

規則參考只取自 payload `sources` 所列公開文章，交易成本則以 TWSE 與財政部官方頁為準；這些網頁不是每日自動抓取的市場資料來源。匯出階段會在 valuation/review queue 之後先建立 `/api/market/strategy-lab`，再把 `stock_decisions` 傳給 entry signals 與逐股 analysis，順序不可顛倒。

- 訊號在 `t` 日收盤後成立，只能用 `t+1` 開盤成交；不可退回同日收盤回測。
- 多單扣買賣各 0.1425% 手續費、賣出 0.3% 證交稅及每邊 10 bps 滑價；同根 K 棒停利停損採停損先發生。
- 指標同時呈現 Wilson 95% 勝率區間、扣成本平均／中位報酬、Profit Factor、MDD、MFE/MAE、逐年、景氣 regime 與 expanding-window 下一年樣本外結果；family payload 另列只由每折實際選中版本組成的 1／3／5／10／20 日 OOS 診斷，不能混入未選版本。每個測試年只能使用 1 月 1 日前已出場的交易選版本，跨年未完成交易不可洩漏到訓練集。
- 多年結果只代表可由 K 線重建的技術基線。`daily_chip` 目標 60 個交易日、法人與 TDCC 的實際覆蓋另列，缺資料是 unknown，絕不能用零或法人代理冒充分點歷史。
- 研究特徵會在「相鄰 K 棒日曆間隔超過 14 日」或「未調整單日絕對報酬超過 35%」處切段，切段前後的報酬、rolling 指標、訊號、回測標籤與市場 breadth 不得串接；界線後不足 20 根或最新有效 K 棒落後 `as_of` 超過 7 日時，該股 `research_quality.status=quarantined`。原始 D/W/M 圖仍顯示資料庫真實 OHLCV，不能為了回測而改寫、平滑或刪除圖表 K 棒。
- 每檔 `stock_decisions` 都有 `market_view` 偏多／偏空方向。經 M2b 十年嚴格 walk-forward（`2,175` OOS 日、9 個曆年、`M = 289` 全域多重檢定）實證通過升級門檻，`market_view` 方向核心改採 **30% 年度高點接近度（`annual_high_proximity`）＋70% 低波動防禦（`volatility`）**（`mv_low_vol_only_v1`，對應 1.00 總權重預算中的 `0.27`／`0.63` 搭配 `0.10` `theme_opportunity`，保留 `MODEL_VERSION = "open-data-strategy-research-v9"` 並於 `_strategy_source_watermark()` 寫入 `market_view_calibration` 自動失效舊同日快取；5d OOS RankIC `-0.0407 → +0.0830`、IC-IR `-0.2969 → +0.3896`、`ic_t = +18.170`、`Q5−Q1 = +0.444%`、`9/9` 正年、`FDR q = 0.000000`、`DSR = 1.0000`）；缺少可用因子時從分母移除、絕不補零。有來源的未實現題材不應只因尚未貢獻營收就被刪除；應按 confirmed／qualification-and-ramp／market-narrative 狀態保留，並只作最多 10% 的 current-context opportunity tilt。它不進歷史回測、不代表機率或已實現營收，也不能繞過 evidence/chip/integrated veto。沒有 active signal 時，偏空個股監看高檔轉弱，偏多個股按自身相對動能／趨勢監看持續性動能、突破或回檔，不得再由全市場 bear regime 把幾乎所有股票一律標成地板反轉。
- 被研究品質隔離的股票仍維持偏多／偏空畫面契約，但只能是低信心觀察：不使用異常技術分量、不套題材 opportunity tilt，不得輸出 entry／stop／target，且 UI 必須顯示 `research_quality` 原因。正式寬版匯出若發現隔離決策仍帶有效進出價或高信心，必須直接擋下，不能以全市場 1% fallback 容錯放行。
- 多方技術訊號還要通過近 5 日分點淨買、TDCC 小額戶數下降、TDCC 總戶數下降三項近期閘門；必須三項全過，否則是 `wait_chip_confirmation`。布林窄帶基線保留公開條件：前一日帶寬 <5%、月線日斜率至少 0.4%、收盤突破上軌。
- 近 5 日分點與近 2 日投信同時轉賣是出場 veto，entry signals 會改為避開／減碼。投信持股 >15% 因缺少可稽核長期持股比例 authority，必須維持 unavailable，不能從買賣超反推。
- 今日訊號使用最近 walk-forward fold 選出的 variant，不是固定 optimized variant。只有樣本外至少 30 筆、扣成本淨期望 >0 且 PF>1 才可執行；若沒有任何虧損交易，PF 以 null 表示無限大，只有 `win_rate_pct=100` 且其餘門檻都通過時才視為通過 PF 分支。否則 `wait_backtest_evidence`，不得輸出進場／停損／目標。這個 evidence veto 優先於建倉分數與近期籌碼通過。
- `strategy_lab_snapshot` 以 `as_of`、`MODEL_VERSION` 與 K 線／分點／法人／TDCC `source_watermark` cache；watermark 包含列數、日期、rowid 及數值／加權總和，原列覆寫也會失效。靜態 exporter 在 refresh 後必須再以 `force=True` 重建一次，不可為省數分鐘移除。
- canonical API／static URL 是 `/api/market/strategy-lab`。`stock_decisions` 每檔一筆，嵌入 entry signals 與既有 per-stock analysis；`current_signals` 只列當日有效觸發。
- 發布閘門要求九個指定 family ID 全數存在，且大型市場至少四個 ready variants、四個各自具有至少 30 筆樣本的不同家族，以及至少一個通過 n≥30、扣成本淨期望 >0、PF>1 的多方家族。`stock_decisions` 缺口與無效 `market_view` 缺口各自不得超過 `max(5, ceil(股票數 × 1%))`；重複／insufficient 家族不可湊數。2026-07-13 正式 cache 唯讀驗證有三個多方家族通過後，`strategy_lab_actionable_long_family_count` 才從 manifest 監控值升為硬閘門；未來退回零會阻止部署，不可用降低 evidence 門檻修復。
- `strategy_lab_family_ids` 在 full manifest 內保存排序後的九個精確 ID，後續 ETF／K 線增量 patch 必須保留它；Oracle v9 新候選部署同時比對 manifest、model version 與 `/api/market/strategy-lab` 實際資產，五日驗收則檢查 full run 複製的品質證據。`strategy_lab_family_count` 仍是樣本數達標的 ready 家族數，不是總家族數；Oracle 原有 ready≥7 閘門保持不變，不能因新增兩個研究假說而降低。v7 舊站只能在 exact-hash rollback、封存來源 bootstrap，或首個 v9 full 成功前的增量 K 線／ETF 過渡期沿用；過渡要求缺少 v9 ID 欄位、原始 v7 model version 及精確七家族資產，不能把任意舊／壞資料偽裝成相容。新 full 與五日驗收都不可沿用舊七家族。
- Strategy Lab v9 現含 9 個既有家族、28 個預先宣告版本（保留所有 `_base` 與 `trend_filtered_reversion`/`annual_high_proximity` 各 2 版契約；修正 `boll_squeeze_confirmed` 帶寬與月線斜率矛盾並新增 6 個趨勢持有／短線警示版本）。`bracket_trailing` 移動停損改於 `+8%` MFE 後自**次根 K 棒**生效並設 `+1%` 損益兩平保護底線（避免同根高→低假性洗盤與保證虧損）；冷卻期改為僅在實際進場時消耗（不因漲停鎖死／隔離略過而消耗）；`build_strategy_lab_payload()` 修正讀取 `company_profile_cache.themes_json`（而非不存在的 `payload_json`）。`summarize_trades()` 與 OOS 家族新增 Petersen (2009) 出場日群聚穩健 `daily_t_stat`（符號永遠與交易平均報酬一致，杜絕同日停損 Simpson's Paradox）、等名目 `1/(H·k̄)` `sleeve_max_drawdown_pct`（`equal_notional_exit_cohort_sleeve`，消除單筆停損權重失真並保留舊 `max_drawdown_pct` 相容性）、`avg_win_pct`/`avg_loss_pct`/`payoff_ratio`/`exit_day_count`/`avg_holding_days`，以及僅由 OOS 選中折計算的 `families[].by_regime`、`families[].exit_breakdown`、`robustness.cost_stress_pass` 與 `current_signals[].technical.median_turnover_20d_million`；`_robust_selection_score()` 採用 `sleeve_max_drawdown_pct`、跨年一致性與 `n/(n+60)` 經驗貝氏縮減（移除壓抑正偏態動能的勝率懲罰）。
- 策略變更合併前由 `.github/workflows/validate-strategy-research.yml` 對最新正式 cache 做唯讀全市場重算。workflow 先查 repository default branch 最新 `static-market-db-` exact key，再只用 `actions/cache/restore` 還原，避免誤讀 feature-branch cache；把 DB／WAL／SHM 複製到暫存目錄後執行 `scripts/export_strategy_research.py --min-stock-count 1800`。腳本以 SQLite `mode=ro`＋`query_only` 呼叫 `build_strategy_lab_payload()`，不讀／寫 `strategy_lab_snapshot`，並沿用正式 exporter 的 `validate_strategy_lab_payload()`。輸出 14 日 compact/full JSON artifact；不得加入 `static-market-db-`／SQLite cache save、Cloudflare／市場資料 secrets、Wrangler、外部刷新或 `market-database-writer` concurrency，Python dependency cache 不在此限。失敗時先下載 artifact 比 family evidence、decision／market-view coverage 與 database `unchanged`，不要把這個研究 workflow 改成部署流程。
- **M1 點時（PIT）防前瞻硬化（預設行為不變）**：10 個服務均已提供選用 PIT 參數與法定揭露延遲保護——`screening_engine.py`（`screening_triple_confirmation(..., pit_strict=True, group_map=...)` 套用月營收次月 10 日與季報 EPS Q1 5/15／Q2 8/14／Q3 11/14／Q4 次年 3/31；`screening_rising_storm`／`screening_high_risk` 傳遞 `strict_recency`／`strict_pit`（`high_risk` 固定 `required=3`），`screening_seven_factors`／`generate_signal` 傳遞 `strict_recency`）、`screening_bulk.py`（`strict_recency` 強制同日、`strict_pit` 對 TDCC 採 `< as_of`）、`pattern_ranker.py`（`rebuild_pattern_rank_cache` 補傳 `end=as_of` 並新增零寫入 `compute_pattern_rankings_pit`）、`pattern_backtester.py`（`apply_costs`／`include_weighted`／`avoidance_for_bearish`／`persist=False`）、`branch_classifier.py`＆`key_branch_analyzer.py`（`use_nature_cache=False`）、`valuation_engine.py`（零寫入 `evaluate_valuation_pit`）、`etf_holdings_loader.py`（三函式支援 `as_of`）、`entry_signal.py`（注入 `valuation_map`／`group_map`／`use_nature_cache`）、`backtest.py`（`execution_mode="next_open", apply_costs=True`）。
- **離線回歸與 Walk-Forward 校準工具鏈（嚴禁置入線上排程）**：`scripts/fetch_research_dataset.py`（建立暫存研究 DB 與可選 `kline_adjusted_research`，預先以 `resolve`/`realpath`/`inode` 防護拒絕覆寫 repo `chip_strategy.db` 並回傳 `rc=2`，除非顯式傳 `--allow-repo-db`）、`scripts/run_strategy_regression.py`（`backend/services/strategy_regression.py`，唯讀輸出 `regression_report.{json,md}`，10 年全量 22 策略實測 `1,364.25s`、`VmHWM = 7,439.80 MB` 超過 OCI 6 GB 90% 上限 `5,529.6 MB`）、`scripts/run_strategy_calibration.py`（`backend/services/strategy_optimizer.py`，唯讀巢狀 walk-forward，實測 `1,332.49s`、`VmHWM = 3,694.61 MB`，僅限離線執行、絕不加入 `build_strategy_lab_payload()`）。封存實證報告位於 `docs/reports/strategy_regression_analysis.md` 與 `docs/reports/strategy_regression_summary.json`（28 面僅 `strategy_lab:market_view` 獲評 `promote`，15 項 `retain_baseline`，12 個選股器因 `< 250` 交易日鎖定 `diagnostic_only`；禁止未經實證調整 12 個選股器門檻或改動 9 個不可變 `_base` 變體與 4 個鎖定延伸變體）。

公開文章只是可重現條件的研究參考。本系統是獨立實作，不得宣稱「權證小哥授權」或沿用文章案例的勝率；正式數字只能來自本機／Actions 回測。

## 常用本機指令

```bash
# 後端編譯檢查
SCHEDULER_ENABLED=false ./venv/bin/python -m compileall backend scripts

# 資料品質回歸測試
SCHEDULER_ENABLED=false ./venv/bin/python -m unittest discover -s tests -v

# 靜態匯出，不抓外部資料
SCHEDULER_ENABLED=false ./venv/bin/python scripts/export_static_api.py --refresh-mode none --out frontend/public/static-api --min-stock-count 1800 --required-stock-id 8358 --stock-workers 1

# 前端正式靜態 build
cd frontend
npm test
VITE_STATIC_API=true npm run build

# 手動補一批分點歷史（平日與週日排程會自動輪替）
cd ..
SCHEDULER_ENABLED=false ./venv/bin/python scripts/backfill_mainforce.py --limit 240 --history-days 60 --min-days 60

# 漸進補十年 K 線（平日與週六排程；匿名 FinMind 額度下每批不要超過 240）
SCHEDULER_ENABLED=false ./venv/bin/python scripts/backfill_kline_history.py --limit 240 --target-bars 2520 --years 10

# 嚴格唯讀驗證策略實驗室全市場契約（不寫入 SQLite）
SCHEDULER_ENABLED=false ./venv/bin/python scripts/export_strategy_research.py --database chip_strategy.db --output-dir artifacts/strategy-research --min-stock-count 1800

# 離線建立研究用暫存歷史資料庫（勿覆寫 repo chip_strategy.db）
SCHEDULER_ENABLED=false ./venv/bin/python scripts/fetch_research_dataset.py --output-db /tmp/twn_stock_research/market_history.db --years 10 --inst-days 120 --resume

# 離線嚴格唯讀全策略歷史回歸與 Walk-Forward 校準（僅限本機／研究機，勿跑在 OCI 6 GB）
SCHEDULER_ENABLED=false ./venv/bin/python scripts/run_strategy_regression.py --database /tmp/twn_stock_research/market_history.db --output-dir /tmp/twn_stock_research/outputs/regression --include-adjusted
SCHEDULER_ENABLED=false ./venv/bin/python scripts/run_strategy_calibration.py --database /tmp/twn_stock_research/market_history.db --output-dir /tmp/twn_stock_research/outputs/calibration --include-adjusted
```

本機動態後端：

```bash
SCHEDULER_ENABLED=false ./venv/bin/uvicorn backend.main:app --host 0.0.0.0 --port 8000 --loop asyncio
```

## 排錯

| 現象 | 優先檢查 |
| --- | --- |
| 估值表股票很多但估值帶都是未知 | 查 `quarterly_eps` 是否有嚴格連續 4 季非 `pe_implied` 實質資料、`kline_technical` 是否有 20+ 個未隔離有效 PE 月（`>35%` 跳價會隔離分割前月份）、`monthly_pe` 是否已重建，並查 `/api/data/status` 的 `coverage.valuation_audit` 與 `quarterly_eps` |
| 麗臺等顯示 0–0 邊界 | 確認前端先排除 null 再轉 `Number`；後端 `price_b1..b5` 不可用 0 代表缺值 |
| 虧損股仍顯示 PE | 查 `band_metric`、股本與 TTM 營收；`ok_peer_ps`（`band_metric='ps'`）的 `current_pe` 與 `pe_q1..pe_q5` 必須皆為 null，倍數應由 `current_ps` 呈現 |
| 台積電未採法人共識 | 查三筆核准來源是否在 180 日內、機構是否去重，以及目標年度是否符合雙期規則（Q1–Q3 獨立評估當年／次年，Q4 僅評估次年）；待審候選可查 `/api/valuation/review-queue` 或 `/valuation` 頁內覆核佇列 |
| EPS 精選太少或深度不足 | 查正式 workflow 是否跑到 `valuation_inputs.eps`：`<16` 實質季或含 `pe_implied` 會觸發 MOPS 20 季回補與永豐 DJ（具表頭／`colspan` 校驗）；12 模板 OpenAPI 遇前季缺失會計入 `skipped_missing_prior` 不硬寫 |
| 估值歷史本益比河流圖缺段或標示 `split_discontinuity_quarantined` | 查原始 K 線是否發生 `>35%` 減資／分割跳價（`SPLIT_JUMP_THRESHOLD=0.35`，僅隔離跳價當月及之前月份，防前瞻），並查 `/api/data/status` 的 `coverage.valuation_audit` |
| 估值表 P/B 或殖利率空白 | 查 `daily_market_valuation`（TWSE `BWIBBU_ALL`／TPEx `tpex_mainboard_peratio_analysis` 同步，屬 fail-soft 附加欄位，不影響 7 種 `status` 與 PE 帶） |
| 主題仍是粗分類 | `stock_theme_cache` 是否已 rebuild/refine，必要時補 `_TAG_KEYWORDS` 或 `_HOT_TOPIC_OVERRIDES` |
| 個股頁有產業但公司介紹仍是分類暫補 | 查 `company_profile_cache.source_status`、`stock_profile` 的官方網址及 `stock_profile_web.meta_desc`；`daily` 每次只補 400 家，需等待輪替或以 `full` 完整刷新。若 AI reference 應存在，再查現行名稱是否通過 gate、摘要是否全被動態財務句清洗，以及 `external_reference_notice`；不要移除「未逐檔覆核」標示或把 reference 塞入 themes |
| 靜態頁 GET 404 | `scripts/export_static_api.py` 是否有匯出前端實際呼叫的 URL slug |
| 個股 K 線存在但估值／籌碼／供應鏈全空 | 查 `_manifest.json` 對應 `/api/stocks/{id}/analysis` 是否為 `source=fallback` 及其 `error`；正式發布閘門應阻止 fallback 超過 1% |
| Oracle timer 有執行但 authority 未前進 | 查 `journalctl -u 'twn-stock@<stage>.service'`、`/srv/twn-stock/runs/<run-id>/result.json` 與 `state/ops.db`；`status=failed` 的 candidate 不可手動改 symlink。若 DB promoted 但 site 未 promoted，優先查 Wrangler 與線上 8358 smoke，資料不需回退 |
| Oracle service 在執行 refresh 前就失敗 | 先跑 `mountpoint /srv/twn-stock`、確認 `.twn-stock-data-volume` 與 `df -h`；不可移除 mount/sentinel/8 GiB gate 讓程序退回 boot disk |
| Oracle upload 成功後立即 rollback | 查 candidate/remote manifest SHA-256、stage target、`cloudflare-deploy.log`、`cloudflare-rollback.log` 與 `browser_smoke`；mutable preview alias 仍舊或 incremental source 類型錯誤都不應被當成本輪成功 |
| Oracle ETF 顯示 `cacheable_partial` | 確認 `safe_partial_persist=true`、`target_rows_committed>0`、持股與配息 gate 均正常；這輪 DB 可前進但 site 必須不變，等待 22:40 重試。其他 failure 一律應為 `reject` |
| Oracle backup 建立後仍失敗 | 查 `journalctl -u twn-stock-backup.service` 與 `/srv/twn-stock/state/last-backup-verify.json`；SHA、zstd/tar 隔離解壓、DB quick-check 或完整 site asset contract 任一失敗都必須刪除本輪備份且不傳 R2，不可跳過 restore drill |
| OCI cache mirror 權限或 SQLite WAL 失敗 | Runner 必須是 `twnrunner`，只可 sudo-as-`twnstock` 執行無參數 `/usr/local/sbin/twn-stock-mirror-authorities`；不要讓 runner 直接開 writable WAL authority，也不要把 `twnstock` 或任意 shell sudo 權限加回去 |
| OCI 主機可 outbound 但無法 SSH | 這是預期的 no-public-ingress 設計；從 OCI Bastion 建 managed SSH 到 instance private IP，並確認 security list 只允許 VCN CIDR TCP/22。不要臨時開 `0.0.0.0/0:22` |
| OCI bootstrap 找不到 cache | 確認 runner 有 `oci-bootstrap` label、workflow 在 default branch、cache prefix 仍為 `static-market-db-`／`static-pages-dist-`。若已保存 cache-stager bundle，依 `docs/deployment.md` 以固定 owner/mode 放到 `/srv/twn-stock/bootstrap-transfer/current` 並選 `authority_source=preloaded-bundle`；hash、zstd、tar 或 production provenance 任一不符都應 fail。不可用空 DB 啟用 timers |
| GitHub Actions 超時 | 先確認正式 deploy 的 `DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT` 仍為 `0`，歷史分點應由 22:20／週日獨立 workflow 執行；再查 static export 每股耗時。需要補基礎資料時先跑 `refresh_mode=bootstrap`，也可暫降 `DATA_REFRESH_MAX_WORKERS` |
| 靜態輸出仍超過 15 分鐘 | 查 log 的 `[static-export] Taiwan stocks ... avg=...s/stock`、`workers=`、`analysis_cpu=` 與 manifest 的 phase seconds；確認 production 仍是 `--stock-workers 1`、每股只產 D/W/M+analysis 四檔、沒有重新加入 ETF/chip 三檔，且 `_stock_decision_rows()` 未退回逐股掃全 trades。K 線 D/W/M 必須由單次 2,880 根日線讀取衍生。四 worker 已證實會因 contention 退化；不要以增加 worker、減少資產、移除 strategy `force=True` 或放寬 freshness/coverage gates 換速度。 |
| Actions cache 接近 10GB／反覆 eviction | 確認 deploy、三個輕量 refresh、mainforce backfill 與 K-line backfill 六個 writers 都有 cache 清理，SQLite 成功後只留約 8 份，`static-pages-dist-` 只留 3 份；不要把 `gh cache delete` 權限降成只讀 |
| 14:20／16:20 排程沒有準點啟動 | GitHub schedule 不保證準點（熱門時段可延遲 6–8 小時）；若需準點可部署免費的 `ops/cloudflare-scheduler/` 呼叫 `workflow_dispatch`。target 由台北 cutoff 與 TWSE 官方休市表（含年底 RWD 年度回退）解析，不會因跨夜才啟動就要求尚未收盤的今天；若整個 run 未出現，可手動 dispatch 相同 workflow，後續一日分點缺口會由 16:20 limited catch-up、週三 22:20 或週日輪替補齊 |
| 排程整個 run 未建立或上一輪失敗 | 查 `Guard daily market refresh schedules` 在平日 14:35、16:55、18:35、22:05、23:05 的 Step Summary；官方休市日會自動略過，交易日每次只補派 default branch 上最早缺失的收盤 K 線、16:20 分點、17:10 deploy、ETF 或 cutoff 後的分點歷史回補，並設單階段每日最多 2 次補派／3 次失敗的 `circuit_open` 熔斷避免無止盡重試。23:05 補派 backfill 時必須帶 `stock_limit=60`。若 watchdog 本身也未建立，確認 Actions 已啟用、workflow 在 default branch、`actions: write` 尚在，再手動 dispatch；不可把同屬 GitHub schedule 的 watchdog 當成準點保證或 freshness gate 的替代品 |
| SQLite 已有當日 K 線但 14:30 網站仍是昨日 | 查 `Refresh post-close K-lines and institutions` 的 `market-close-kline-patch-*`、Cloudflare deploy 與 `_manifest.json.incremental_updates.kline`。`as_of` 必須等於 target、8358 D/W/M 必須齊全；若 `static-pages-dist-` cache miss，先成功跑一次完整 production deploy 建立可信基底，不可從空 dist 發布 |
| ETF 排程成功但頁面仍舊／推薦很少／全市場重倉 404 | 查 `etf-refresh-*` 的 requested/loaded、`date_distribution`、active/passive counts，再查 manifest 的 `incremental_updates.etf`。靜態 `/api/etf/recommendations` 不截斷（`limit=0`；動態預設 `200`、`le=500`），至少要有 20 個推薦且 5 個被動式；新鮮度採兩個交易日落差（`lag_sessions <= 2`），0% 覆蓋時 `bullish_weight_pct`/`weighted_return_20d_pct` 為 `null`；若切換「全部重倉」出現 404，確認 exporter 已輸出 `/api/etf/top-holdings?only_active=false`（`api_etf_top-holdings_only_active_false.json`）與四組 flow-ranking URL |
| ETF 比較沒有績效／`5y` 空白／配息日曆／相似度 | 查 `/api/etf/toolkit.availability`、逐檔 `performance.items[].freshness`、`etf-refresh-*` 的 `price_history.freshness`／`dividend_calendar`、`etf_dividend_sync_state.tracked_etf_ids_json`、`etf_dividend_coverage`、非四碼 ETF 的 `kline_technical` 與每檔最新持股權重。`5y` 報酬需對齊 `+45` 天緩衝（`HISTORY_CUTOFF_BUFFER_DAYS=45`）與日曆錨定（`MAX_ANCHOR_LAG_DAYS=14`）；過往缺金額配息列會降級單檔 `coverage_ready`（`missing_cash_distribution`）而不改動 `coverage_by_etf`；驗證 0 配息 ETF（`has_trailing_distribution=false`）會顯示「近 12 月無現金配息」而非「配息資料待補」。價格 target 覆蓋需達 90%；靜態 manifest 應只有一個 `/api/etf/toolkit`，不可用 per-pair 資產補洞；尾碼 ETF 在 14:30 仍舊時先注意 fast market-close patch 尚未涵蓋它，現行最早的正式刷新是 17:10。 |
| 輕量 refresh 或 production freshness gate 失敗 | 下載該 run 的 `market-close-refresh-*`／`mainforce-refresh-*`／`deploy-refresh-checkpoint.json` artifact，先比 `target_date`、`source_probe`、`aborted_before_batch`、`aborted_stage`、`database_checkpoint_ready`、`latest_*_date`、前五日中位 coverage、`source_date_counts`、failed/empty、`row_floor_policy`、`row_floor_counts`、`full_density_stocks`／`sparse_valid_stocks`、`stocks_retried`／`retry_recovered_stocks`，以及 `target_mainforce_below_required_stocks`。錯日頁面必須留在 untrusted；不可降低 95%／5% 門檻掩蓋 TWSE/TPEx 單邊遺失或永豐 parser 退化 |
| 來源前置探測回報 `source_not_ready`／`aborted_before_batch=true` | 屬預期 fail-fast 保護：查 `source_probe.reason`（如 `tpex_kline_stale_date`、`upstream_stale_date`、`upstream_partial_rollover`、`upstream_empty_or_untrusted`、`upstream_unreachable`）與 `observed_dates`；確認是否為交易所或永豐尚未滾日，並查 `database_checkpoint_ready` 確認已驗證 K 線／法人是否已先行保留。待上游公布後由內建重試或 watchdog 接續，不要關閉前置探測或覆寫錯日資料 |
| 歷史交易日分點出現缺口（當日正常但前幾日僅 20–40 檔） | 查 `/api/data/status` 的 `coverage.mainforce_history_audit`（`incomplete_dates`、`severe_gap_dates`）或 `refresh_daily_stage.py` Step Summary 的非阻擋歷史缺口告警；先以 `backfill-mainforce.yml` `audit_only=true`（或 `scripts/backfill_mainforce.py --audit-only --fail-on-gap`）盤點，再以 `target_dates=YYYY-MM-DD,...`、`gap_stock_limit=0`、`ignore_cooldown=true` 補齊（嚴禁指定 `>= as_of`），最後執行 `deploy-cloudflare-pages.yml` `refresh_mode=warm` 重建靜態分析與 5 日分點 |
| 14:30–17:10 或部署失敗後策略卡片顯示「歷史訊號」且無進場區間 | 屬正常日期一致性保護：`refresh-market-close` 僅增量更新 D/W/M K 線而不重算 `/analysis` 與 `strategy-lab`，前端 `assessStrategyDecisionDate()` 偵測 K 線日期（bars 或 `_manifest.json.incremental_updates.kline.as_of`）已領先策略基準日時，會自動隱藏可執行進場價位與買區／停損疊層並顯示 `歷史訊號（策略日 YYYY-MM-DD，K 線已更新至 YYYY-MM-DD）`；待 17:10 `deploy-cloudflare-pages.yml` 完整部署完成即恢復當日策略 |
| 十年 K 線回補一直失敗或只回部分 | 查 `kline_history_backfill.status`、`requested_limit/effective_limit` 與 FinMind 當前帳號額度；沒有 `FINMIND_TOKEN` 時腳本硬限制有效批次不超過 240。候選先跑未嘗試股票，並在首次輪替內依較早 `list_date` 優先（缺值才退到最早已有 K 線），再依最舊 attempt 重試 partial/failed；再比對有效 K 棒數與市場交易日密度，只有首尾日期但中間極稀疏時維持 `partial_retry`，不可假裝完整區間或近期上市。`Trading_Volume` 必須除以 1,000 後寫入 |
| 上櫃股法人空白 | 檢查 TPEx `dailyTrade` 回傳與 `_fetch_tpex_institutional()` 欄位位置 |
| 成交量突然放大約 1000 倍 | 先查 `/api/data/status` 的 `coverage.data_quality`；確認 TWSE/TPEx 來源有除以 1000，再跑 `audit-kline-job`。不要只改圖表格式 |
| 分點被誤標散戶 | 查最新券商名稱是否符合 `_FOREIGN_CHANNEL_MARKERS`，並確認舊 cache 已被 override |
| 分點攻防顯示樣本不足 | 查 `recent_battle.coverage_days`、`daily_chip` 最近五個交易日與 `/api/data/status` 的 `coverage.mainforce_history_audit`；16:20 只保證最新日，歷史缺口由 `backfill-mainforce.yml` Phase 1 優先全市場補齊，再由週三 22:20（60 檔）／週日 02:20（240 檔）漸進補 60 日歷史 |
| 分點歷史排程有任務但全部 `no_data` | `kline_technical.date` / `daily_chip.date` 的 SQLite 文字日期必須先正規化成 Python `date`；loader 只能請求個股有效 K 線交易日，並跳過已有日期 |
| 型態頁 static GET 404 | 前端必須讀 canonical `top_n=200&min_volume=0`，門檻在瀏覽器套用 |
| 策略實驗室 unavailable／發布被擋 | 查 `/api/market/strategy-lab`、`strategy_lab_snapshot` 與 manifest 的九個 family IDs、ready variants/families、decision gap 及 valid market-view gap；兩種 gap 都只能在 `max(5, ceil(股票數 × 1%))` 內，不要放寬發布閘門 |
| 個股策略顯示研究資料隔離 | 查 `strategy_decision.research_quality`／`market_view.quality` 的 `reason_codes`、`last_discontinuity.date`、`latest_bar_lag_days` 與界線後根數。先修 K 線長空窗、代號沿用或停更資料；隔離期間不應有進場／停損／目標，也不可用題材加分掩蓋 |
| 回測勝率異常偏高 | 先確認成交仍為訊號隔日開盤、成本與滑價仍有扣、同棒停損先發生、walk-forward 未讀取測試年，並核對 M1 PIT 參數（`pit_strict`／`strict_pit`／`use_nature_cache=False`）；再查成交量單位錯誤或未還原 OHLC 除權息影響（M2b 審計顯示 `13,922/13,923` 次除息低於 35% 斷層門檻，造成 `1,607` 筆幽靈停損，如 `2603` 於 `2026-06-17` 原始跳空 `-10.204%` vs 還原 `-3.178%`） |
| `fetch_research_dataset.py` 回傳 exit code 2 拒絕寫入 | 確認 `--output-db` 未指向 repo 根目錄 `chip_strategy.db`（包含 symlink／hardlink），改用外部暫存路徑如 `/tmp/twn_stock_research/market_history.db`，並確認 `--max-stocks >= 1`、`--years >= 1`、`--inst-days >= 0` |
| `run_strategy_regression.py` / `run_strategy_calibration.py` 報 `database_unchanged=False` 或記憶體不足 | 若無非空 `-wal` 應先 `wal_checkpoint(TRUNCATE)` 讓連線採 `?mode=ro&immutable=1`；全量 10 年回歸 `VmHWM = 7,439.80 MB` 超過 OCI 6 GB，僅限離線研究機執行或以 `--strategies` 分批跑 |
| `test_static_export_quality.py` 五方鎖步（5-way lockstep）失敗 | 同步核對 `strategy_lab.py`（`MODEL_VERSION`／`STRATEGIES`）、`export_static_api.py`（`EXPECTED_STRATEGY_FAMILIES`）、`oci_pipeline.py`（`EXPECTED_STRATEGY_MODEL_VERSION`／`EXPECTED_STRATEGY_FAMILY_IDS`／`LEGACY_STRATEGY_MODEL_VERSION`）、`oci_shadow_acceptance.py`（`EXPECTED_STRATEGY_FAMILY_IDS`）與 `frontend/src/models/strategyEvidenceModel.js`（`FAMILY_NAMES`／`MARKET_DRIVER_NAMES`） |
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
- **禁止在 GitHub Actions 排程／watchdog 中使用 shell `date -u -d` 或 `TZ=Asia/Taipei date -u`** 計算台北轉 UTC cutoff：除了 `TZ=Asia/Taipei date -u` 會往未來偏移 8 小時外，直接取 wall-clock 今日也會在排程跨過 00:00 Taipei（16:00 UTC）延遲啟動時把 cutoff 推向未來而破壞 `already_ok` dedup 與 watchdog。所有排程 preflight 一律改用 Python stdlib `ZoneInfo("Asia/Taipei") -> timezone.utc` 先解出實際 `session_date` 再換算 UTC cutoff，並與子句感知 TWSE 休市分類器同步，由 `tests/test_workflow_contracts.py` 強制檢查。
- `scripts/export_strategy_research.py` 在沒有非空 `-wal` 檔的已 checkpoint WAL 資料庫上改採 `?mode=ro&immutable=1`（搭配 `PRAGMA query_only=ON`），避免 SQLite 唯讀開啟時自動建立 0-byte `-wal`／`-shm` 觸發資料庫未變更檢查失敗；若存在非空 `-wal` 仍以 `?mode=ro` 讀取未 checkpoint 寫入。
