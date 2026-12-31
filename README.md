# 籌碼策略選股軟體

台股籌碼策略與量價研究選股系統，提供飆風向上股、高危險出貨股篩選、七因子模型、估值引擎、ETF 比較與產業供應鏈地圖。

> 本專案為個人獨立開發與開源研究用途，所有資料均來自官方公開資訊與開放資料源，與任何商業看盤軟體、投資課程或個人品牌均無關聯，亦不構成投資建議。

## 環境

- Python 3.11+
- Node 22+（前端）

## 後端

```bash
python -m venv venv
venv\Scripts\activate   # Windows
pip install -r requirements.txt
python -m backend.init_db
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --loop asyncio
```

可選：設定 `.env` 中的 `FINMIND_TOKEN`，提高十年 K 線漸進回補額度；週六排程每批輪替 240 檔（對零進展稀疏股採 21 天冷卻，未變更資料庫時略過 cache 上傳），未設定 token 時腳本仍把每批有效上限限制在 240 檔。

**免費分點**：正式排程以永豐公開主力排行頁抓上市／上櫃最新分點；歷史由獨立 workflow 在週三 22:20 每批 60 檔、週日 02:20 每批 240 檔漸進回補（含 30 天無歷史表日期冷卻與零變更略過上傳），不占用網站發布時間。這是第三方公開頁，不是交易所官方全量 feed；TPEx 券商 CSV 手動匯入保留作為交叉檢查與備援。詳見 `docs/免費分點資料來源說明.md`。

## 前端

```bash
cd frontend
npm install
npm run dev
```

瀏覽 `http://localhost:5173`，API 會透過 Vite proxy 轉到 `http://localhost:8000`。

## 雲端部署

盤後資料最快且免動態請求額度的部署路徑是 Cloudflare Pages 靜態前端，加上背景工作產生靜態 JSON cache。正式站是 <https://twn-stock-market-analysis.pages.dev/>；部署與首次建立 Pages 專案的步驟見 `docs/deployment.md`。`/intraday` 提供完整的免費盤中速覽戰情室：加權／櫃買指數與市場廣度、上市櫃與 ETF 即時報價及五檔委託簿（TWSE／TPEx MIS，異常時小批量自動退回 Yahoo Finance）、互動式 5 分鐘走勢與 VWAP、單次批次自選股／盤後策略價位對照監控，以及上市 16 大類股強弱與上市櫃焦點排行。只有 `/intraday/quotes`、`/intraday/chart`、`/intraday/market-board`、`/intraday/tpex-board` 四條動態端點走 Pages Functions 免費層（配合邊緣快取與盤中可見時才自動輪詢控管額度，本機開發亦由 FastAPI 鏡像提供），且與盤後資料庫及策略運算嚴格隔離。

背景工作正在從 GitHub-hosted Actions 遷移到 Oracle Cloud Always Free A1。Oracle 以隔離 SQLite candidate 執行每日 K 線、分點、ETF、全站 export 與歷史回補，保留既有 freshness、1,800 檔、8358 與 fallback 閘門，成功後才原子提升資料與網站快照。部署程式、Terraform、systemd 與 cache bootstrap 位於 `ops/oci/`；切換前另以官方 TWSE 日曆機械驗收連續五個 shadow 交易日、四段盤後時限、Cloudflare/Chromium、1 OCPU／6 GB資源峰值及逐日隔離還原備份，未取得 `require-ready` 不會切正式 authority。

