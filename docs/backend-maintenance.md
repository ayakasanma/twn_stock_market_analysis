# 後台管理與維護交接手冊

本專案正式站採「GitHub Actions 背景更新 SQLite cache，再匯出 Cloudflare Pages 靜態 JSON」架構。線上使用者開頁只讀 CDN 靜態檔，不會即時觸發抓資料。

## 正式資料流

1. GitHub Actions workflow：`.github/workflows/deploy-cloudflare-pages.yml`
2. 入口腳本：`python scripts/export_static_api.py --refresh-mode daily --out frontend/public/static-api`
3. 背景 pipeline：`backend/services/refresh_pipeline.py`
4. SQLite cache：`chip_strategy.db`、`chip_strategy.db-wal`、`chip_strategy.db-shm`
5. 前端 build：`VITE_STATIC_API=true npm run build`
6. 部署：Wrangler Direct Upload 到 Cloudflare Pages

排程預設台北時間平日 17:10，並在週六 09:30 補跑一次。後者專門避免 TDCC 週五較晚發布股權分散表時必須等到下週一。使用者開網頁不直接抓市場資料；資料更新由這個排程在背景完成，部署後前端會讀取最新 CDN 靜態 JSON。手動重新部署時，在 GitHub Actions 執行 `Deploy static site to Cloudflare Pages`，`refresh_mode` 可用：

| mode | 用途 |
| --- | --- |
| `none` | 不更新資料，只重新匯出現有 SQLite cache |
| `warm` | 重建快取與靜態 JSON，不抓外部資料 |
| `daily` | 平日盤後更新，正式站預設 |
| `bootstrap` | 補齊基礎資料缺口，包含 K 線不足檔 |
| `full` | 全量維護模式：補滿全市場不足的 K 線、更新資料源並重建靜態 JSON；資料管線大改後手動跑 |

## 估值資料

估值頁 `/valuation` 使用：

- `quarterly_eps`：單季 EPS，來源為永豐 DJ 季損益頁。
- `monthly_revenue`：最新公告月營收與來源提供的 YoY，來源為 TWSE/TPEx OpenAPI。
- `kline_technical`：日 K，正式 pipeline 目標為每檔 1280 根，約五年。
- `monthly_pe`：月均價除以當時 TTM EPS。
- `valuation_snapshot`：每檔最新估值快照。
- `stock_theme_cache`：精細族群與熱門題材 tag。

維護順序在 `refresh_pipeline.ensure_valuation_inputs()`：

1. `load_latest_monthly_revenue()` 同步最新公告月營收與 YoY。
2. 找出 EPS 少於 4 季，或未更新到應已公告季度的股票。
3. 用 `load_real_eps_sinotrade()` 補或更新 EPS。
4. 用 `build_monthly_pe(years=5)` 重建月均 PE。
5. 用 `rebuild_valuation_snapshot()` 重建估值帶。

`estimate_eps()` 不是直接把 TTM 當作唯一預估值。它保留 TTM，並在有足夠佐證時加入：已公告年度累計年化、最新月營收 YoY、最新單季 QoQ/YoY，以及精細族群是否為景氣循環類。API 會同時回傳模型基準、TTM、公告季年化、營收動能與景氣上緣情境；每個情境都有自己的未來四季虛線指引與重算後價格邊界。每檔快照會保存：

- `forecast_eps`：估值帶使用的基準前瞻 EPS。
- `forecast_low_eps` / `forecast_high_eps`：保守與上緣情境，不應當作已實現盈餘。
- `forecast_method`、`forecast_confidence`、`forecast_signal_count`：模型可追溯性。
- `cycle_tier`：使用上緣 EPS 時的情境估值帶，須與基準 `tier` 分開解讀。

例如記憶體上行週期中，Q1 已公告 EPS 與月營收 YoY 會比落後四季 TTM 更快反映獲利；模型仍會在 UI 顯示情境區間與信心，不會把上緣值偽裝成公司指引或法人共識。

靜態匯出會產生全市場列表：

```text
/api/valuation?sort=stock_id&direction=asc&limit=5000
/api/valuation/detail-index?quarters=8
```

前端在靜態模式用這兩包 JSON 做搜尋、估值帶排序、本益比排序與標籤篩選；打開個股時改讀 `/api/stocks/{stock_id}/analysis`，一次取得完整估值、籌碼、集保、型態、分點與衍生商品。正式匯出會刻意包含全市場逐檔 K 線、籌碼與 ETF 個股反查，讓估值表、ETF 頁、自選股都可以點入任一股票的 K 線。這約為每檔 7 個 JSON，在目前全市場規模下低於 Cloudflare Pages Free 20,000 static assets 限制；調整匯出時務必保留此檔案預算。

## 集保與衍生商品

`load_custodian_tdcc()` 每次同步 TDCC 官方最新完整週快照。`refresh_custodian_data()` 另外每天挑選最多 240 檔「尚不足兩期」且成交量較高的股票，用個股歷史查詢回補最近兩週；因此新資料庫會漸進取得可比較的集保戶數，不會把單一期快照誤算為 0%。

