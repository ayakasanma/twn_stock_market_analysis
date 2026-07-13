# 策略實驗室與回測契約

## 定位

`backend/services/strategy_lab.py` 是依公開文章概念做的獨立、可重現實作，不是文章作者授權產品，也不沿用案例文章宣稱的勝率。正式頁面必須把結果描述為研究輔助，不得寫成保證獲利或作者認證。

既有飆風、高風險、三重確認與七因子頁負責「今日籌碼條件」；策略實驗室負責可以由歷史 OHLCV 一致重建的五年技術基線。分點、法人與 TDCC 歷史較短時，只能作今日或近期確認，不可把技術基線包裝成五年完整籌碼回測。

## 策略家族

每個家族同時保留公開規則基線與一個事前定義的優化版，避免只展示調參後最好看的版本：

| 家族 | 基線 | 優化檢驗 |
| --- | --- | --- |
| `breakout` | 60 日壓力、量增、月線向上 | 限制單日漲幅／月線乖離，空頭不追 |
| `boll_squeeze` | 帶寬小於 5%、月線日斜率至少 0.4% 後突破上軌 | 加量價確認與禁追條件 |
| `ma20_pullback` | 多頭排列、回月線、量縮 | 加中期續強與盤勢確認 |
| `floor_reversal` | 自身一年負乖離尾端、黑 K、二倍量 | 只在盤整／空頭並排除加速破底 |
| `distribution_warning` | 高檔爆量黑 K | 加跌破 5MA／非多頭確認；這是避開訊號，不是假設放空 |

公開參考網址與每個 variant 的 `source_urls` 一起輸出。不得複製文章全文、圖片、付費 UI 或不可再散布的資料。

## 不可變更的回測防呆

- 訊號只使用交易日 `t` 收盤後已知欄位；成交價是 `t+1` 開盤，不可用訊號日收盤成交。
- 指標全部是 trailing window。新增未來資料後，舊日期的 features 與 masks 必須不變。
- `open/high/low/close` 必須完整且為正、`volume` 必須大於零；停牌／無成交的零量 placeholder 不得進入 feature、持有期、盤勢或今日決策。
- 多單成本採買賣各 0.1425% 手續費、賣出 0.3% 證交稅、每邊 10 bps 滑價。這是保守的完整費率假設，不假設券商折扣；修改時需同步 payload、測試與本文件。
- 同一根日 K 同時碰到停損與停利時採停損先發生；跳空跌破停損用開盤價離場。
- 決策卡的 stop、target、7% trailing 與 time stop 必須直接使用該 variant 的回測參數；不可顯示另一套未驗證的 2R/3R 計畫。
- 漲停鎖死且無法合理成交的隔日開盤訊號略過，並計入 `coverage.skipped_trades`。
- `distribution_warning` 的報酬是避開後續跌幅的效益，不扣虛構放空成本，也不可標示成可放空策略。
- 缺少分點、法人、TDCC 或歷史 K 線時是 `unknown` / `insufficient`，不得補零、降低門檻或用其他來源冒充。

## 驗證指標

主要判斷是扣成本後平均期望值，不是單獨勝率。每個 variant、年度、景氣 regime、持有期與 walk-forward 至少保留：

- `sample_count`
- `win_rate_pct` 與 Wilson 95% `win_rate_ci95`
- `avg_return_pct`、`median_return_pct`
- `profit_factor`
- `max_drawdown_pct`（等權重、依出場日 cohort 曲線；不是可直接交易的投組回撤）
- `avg_mfe_pct`、`avg_mae_pct`
- `stability_grade`

景氣狀態由當日全市場站上 MA20 的廣度、20 日中位報酬與 trailing 波動度分成 `bull|range|bear` × `normal_vol|high_vol`。walk-forward 只用測試年 1 月 1 日前「已完成出場、結果已可觀察」的交易挑選同家族 variant，再測下一個曆年；12 月訊號若到 1 月才出場，不得提前放進 1 月的訓練集。

## 個股決策語意

`stock_decisions` 對每個有 K 線的四碼股票只輸出一筆當日決策：

- `buy_on_confirmation`：觸發後三根內且未過度乖離，可在確認後分批。
- `wait_pullback`：有近期訊號但不宜追價，只等月線／突破區回測。
- `avoid_or_reduce`：出現高檔轉弱 veto，優先於多方訊號。
- `wait_for_signal`：目前沒有有效訊號；不製造買點，`entry.range=[]`。
- `wait_chip_confirmation`：技術訊號存在，但近 5 日分點主力續買、TDCC 小額級距戶數下降、TDCC 總戶數下降未全數可用且通過；三項必須全過才可升級為買進。
- `wait_backtest_evidence`：技術訊號存在，但同家族 walk-forward 樣本外淨期望不大於 0、Profit Factor 不大於 1，或樣本少於 30。此狀態不得顯示進場區、停損或目標，也不得由高建倉分數覆蓋。