雲端平日會在台北 13:45、14:05、14:20 嘗試更新上市／上櫃主檔與最新 K 線，通過 1,800 檔及 8358 完整性門檻後只替換日／週／月 K 線並快速發布，正常排程目標是 14:30 前在網站可見；當日已成功發布或遇 TWSE 官方休市日時，後續觸發會在 preflight 數秒內直接略過以節省免費額度。16:20 再確認法人日期後抓全市場最新分點，17:10 執行完整資料維護、static API 匯出與 Pages 上線（週六 09:30 若 TDCC 集保日期未變則略過重複全量匯出）；20:40、22:40 另更新全部國內主動式與規模前 30 的國內被動式 ETF 持股並發布 ETF 頁（20:40 已成功時 22:40 自動略過）。守門流程在平日 14:35、16:55、18:35、22:05、23:05 補派預設主分支上最早缺失或失敗的階段，並具官方休市日略過與單日重試熔斷保護。GitHub cron 是 best-effort（可能延後數小時），若需零延遲準點觸發，可選擇部署完全免費的 `ops/cloudflare-scheduler/`（Cloudflare Workers Free Cron 橋接 `workflow_dispatch`）。程式會依台北 cutoff 與 TWSE 官方休市表（年底 OpenAPI 切換下年度時自動回退 TWSE RWD 指定年度 API）找最近應有交易日，不把休市日或尚未收盤的今天當缺資料。若 16:20 的快取已通過初檢、複檢與終檢，17:10 會沿用它並省略重複的全市場最新分點抓取；逐日歷史補抓則移到週三 22:20／週日 02:20 獨立任務。網頁不會在使用者開頁時等待外部抓資料。正式站已預匯出台股與產業地圖所列海外領先股的日／週／月 K 線，可用代號或公司名稱搜尋，例如 `2330`、`NVDA`、`ASML`。海外頁只提供價格與成交量，不套用台股法人、分點、集保或本地估值；自選股則保存在使用者目前的瀏覽器並使用每日預算好的建倉訊號。

ETF 頁會先顯示「今日 ETF 優先順序」：以 ETF 最新持股的成分股多空觀點、近 20 個交易日動能、偏多廣度、分散度與 2 個交易日新鮮度計算盤面匹配分，提供透明 5 因子分數拆解（`score_breakdown`），列出主題、前三名、建議層級、主要持股與風險。可切換主動／被動與主題；持股日期過舊或策略覆蓋不足會明示「資料待補」。比較工作台另提供以既有週頻序列繪製的互動式多 ETF 累積報酬走勢圖（支援 `YTD`／`5Y`、報酬／波動、Calmar 與分割斷層提示）、A/B 對齊持股相似度與前 3 推薦配對、台北時區即時除息倒數＋多年官方除息日曆（區分「近 12 月無現金配息」與「配息資料待補」）、全部／僅主動式重倉切換、個股反查與 K 線頁的 `recent_exits` 近期清倉追蹤（統一以「張」呈現並附精確股數提示）、跨頁籤常駐比較清單、URL 深度連結（`?tab=&etf=&stock_id=&compare=`），以及含實質／名目月領與每月／每季／每年投入頻率的退休複利試算。績效若有完整官方現金收益分配紀錄會顯示含配息總報酬，否則明標未調整價格報酬；它不保證未來報酬，也不把推估值當正式資料。ETF 持股增減代表經理人調整，不等同投資人申購資金流。動態 API 為 `GET /api/etf/recommendations`（預設 `limit=200`，靜態匯出不截斷）、`GET /api/etf/toolkit`、`GET /api/etf/top-holdings?only_active=false`、`POST /api/etf/refresh-toolkit-job` 與 `POST /api/etf/ensure-history-job`（預設 `include_toolkit=true`），正式靜態站由排程預先匯出。