`backend/services/derivatives_loader.py` 每日同步兩個官方公開來源：

- TPEx `bond_ISSBD5_data`：掛牌轉（交）換債發行、未償餘額、發行轉換價與到期日。
- TAIFEX `SSFLists` + `DailyMarketReportFut`：股票期貨標的對照、近月結算價、成交量、未平倉與期現價差。

可轉債頁面顯示的是「發行轉換價」，不是即時修正轉換價或可轉債市價；沒有可靠官方欄位時不可推算轉換溢價。股票期貨價差以同日現貨收盤與一般盤結算價計算。

## 主題標籤

主題標籤由 `backend/services/stock_theme.py` 維護：

- `rebuild_stock_theme_cache()`：用股票主檔與規則建立初始精細族群與 hot tags。
- `secondary_refine_theme_cache()`：結合公司描述、外部分類與規則，把 `*-其他` 再細分。
- `ai_label_remaining_others()`：有 Gemini/OpenAI key 時才可選擇使用，不是正式部署必要條件。

正式 pipeline 會先跑 deterministic rebuild/refine，再匯出估值表。熱門題材可放在：

- `_TAG_KEYWORDS`：通用關鍵字，例如 HBM、CoWoS、矽光、矽電容。
- `_HOT_TOPIC_OVERRIDES`：高確定個股題材，例如 `6531` 愛普的記憶體設計與矽電容。
- `backend/data/stock_themes.json`：可維護的大量靜態映射。可比族群應優先寫入此檔，例如 `2327` 國巨、`2492` 華新科、`3026` 禾伸堂都歸為 `被動元件-MLCC`，避免只停留在「電子零組件業」。

## 關鍵分點與建倉訊號

`refresh_mainforce()` 會先更新成交活躍股票的永豐主力分點，再分批補足歷史。相關環境變數：

- `DATA_REFRESH_MAINFORCE_LIMIT`：每日分點股票池。
- `DATA_REFRESH_MAINFORCE_HISTORY_DAYS`：回補區間的交易資料目標。
- `DATA_REFRESH_MAINFORCE_MIN_HISTORY_DAYS`：個股達到這個覆蓋日數前會繼續排入回補。
- `DATA_REFRESH_MAINFORCE_BACKFILL_LIMIT`：每輪可回補幾檔；`full` / `bootstrap` 會加速處理。

免費來源是永豐主力頁的最新與指定日歷史頁。前端關鍵分點頁只把有覆蓋的結果當成訊號，並標示隔日沖與歷史不足；不能把沒有分點歷史誤讀成分點為中性。

`backend/services/entry_signal.py` 是自選股快速建倉的統一模型，輸入包含：前瞻估值、MA20/乖離、成交量、近 8 日法人、ETF 持有數、關鍵分點與分點覆蓋。輸出包含可解釋分數、分批掛價、風險停損、理由與風險旗標。靜態站匯出 `/api/market/entry-signals?limit=5000`，自選股清單則只儲存在使用者瀏覽器 localStorage；這是完全免費靜態架構下的預期行為。

## 常用本機指令

```bash
# 後端編譯檢查
SCHEDULER_ENABLED=false ./venv/bin/python -m compileall backend scripts

# 靜態匯出，不抓外部資料
SCHEDULER_ENABLED=false ./venv/bin/python scripts/export_static_api.py --refresh-mode none --out frontend/public/static-api

# 前端正式靜態 build
cd frontend
VITE_STATIC_API=true npm run build
```

本機動態後端：

```bash
SCHEDULER_ENABLED=false ./venv/bin/uvicorn backend.main:app --host 0.0.0.0 --port 8000 --loop asyncio
```

## 排錯

| 現象 | 優先檢查 |
| --- | --- |
| 估值表股票很多但估值帶都是未知 | `quarterly_eps` 是否有資料、`kline_technical` 是否有 24+ 月、`monthly_pe` 是否已重建 |
| EPS 精選太少 | 正式 workflow 是否跑到 `valuation_inputs.eps`，或永豐 DJ EPS 來源是否回空 |
| 主題仍是粗分類 | `stock_theme_cache` 是否已 rebuild/refine，必要時補 `_TAG_KEYWORDS` 或 `_HOT_TOPIC_OVERRIDES` |
| 靜態頁 GET 404 | `scripts/export_static_api.py` 是否有匯出前端實際呼叫的 URL slug |
| GitHub Actions 超時 | 先跑 `refresh_mode=bootstrap` 補資料，再跑 `daily`；也可暫降 `DATA_REFRESH_MAX_WORKERS` |

## 注意事項

- 正式靜態版不能從瀏覽器直接寫 DB 或觸發 GitHub Actions，避免暴露 token。
- 不要把 Cloudflare/GitHub token 寫入 repo。
- `chip_strategy.db` 是 cache，不應提交到 git。
- 若改 static API URL，需確認 `frontend/src/stores/apiCache.js` 的 slug 規則與 `scripts/export_static_api.py` 一致。