`current_signals` 只列目前有效觸發，可能一檔多策略；每個家族的今日規則必須使用最近一個 walk-forward fold 實際選出的 variant，不得固定挑「優化版」或事後最好看的版本。`stock_decisions` 每檔最多一筆，供 entry signals 與個股 analysis 使用。`backtest.stock` 只計該 selected variant 在該股的實際樣本。

「樣本可評估」與「可執行」是兩件事。`evidence_policy` 只有在樣本外 `sample_count>=30`、扣成本 `avg_return_pct>0` 且 `profit_factor>1` 時才讓該家族產生技術買進／減碼建議；否則保留研究訊號但套用 `wait_backtest_evidence`。分點＋投信同步賣出的近期 exit veto 仍可獨立成立。

entry signals 會再把估值、價格位置、法人、ETF 與分點分數合併為 `integrated` 判斷。即使技術＋近期籌碼通過，若綜合建倉分數低於 62 或估值為昂貴／瘋狂，最終仍是等待，不可讓技術卡覆蓋風險 veto。

出場另有近期 veto：近 5 日分點主力與近 2 日投信同時淨賣時，`exit_alert.triggered=true`，entry signal 最終改為避開／減碼。公開規則另提到投信持股超過 15% 的出場準備，但目前沒有可長期、可稽核的權威持股比例序列，因此明示 `unavailable_no_authoritative_holding_series`，不可自行估算成已通過或失敗。

## 資料與更新

- 台股 K 線 authority：`kline_technical`，成交量永遠是張。正式 `full/bootstrap` 對低於 1280 根者補至約五年；`daily` 重疊補最新交易日並維持長度。
- 分點 authority：`daily_chip`，買賣是張。每日更新全市場最新一日；週日 workflow 每批 240 檔，目標 45 個實際交易日，約兩個月。新股目標為 `min(45, 視窗內有效 K 線交易日)`，不會重試不存在的上市前日期。
- 歷史分點 loader 只根據每檔 `kline_technical` 的有效交易日建立請求：OHLC 完整且為正、成交量大於零；跳過零量停牌、週末、休市、上市前日期及已有資料。SQLite 的文字日期必須先轉為 `date`。
- 法人 `institutional_daily.buy/sell` 是股；所有策略／UI payload 在相減後除以 1000 轉張。不可對 `daily_chip` 再除 1000。
- 近期上市股可以少於 1280 根，但需在 coverage 標成 underfilled/recent listing；不可為了達標偽造上市前資料。

## API 與靜態匯出

- 動態 API：`GET /api/market/strategy-lab`；只有維運者需要時才用 `force=true` 重建。
- 靜態 canonical URL：`/api/market/strategy-lab`，只產生一個全市場 JSON。
- `/api/market/entry-signals?limit=5000` 會嵌入對應 `strategy_validation`、追價判斷與出場計畫。
- `/api/stocks/{stock_id}/analysis` 會嵌入單一 `strategy_decision`。不要建立「每股 × 每策略」檔案。
- snapshot 保存於 `strategy_lab_snapshot`，以 `as_of + MODEL_VERSION + source_watermark` 讀取，僅留最近五日。watermark 追蹤 K 線、分點、法人與 TDCC 的列數／最新日期／最後 rowid，以及策略實際使用數值欄位的總和與 rowid 加權總和，所以同日原列覆寫也會失效；正式靜態匯出在 mutating refresh 後仍固定 `force=True` 重算一次，作為最終防線。
- 大市場發布閘門要求 status ready、至少四個有 30 筆以上樣本的 variant、至少四個各自有 30 筆以上樣本外證據的不同家族，以及至少 90% 匯出台股具有 `stock_decisions`。重複或 insufficient 的家族物件不可湊數；閘門失敗應保留上一版。
- `coverage.branch` 同時回傳市場可見日期、個股 90 日視窗中位覆蓋天數與 `stocks_with_45_days`；UI 不可只用市場曾出現過 45 個日期就宣稱每檔都已達標。

## 已知限制

- OHLC 尚未完整還原除權息，價格報酬不含現金股利。
- 日 K 無法知道同根 K 棒內的真實成交順序，因此採保守停損先發生。
- 股票池主要是目前 `stock_basic` 股票，可能有下市櫃標的未納入的存活者偏誤。
- 重疊訊號不是一個已配置資金的可交易投組；回撤只是 cohort 診斷。
- 五年技術基線不能證明只有約 45 日歷史的分點因子也有五年有效性。

## 驗證指令

```bash
SCHEDULER_ENABLED=false ./venv/bin/python -m unittest discover -s tests -v
SCHEDULER_ENABLED=false ./venv/bin/python scripts/export_static_api.py --refresh-mode none --out frontend/public/static-api
cd frontend && VITE_STATIC_API=true npm run build
```

正式部署後另檢查 `/static-api/api_market_strategy-lab.json`、`_manifest.json` 的策略閘門欄位，並抽查至少一檔 `buy`、一檔 `wait`、一檔 `avoid` 的個股 K 線頁。