估值引擎 v2 會依資料品質選擇自身歷史 PE、嚴格排除自身（LOO）同業前瞻 PE 或虧損股同業 P/S，採嚴格連續 4 季 TTM 與 5 年單季 EPS（MOPS／永豐 DJ／12 模板 TWSE・TPEx OpenAPI 累計還原，停用 `pe_implied` 推估）、對稱下行感知與季節化前瞻 EPS、`>35%` 除權／減資跳價隔離，並同步官方每日 `P/B`／殖利率／官方 PE 與輔助 P/B 參考帶；Q1–Q3 獨立評估當年＋次年核准法人共識（Q4 次年）優先於 run-rate，新產品或訂單只顯示獨立低／中／高增量 EPS 情境，不會改寫自動推薦。前端 `/valuation` 提供 60 個月歷史本益比河流圖與近 12 月營收 YoY 迷你圖、桌面分欄／行動抽屜檢視器（含 `計算明細／公式拆解` 與 `quality_flags` 提醒）、決策導向凍結欄位總表（含 `合理價空間 %`、數值化 `P/S`、`P/B`、殖利率與精簡／完整切換）、6 組一鍵預設＋URL 同步＋`+自選`、2–5 檔並排比較清單、UTF-8 BOM CSV 匯出與可收合待審共識覆核佇列，並與 `/chart` 時變本益比河流圖疊層及 `/watchlist` `估值` 快捷跳轉串聯。

K 線成交量統一以「張」保存。每日更新會重抓最近區間並執行全市場品質稽核，自動修復高度確定的股／張 1000 倍混用列；十年歷史維護於週六 11:00 每批補 240 檔。稽核結果可在資料庫管理頁查看。個股 K 線可選關鍵分點，疊加最近 60 筆買賣歷史，並以量能占比、回測關鍵度、樣本信心與資料覆蓋率比較近 5 日買賣方強度。每個個股頁也有公司介紹、明確來源狀態、多 segment 產業定位、上下游、海外龍頭、價格傳導與咽喉分數；介紹依「第一方 curated → 公司官網 → 使用者提供的 AI Stock Map 離線外部參考 → Yahoo reference → taxonomy fallback」取用。AI Stock Map 與 TPEx 離線分類可增加大部分公司的基本介紹／分類 coverage，但畫面會明標「外部參考，未逐檔覆核」，名稱衝突或含目標價、EPS、營收預估等時效句會隔離；這些內容不會進題材加分、回測、估值、資金流、產業訊號、瓶頸分數或證據覆蓋。AI 候選也不會取代既有產業主分類；沒有正式主分類時仍顯示未知／原分類暫補，候選頁不帶族群指標、事件、海外龍頭、價格傳導或咽喉分數。官網介紹可辨識一般、Open Graph、Twitter 與 JSON-LD 描述，也支援常見繁中網站編碼。題材分為公司已確認產品、驗證／放量觀察及市場敘事；後兩者會保留為有限機會加分，不因尚未實現營收而直接排除，也不會冒充已量產、已接單或已貢獻營收。全市場 segment 總表見 `/api/market/supply-chain-map`；目前 taxonomy 為 83 個節點、170 條明列關係，CPO／矽光子已細分為 III-V 磊晶、光主動元件、矽光子 PIC 與光引擎封裝，並以公司第一方資料修正 12 檔相關供應商。

「策略實驗室」把公開的籌碼／量價研究轉成可重現的獨立規則，提供突破、布林窄帶、月線拉回、地板反轉、高檔轉弱、報酬持續性動能、signed-volume 延續、上升趨勢短線超跌與年度高點附近趨勢九類事前定義版本。共 28 個事前定義版本，六個既有多方家族皆另測 20 日時間出場＋災難停損，既有多方移動停利則於浮盈達 +8% 後自次根 K 棒啟用（保本下限 +1%、高點回撤 7%），由逐年 walk-forward 決定各家族當下使用版本。每檔股票固定給出「偏多研究觀點」或「偏空研究觀點」（方向核心依 10 年樣本外 walk-forward 實證校準為 30% 年度高點接近度＋70% 低波動防禦，另保留上限 10% 的題材機會加權）、主要驅動、分數、信心與資料覆蓋；這是方向層，不等於買進許可。回測一律用訊號隔日開盤、扣完整手續費／證交稅／滑價，並顯示樣本數、Wilson 勝率區間、淨期望值、Profit Factor、最大回撤、逐年／景氣與 walk-forward 樣本外結果。若歷史 K 線出現過長空窗、異常跳價或已停更，研究計算會切段或隔離，原始圖表仍保留真實 K 棒，但不會用可疑資料製造價位與高信心結論。只有樣本外至少 30 筆、淨期望為正且 PF>1 的家族可產生技術買進／減碼建議；未觸發或未過門檻時不會製造進場、停損或目標價。

