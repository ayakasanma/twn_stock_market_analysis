# 完全免費靜態部署方案

## 結論

若硬條件是「完全免費」且要讓網頁最快，首選是：

- 平台：Cloudflare Pages Free
- 資料更新：GitHub Actions 排程
- 資料儲存：GitHub Actions cache 內的 SQLite
- 前端資料：排程預先匯出 `frontend/public/static-api/*.json`
- 網頁：Vue/Vite 靜態檔，由 Cloudflare 全球 CDN 提供

這個方案沒有常駐 backend、沒有 Postgres、沒有 Koyeb instance，因此不會因為 DB compute、container uptime 或冷啟動產生費用。使用者開頁時只讀 Cloudflare 靜態檔與 JSON cache，不等待資料抓取。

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

首次部署：

1. 在 GitHub repo secrets 設定 `CLOUDFLARE_API_TOKEN` 與 `CLOUDFLARE_ACCOUNT_ID`。
2. 到 GitHub Actions 手動執行 `Deploy static site to Cloudflare Pages`。
3. `project_name` 可保留預設 `twn-stock-market-analysis`。
4. 首次 `refresh_mode` 建議用 `daily`，若只想測部署可用 `warm`。

workflow 會自動：

1. 還原上一輪 SQLite cache。
2. 補抓/更新資料。
3. 匯出靜態 API JSON。
4. 用 `VITE_STATIC_API=true` build 前端。
5. 用 Wrangler Direct Upload 部署到 Cloudflare Pages。

排程為台北時間平日 17:10，盤後更新一次。這比每天跑多次更省 GitHub Actions 免費分鐘，也足夠支援台股日資料。

## 靜態版功能邊界

靜態版支援預先計算的讀取頁面：

- Dashboard
- 飆風向上股
- 高危險出貨股
- 七因子
- 三重確認
- 技術型態排行
- 估值排行與常用個股估值
- ETF overview/flow/top holdings
- 熱門股票 K 線與籌碼強弱

靜態版不支援即時寫入或長任務：

- 手動補抓資料
- watchlist 寫入
- theme 編輯
- AI/即時技術型態 POST 分析
- 任意股票即時查詢未被預先匯出的資料

若要這些互動功能，需要另開 backend 模式；但那就不再是完全免費且最快的靜態部署。

## 本地驗證

```bash
python -m backend.init_db
python scripts/export_static_api.py --refresh-mode warm --out frontend/public/static-api
cd frontend
VITE_STATIC_API=true npm run build
npm run preview
```

## 官方參考

- Cloudflare Pages pricing: https://pages.cloudflare.com/
- Cloudflare Pages Direct Upload CI: https://developers.cloudflare.com/pages/how-to/use-direct-upload-with-continuous-integration/
- GitHub Actions billing: https://docs.github.com/billing/managing-billing-for-github-actions/about-billing-for-github-actions
