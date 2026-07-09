# 雲端部署與資料更新方案

## 結論

此 repo 是 FastAPI + Vue/Vite + SQLAlchemy，並有背景資料更新、篩選快取與較多關聯資料表。最省改動且符合「免費優先」的部署路徑是：

- 平台：Koyeb Web Service（Dockerfile）
- 資料庫：Koyeb Database Service 或其他 Postgres（`DATABASE_URL`）
- 排程：GitHub Actions 盤後呼叫 `/api/admin/refresh-data`
- 前端：由同一個 FastAPI 容器提供 `frontend/dist`

純 Vercel / Cloudflare Workers 不適合目前程式形狀，原因是 backend 不是 edge/serverless handler，而是長駐 FastAPI + SQLAlchemy + 背景任務。要搬到 Workers/D1 會接近重寫 backend。

## 比較

| 方案 | 免費程度 | 速度/冷啟動 | 適配度 | 判斷 |
| --- | --- | --- | --- | --- |
| Koyeb Web + Postgres | 免費 web service；免費 Postgres 有 1GB data / 5h compute limit | Free web service 1 小時無流量會 scale to zero | 可直接跑 Docker/FastAPI | 本 repo 最省改動的免費方案 |
| Supabase Postgres + 任一 backend | DB 免費 500MB | DB 可用，但 backend 仍需另外找平台 | DB size 對全市場 K 線偏緊 | 可作替代 DB，不作首選 |
| Neon Postgres + 任一 backend | DB 免費 0.5GB / 100 CU-hr | scale to zero；喚醒快 | DB size 對此專案偏緊 | demo 可用，全市場資料偏小 |
| Vercel | frontend 與 serverless 很快 | Hobby cron 每日一次；serverless 不適合長任務 | FastAPI 可改成 function，但排程/持久化不適合 | 不選 |
| Cloudflare Pages/Workers/D1 | edge 很快；D1 免費 500MB | worker 快，但 CPU/架構限制 | 需要重寫成 Workers/D1 | 不選 |
| Render/Railway/Fly.io | 免費條件或永久免費性較弱 | free/low-cost 有冷啟動或需付費 | 容器適配佳 | 若願付小額，可再評估 |

## 必要環境變數

在平台設定：

```env
DATABASE_URL=postgres://USER:PASSWORD@HOST/DBNAME
ADMIN_REFRESH_TOKEN=<long-random-token>
SCHEDULER_ENABLED=true
SCHEDULER_TIMEZONE=Asia/Taipei
AUTO_BOOTSTRAP_ETF_ON_START=false
DATA_REFRESH_BOOTSTRAP_LIMIT=250
DATA_REFRESH_BOOTSTRAP_BARS=180
DATA_REFRESH_MAX_WORKERS=3
DATA_REFRESH_MAINFORCE_LIMIT=1200
```

在 GitHub repo secrets 設定：

```env
KOYEB_API_TOKEN=<koyeb-personal-access-token>
DATABASE_URL=<same-postgres-url-as-app>
APP_BASE_URL=https://<your-app>.koyeb.app
ADMIN_REFRESH_TOKEN=<same-token-as-app>
```

## 正式部署

本 repo 已提供手動觸發的 GitHub Actions workflow：`Deploy to Koyeb`。

部署前需要完成：

1. 在 Koyeb 建立 Database Service，建議免費層先選 `was` region、PostgreSQL 17、`free` instance。複製完整 connection string 作為 `DATABASE_URL`。
2. 在 Koyeb 產生 Personal Access Token，存到 GitHub repo secret `KOYEB_API_TOKEN`。
3. 在 GitHub repo secrets 設定 `DATABASE_URL` 與 `ADMIN_REFRESH_TOKEN`。
4. 若 repo 仍是 private，Koyeb 帳號需要已授權 GitHub App 存取 `ayakasanma/twn_stock_market_analysis`。
5. 到 GitHub Actions 手動執行 `Deploy to Koyeb`，輸入 `region=was`、`instance_type=free`。

部署成功後，把 Koyeb public URL 存到 GitHub repo secret `APP_BASE_URL`，再手動執行一次 `Refresh market data` workflow，mode 建議先用 `warm` 驗證，再用 `daily` 建立/更新資料。

## 排程策略

1. 盤後 16:45 Asia/Taipei：補齊 TWSE/TPEx K 線與法人、更新主力分點、更新 ETF、重建估值、預熱篩選快取。
2. 晚間 21:40 Asia/Taipei：再跑一次，補較晚揭露的 ETF 持股。
3. 使用者進站時主要讀 DB/cache，不再由頁面請求觸發長時間初始化。

## 首次資料量

`DATA_REFRESH_BOOTSTRAP_LIMIT=250` 與 `DATA_REFRESH_BOOTSTRAP_BARS=180` 是雲端免費層建議值，先抓較活躍的股票與近半年日 K，讓 DB size、首次 bootstrap 時間與免費 DB compute 都可控。若改成全市場 1280 根 5 年日 K，免費 DB 很容易接近容量與 compute 上限。

## 免費層限制

這是「免費優先」方案，不是無限制 production 架構。Koyeb Free Web Service 會在 1 小時無流量後 scale to zero，下一次請求會有冷啟動；免費 web region 也不是台灣/新加坡。若要台灣使用者長時間維持低延遲，下一階段建議升級到 Singapore 區域的小型 web instance，或改成 Cloudflare Pages + 重寫 backend/API 快取層。

## 驗證

本地驗證：

```bash
python -m backend.init_db
python scripts/refresh_pipeline.py --mode warm
cd frontend && npm run build
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --loop asyncio
```

雲端部署後驗證：

```bash
curl https://<your-app>.koyeb.app/api/health
curl -X POST "https://<your-app>.koyeb.app/api/admin/refresh-data?mode=daily&background=true" \
  -H "x-admin-token: <token>"
curl https://<your-app>.koyeb.app/api/jobs/<job_id>
```

## 官方參考

- Koyeb instance limits: https://www.koyeb.com/docs/reference/instances
- Koyeb database limits: https://www.koyeb.com/docs/databases
- Koyeb FastAPI deploy guide: https://www.koyeb.com/docs/deploy/fastapi
- Vercel Cron limits: https://vercel.com/docs/cron-jobs/usage-and-pricing
- Cloudflare Workers limits: https://developers.cloudflare.com/workers/platform/limits/
- Cloudflare D1 limits: https://developers.cloudflare.com/d1/platform/limits/
- Neon pricing: https://neon.com/pricing
- Supabase pricing: https://supabase.com/pricing