修改策略規則的 PR 會用最新正式 SQLite cache 做一次唯讀全市場驗證，輸出摘要與完整回測 JSON；這個檢查不更新 cache、不使用部署密鑰，也不發布網站，通過後才交由原本的正式部署流程處理。

本專案亦內建嚴格唯讀的離線全策略歷史回歸與 Walk-Forward 參數補正工具（`scripts/run_strategy_regression.py`、`scripts/run_strategy_calibration.py` 與暫存資料建置腳本 `scripts/fetch_research_dataset.py`），以點時防前瞻（PIT）與完整台股手續費／證交稅／滑價檢驗全系統 22 個選股策略並輸出除權息敏感度與多重檢定報告；最新十年實證報告與結構化彙總詳見 `docs/reports/strategy_regression_analysis.md` 與 `docs/reports/strategy_regression_summary.json`（詳細回測契約見 `docs/strategy-backtest.md`）。

首頁以最近 5 個交易日三大法人淨買金額與成交額強度呈現產業熱力圖，也可切換 20 日價格動能。產業地圖可在供應鏈與資金熱度間切換，並顯示公司業務概述、產品角色、題材成熟度、第一方證據與分開標示的未覆核外部參考；「公司已揭露技術」和「已形成主要營收」會分開標示。

產業地圖的多空、資金與事件篩選讀取資料庫 `segment_signal_snapshot`，不是前端臨時猜測。每筆訊號保存分數、信心與驅動因子；即使不掃新聞的 warm 部署也會依現有法人、動能、營收與海外資料重算。

資料庫管理頁：`/data-manager`。線上免費靜態版會顯示排程匯出的資料覆蓋率；本機或動態後端模式可從此頁觸發 K 線、TDCC 集保、ETF 持股更新並查看 job 進度。

後台資料管線、估值表、主題標籤與正式部署維護請看 `docs/backend-maintenance.md`，後續 agent 接手時應先讀該文件與 `AGENTS.md`。

## 資料載入

1. 載入股票清單：`POST /api/data/load-stock-list`
2. 載入法人進出：`POST /api/data/load-institutional?start=2024-01-01&end=2024-03-01`
3. 載入 K 線（逐檔）：`POST /api/data/load-kline?stock_id=2330&start=2024-01-01`
4. 載入集保：`POST /api/data/load-custodian?d=2024-03-01`

雲端靜態部署不使用上述手動載入流程；它由 `Refresh post-close K-lines and institutions`、`Refresh latest all-market broker flow`、`Deploy static site to Cloudflare Pages` 與 `Refresh and publish ETF holdings` 等 GitHub Actions 平日階段維護與發布。

目前雲端資料儲存在 GitHub Actions cache 內的 SQLite，再輸出成 Cloudflare Pages 靜態 JSON；不是 Cloudflare D1。全市場多年 K 線與逐分點運算會超出 D1 Free 適合的每日讀寫範圍，目前最快且完全免費的讀取路徑是 CDN 靜態 JSON。技術型態會在排程中建立前 200 名母排行，瀏覽器再即時依成交量、週期與方向篩選。

篩選結果：`GET /api/screen/rising`、`GET /api/screen/high-risk`、`GET /api/screen/seven-factors`、`GET /api/screen/signal/{stock_id}`。  
儀表板：`GET /api/dashboard`。  
分點：`GET /api/branch/list`、`GET /api/branch/explore/{id}`。  
大戶搜密：`GET /api/screen/next-day-pressure`、`GET /api/screen/swing-main`。  
籌碼強弱：動態後端可用 `GET /api/chip-strength/{stock_id}`；正式靜態站改讀 `/api/stocks/{stock_id}/analysis` 內嵌的 `.chip`／`.chip_series`，不另產逐股籌碼檔。

