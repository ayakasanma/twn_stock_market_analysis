# 後台管理與維護交接手冊

本專案正式站採「GitHub Actions 背景更新 SQLite cache，再匯出 Cloudflare Pages 靜態 JSON」架構。線上使用者開頁只讀 CDN 靜態檔，不會即時觸發抓資料。

## 正式資料流

1. GitHub Actions workflow：`.github/workflows/deploy-cloudflare-pages.yml`
2. 入口腳本：`python scripts/export_static_api.py --refresh-mode daily --out frontend/public/static-api`
3. 背景 pipeline：`backend/services/refresh_pipeline.py`
4. SQLite cache：`chip_strategy.db`、`chip_strategy.db-wal`、`chip_strategy.db-shm`
5. 前端 build：`VITE_STATIC_API=true npm run build`
6. 部署：Wrangler Direct Upload 到 Cloudflare Pages

排程預設台北時間平日 17:10。手動重新部署時，在 GitHub Actions 執行 `Deploy static site to Cloudflare Pages`，`refresh_mode` 可用：

| mode | 用途 |
| --- | --- |
| `none` | 不更新資料，只重新匯出現有 SQLite cache |
| `warm` | 重建快取與靜態 JSON，不抓外部資料 |
| `daily` | 平日盤後更新，正式站預設 |
| `bootstrap` | 補齊基礎資料缺口，包含 K 線不足檔 |
| `full` | 全量維護模式，適合大改資料管線後手動跑 |

## 估值資料

估值頁 `/valuation` 使用：

- `quarterly_eps`：單季 EPS，來源為永豐 DJ 季損益頁。
- `kline_technical`：日 K，正式 pipeline 目標為每檔 1280 根，約五年。
- `monthly_pe`：月均價除以當時 TTM EPS。
- `valuation_snapshot`：每檔最新估值快照。
- `stock_theme_cache`：精細族群與熱門題材 tag。

維護順序在 `refresh_pipeline.ensure_valuation_inputs()`：

1. 找出 EPS 少於 4 季的股票。
2. 用 `load_real_eps_sinotrade()` 補 EPS。
3. 用 `build_monthly_pe(years=5)` 重建月均 PE。
4. 用 `rebuild_valuation_snapshot()` 重建估值帶。

靜態匯出會產生全市場列表：

```text
/api/valuation?sort=stock_id&direction=asc&limit=5000
```

前端在靜態模式用這包 JSON 做搜尋、估值帶排序、本益比排序與標籤篩選。不要為了估值表把全市場股票加入 `collect_stock_ids()`，否則會同步匯出全市場逐股 K 線 JSON，檔案數會大增。

## 主題標籤

主題標籤由 `backend/services/stock_theme.py` 維護：

- `rebuild_stock_theme_cache()`：用股票主檔與規則建立初始精細族群與 hot tags。
- `secondary_refine_theme_cache()`：結合公司描述、外部分類與規則，把 `*-其他` 再細分。
- `ai_label_remaining_others()`：有 Gemini/OpenAI key 時才可選擇使用，不是正式部署必要條件。

正式 pipeline 會先跑 deterministic rebuild/refine，再匯出估值表。熱門題材可放在：

- `_TAG_KEYWORDS`：通用關鍵字，例如 HBM、CoWoS、矽光、矽電容。
- `_HOT_TOPIC_OVERRIDES`：高確定個股題材，例如 `6531` 愛普的記憶體設計與矽電容。
- `backend/data/stock_themes.json`：可維護的大量靜態映射。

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
