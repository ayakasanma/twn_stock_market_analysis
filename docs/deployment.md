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
4. 首次完整資料建置選 `full`；若只想測部署可用 `warm`，日常盤後則用 `daily`。

workflow 會自動：

1. 還原上一輪 SQLite cache。
2. 補抓/更新 K 線、三大法人、TDCC 最新集保戶數與 ETF 持股。
3. 匯出靜態 API JSON。
4. 用 `VITE_STATIC_API=true` build 前端。
5. 用 Wrangler Direct Upload 部署到 Cloudflare Pages。

匯出器會檢查全市場 `/analysis` 覆蓋率。若台股 analysis fallback 超過 `max(5, ceil(匯出股票數 × 1%))`，workflow 會在 build／Cloudflare 上傳前失敗，保留上一個正式版本；請查看 `_static_export_error` 或 manifest URL entry 的 `error` 修根因，不要調高門檻掩蓋回歸。

策略實驗室另有發布閘門：`/api/market/strategy-lab` 必須為 ready、至少四個 variants 各有 30 筆樣本、至少四個不同家族各自有 30 筆以上樣本外證據，且 `stock_decisions` 覆蓋至少 90% 匯出台股。重複／insufficient 家族不計；匯出器先建立這個單一市場資產，再將對應決策嵌入 entry signals 與既有每股 `/analysis`。

排程為台北時間平日 17:10，盤後更新一次。這比每天跑多次更省 GitHub Actions 免費分鐘，也足夠支援台股日資料。

### 背景抓取資料來源

- K 線：`full` / `bootstrap` 會用免費公開來源補齊低於 1280 根日 K 的全市場台股，讓估值帶有約五年歷史 PE 可用；後續 `daily` 排程用 TWSE/TPEx 公開資料補齊到最新交易日。產業地圖的海外上市領先股另存 `global_indicator_kline` 完整 OHLCV；首次或少於 240 根時抓五年，既有代號每日重疊更新近六個月，`full/bootstrap` 強制回補五年。
- EPS/估值：排程先同步版控核准的法人共識與題材情境，從公開新聞 RSS 發現待覆核候選，並由 TWSE/TPEx MOPS OpenAPI 同步股本。正 EPS 依自身／同業 PE，虧損股依同業 P/S；題材情境永遠不影響自動推薦。
- 主題標籤：排程會重建 `stock_theme_cache` 並做二次 refine；熱門題材可由關鍵字規則、個股 override 或 `stock_themes.json` 維護。
- 三大法人：排程從 TWSE/TPEx 公開資料補齊。
- 集保戶數：排程從 TDCC/政府開放資料的「集保戶股權分散表」抓最新全市場 CSV，寫入 SQLite cache 後再匯出 static API。
- ETF 進出：排程抓 TWSE ETF 清單、MoneyDJ ETF 最新持股；主動式 ETF 可搭配公開 GitHub CSV 歷史快照計算進出。
- 關鍵分點：每日排程用永豐主力免費頁更新所有四碼股票最新日；週日 workflow 每批 240 檔，目標 45 個有效 K 線交易日（約兩個月）。請求會跳過休市、上市前與已有日期，不讓前端開頁時對外抓取。
- 策略回測：Actions 以 `kline_technical` 約五年 OHLCV 預算五個技術策略家族、年度／景氣與 walk-forward 結果。公開文章只定義規則，TWSE／財政部官方頁用來確認成本；文章頁不是每日市場資料來源，分點短歷史也不會冒充五年證據。
- 產業地圖：排程重建電子／AI taxonomy、海外指標、族群動能與價格／供需事件，再匯出單一 v2 地圖 JSON。自動化來源限開放資料；財報狗、櫃買產業價值鏈頁與 AI Stock Map 不得由排程爬取。
- 股票搜尋：全市場台股及已有 K 線的海外上市領先股預先匯出成單一 `/api/market/stock-index`，K 線、分點、自選、估值與 ETF 查詢都在瀏覽器本地比對，不增加即時後端負擔。海外代號使用相同 `/api/stocks/{symbol}/kline?limit=...&tf=D|W|M` 契約，但不匯出台股專用 `/analysis`、籌碼與 ETF 檔案。

使用者開頁時不會觸發資料抓取；資料抓取只在 GitHub Actions 背景執行。集保「最新總戶數」在每次成功排程後可顯示；「週變化」需要 SQLite cache 至少累積兩期 TDCC 資料。

資料庫管理頁 `/data-manager` 會顯示目前 static API 匯出的資料分類、逐股覆蓋率與缺口。線上靜態版不會從瀏覽器直接觸發 GitHub Actions，避免把 GitHub/Cloudflare token 暴露到前端；本機或動態後端模式可在此頁啟動背景 job 並看進度條。

## 儲存容量

目前雲端資料儲存在 GitHub Actions cache 內的 SQLite，再匯出成 Cloudflare Pages 靜態 JSON。這不是 Cloudflare D1。

- GitHub Actions cache：repo cache 預設可到 10GB，適合保存 SQLite 快取。
- Cloudflare D1 Free：帳號 5GB，但單一 D1 database 免費層上限 500MB。
- 240 根全市場日 K 約數十萬筆，通常遠低於 5GB；真正會快速膨脹的是長期分點逐筆、ETF 長期全持股快照與多年全市場財報。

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
- ETF overview/flow/top holdings
- 資料庫狀態與逐股覆蓋率
- 全市場台股及產業地圖海外上市領先股的日／週／月 K 線；台股另有集保戶數、籌碼強弱與 ETF 個股反查
- 自選股（本機瀏覽器保存）與預先計算的快速建倉評估
- 電子／AI 互動產業地圖、價格傳導事件與全站股票名稱搜尋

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
python scripts/export_static_api.py --refresh-mode warm --out frontend/public/static-api
cd frontend
npm test
VITE_STATIC_API=true npm run build
npm run preview
```

首次導入五年策略回測或 cache 中仍有低於 1280 根的舊股時，先手動執行一次 `refresh_mode=bootstrap` 或 `full`；成功後日常排程回到 `daily`。分點 45 日目標由每日小批與週日 240 檔逐步累積，不應在單次部署同時強抓全市場兩個月而造成超時。

## 官方參考

- Cloudflare Pages pricing: https://pages.cloudflare.com/
- Cloudflare Pages Direct Upload CI: https://developers.cloudflare.com/pages/how-to/use-direct-upload-with-continuous-integration/
- GitHub Actions billing: https://docs.github.com/billing/managing-billing-for-github-actions/about-billing-for-github-actions
- TDCC 集保戶股權分散表: https://data.gov.tw/dataset/11452