策略實驗室：`GET /api/market/strategy-lab`（正式站使用每日預算好的單一全市場靜態資產）。
舊版簡易回測：`GET /api/backtest/strong-buy?start=...&end=...&hold_days=5`；只供相容，不應取代策略實驗室的成本與樣本外驗證。
估值表：`GET /api/valuation`（支援 `tier`、`min_eps`、`grade`、`status`、`industry`、`precise_group`、`forecast_method`、`confidence`、`q`、`stock_ids` 與 9 組擴充排序鍵 `fair_price`/`upside_to_fair_pct`/`current_ps`/`pb_ratio`/`dividend_yield`/`official_pe`/`market_cap_billion`/`peer_pe_percentile`/`revenue_avg_yoy`）、`GET /api/valuation/{stock_id}`、`GET /api/valuation/detail-index`、`GET /api/valuation/review-queue`、`POST /api/valuation/rebuild`。
ETF 維護與查詢：`GET /api/etf/recommendations`、`GET /api/etf/toolkit`、`GET /api/etf/top-holdings?only_active=false`、`POST /api/etf/ensure-history-job`（`include_toolkit=true`、`as_of`）、`POST /api/etf/refresh-toolkit-job`。
告警：`POST /api/alerts/check`、`GET /api/alerts/recent`。

## 櫃買分點（免費）每日匯入自動化

1. 先把每天下載的櫃買分點 CSV 放到同一資料夾（預設 `C:\tpex_csv`）。
2. 手動執行匯入：

```powershell
powershell -ExecutionPolicy Bypass -File ".\scripts\import_tpex_daily.ps1" -CsvFolder "C:\tpex_csv"
```

3. 建立每日排程（預設 15:30）：

```powershell
powershell -ExecutionPolicy Bypass -File ".\scripts\register_tpex_import_task.ps1" -CsvFolder "C:\tpex_csv" -RunAt "15:30"
```

4. 手動觸發排程：

```powershell
Start-ScheduledTask -TaskName "ChipStrategy_TPEX_DailyImport"
```

## 永豐主力進出（可自動更新 + 歷史回補）

### 1) 開啟軟體自動更新最新日

在 `.env` 設定：

```env
AUTO_SYNC_SINOTRADE_ON_START=true
# 可選：指定股票，逗號分隔；不填則用活躍股自動挑選
AUTO_SYNC_SINOTRADE_STOCK_IDS=2330,2317,1303
AUTO_SYNC_SINOTRADE_MIN_VOLUME=1000
AUTO_SYNC_SINOTRADE_LIMIT=200
```

啟動 `uvicorn` 後會自動抓一次最新可得交易日的分點資料。

### 2) 手動抓最新日

```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/data/load-sinotrade-mainforce?stock_ids=1303,2330"
```

或用自動選股（活躍股）：

```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/data/load-sinotrade-mainforce-latest?min_volume=1000&limit=200"
```

### 3) 回補前幾個月（逐日）

```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/data/load-sinotrade-mainforce-history?stock_ids=1303,2330&start=2026-01-01&end=2026-04-22"
```

正式 pipeline 以 60 個有效 K 線交易日為分點歷史目標，只請求個股實際有交易的日期並跳過已有資料；Pages deploy 不再逐日回補，改由 `Backfill all-market broker history` 在平日 22:20 每批 60 檔、週日 02:20 每批 240 檔處理。`full/bootstrap` 先將全市場 K 線補至約 1,280 根，獨立的 `Backfill ten-year Taiwan K-line history` workflow 在平日 19:30 與週六 11:00 以每批 240 檔漸進擴至約 2,520 根／十年；首次輪替會先補上市較久、可回收歷史較大的股票，再處理近期上市股，且不偽造上市前 K 棒。

## 專案結構

- `backend/`：FastAPI、資料表、FinMind 取得、籌碼篩選引擎
- `frontend/`：Vue 3 篩選列表與首頁
