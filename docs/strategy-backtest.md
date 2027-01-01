# 策略實驗室與回測契約

## 定位

`backend/services/strategy_lab.py` 是依公開文章概念做的獨立、可重現實作，不是文章作者授權產品，也不沿用案例文章宣稱的勝率。正式頁面必須把結果描述為研究輔助，不得寫成保證獲利或作者認證。

既有飆風、高風險、三重確認與七因子頁負責「今日籌碼條件」；策略實驗室負責可以由歷史 OHLCV 一致重建的技術基線。正式資料先以約 1,280 根／五年為最低基線，再由獨立 workflow 漸進補到最多約 2,520 根／十年；實際回測區間必須依個股 coverage 顯示。分點、法人與 TDCC 歷史較短時，只能作今日或近期確認，不可把技術基線包裝成同期間的完整籌碼回測。

## 策略家族

每個家族保留公開規則基線與少量事前定義的條件／出場版本，避免只展示調參後最好看的版本。Model v9（`open-data-strategy-research-v9`，9 個家族共 28 個預先宣告版本：12 個 `bracket_trailing`、13 個 `time_or_emergency_stop`、3 個 `avoidance_horizon`）不降低樣本外門檻，而是明確區分三種出場／評估政策：多方既有 `bracket_trailing` 使用停損、停利與達 +8% MFE（盤中最大有利浮盈）後自次根 K 棒生效的移動停利（將停損上移至 `max(原停損, 進場價 +1% 保本下限, 區間高點回撤 7%)`，避免同根高→低假性洗盤）；`time_or_emergency_stop` 持有到預定日數，只保留災難停損，不設固定目標或移動停利；避跌家族固定為 `avoidance_horizon`，只衡量固定觀察期的避跌效益，不模擬放空，也不輸出停損、目標或移動停利。

| 家族 | 基線 | 條件／出場檢驗 |
| --- | --- | --- |
| `breakout` | 60 日壓力、量增、月線向上 | 限制單日漲幅／月線乖離，空頭不追；另測 20 日持有＋20% 災難停損（`breakout_hold20` 與中期多頭 `breakout_trend_hold20`） |
| `boll_squeeze` | 帶寬小於 5%、月線日斜率至少 0.4% 後突破上軌 | 加量價確認與禁追條件（確認版 `boll_squeeze_confirmed` 改採前日帶寬 `< 10%` 修正斜率矛盾）；另測 20 日持有＋15% 災難停損（`boll_squeeze_hold20`） |
| `ma20_pullback` | 多頭排列、回月線、量縮 | 加中期續強與盤勢確認；另測長多量價 20 日持有＋15% 災難停損（`ma20_pullback_hold20`） |
| `floor_reversal` | 自身一年負乖離尾端、黑 K、二倍量 | 只在盤整／空頭並排除加速破底；另測 20 日修復持有＋15% 災難停損（`floor_reversal_hold20`） |
| `distribution_warning` | 高檔爆量黑 K | 加跌破 5MA／非多頭確認，與 3 日短線爆量黑 K 警示（`distribution_warning_short3d`）；這是避開訊號，不是假設放空 |
| `persistent_momentum` | 六個月中至少五個月正報酬、126 日相對強度前 20%、季線之上且具基本流動性 | 提高相對強度門檻、排除空頭與極端單日漲跌；另測 20 日持有＋20% 災難停損；依公開台股動能研究與 FinLab 公開文章獨立實作 |
| `signed_volume_continuation` | 方向成交量 20 日比率、20 日動能與均線多頭共同確認 | 提高方向成交量門檻，限制追高與異常量比；另測 20 日持有＋20% 災難停損；依公開台股 signed-volume 研究獨立實作 |
| `trend_filtered_reversion` | MA120 高於 20 根前、收盤在 MA120 上、MA60 > MA120，5 日跌幅 -3% 至 -10%，成交量至少 500 張且近 20 日成交金額中位數至少 2,000 萬 | 同樣趨勢與流動性下將 5 日跌幅提高至 -5% 門檻；兩版均隔日開盤進、最多 10 日、8% 災難停損。這是受短期反轉／流動性文獻啟發的台股假說，不是論文複製。 |
| `annual_high_proximity` | 足 252 根有效 K 棒，收盤距期間最高價不超過 5%，收盤 > MA60 > MA120，並符合上述流動性限制 | 近高 2% 較嚴版本；兩版均隔日開盤進、最多 20 日、12% 災難停損。52 週高點文獻主要是海外股票與不同持有期，不能移植其獲利宣稱。 |

公開參考網址與每個 variant 的 `source_urls` 一起輸出。不得複製文章全文、圖片、付費 UI 或不可再散布的資料。

## 不可變更的回測防呆

- 訊號只使用交易日 `t` 收盤後已知欄位；成交價是 `t+1` 開盤，不可用訊號日收盤成交。
- 指標全部是 trailing window。新增未來資料後，舊日期的 features 與 masks 必須不變。
- `open/high/low/close` 必須完整且為正、`volume` 必須大於零；停牌／無成交的零量 placeholder 不得進入 feature、持有期、盤勢或今日決策。
- 多單成本採買賣各 0.1425% 手續費、賣出 0.3% 證交稅、每邊 10 bps 滑價。這是保守的完整費率假設，不假設券商折扣；修改時需同步 payload、測試與本文件。
- 同一根日 K 同時碰到停損與停利時採停損先發生；跳空跌破停損用開盤價離場。
- 決策卡的 stop、target、trailing 與 time stop 必須直接使用該 variant 的回測參數；`time_or_emergency_stop` 顯示災難停損與 20 日 time stop，`targets=[]`、`trailing_stop_pct=null`、`risk_reward=null`，不可偷偷套用另一套 2R/3R 計畫。`avoidance_horizon` 只顯示固定觀察期／避跌效益，entry、stop、targets、trailing 與 risk/reward 都必須為空。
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

景氣狀態由當日全市場站上 MA20 的廣度、20 日中位報酬與 trailing 波動度分成 `bull|range|bear` × `normal_vol|high_vol`。walk-forward 只用測試年 1 月 1 日前「已完成出場、結果已可觀察」的交易挑選同家族 variant，再測下一個曆年；12 月訊號若到 1 月才出場，不得提前放進 1 月的訓練集。family 的 `horizons` 只彙總各測試折實際選中版本的 test rows，不可把同年未選 variant 混入，否則會把事後最佳持有期誤當成 OOS。

v9 額外在**已選中的樣本外測試交易**上，記錄不同股票數、正淨報酬測試年數／總測試年數、最差測試年淨平均，以及每筆在既有完整成本之外再扣 0.20 個百分點後的平均、PF 與勝率。這是敏感度診斷，不是重選版本、正式成交成本估計或另一個免責獲利門檻；避跌家族不假裝放空，也不套多單成本。頁面預設只列後端既定 `family_gates` 通過的多方家族，可切換看全部研究假說；排序只能取樣本外結果，不得以全期 variants 推導可執行性。

## 個股決策語意

`stock_decisions` 對每個有 K 線的四碼股票只輸出一筆當日決策：

- `buy_on_confirmation`：觸發後三根內且未過度乖離，可在確認後分批。
- `wait_pullback`：有近期訊號但不宜追價，只等月線／突破區回測；`ma20_pullback` 對應其月線回測規則，其餘非回檔家族不再以未回測月線掛單價標示 `backtest_rule_aligned=true`。
- `avoid_or_reduce`：出現高檔轉弱 veto 或近期 `exit_alert`，優先於多方訊號並同步寫入 `final_decision`。
- `wait_for_signal`：目前沒有有效訊號；不製造買點，`entry.range=[]`。
- `wait_chip_confirmation`：技術訊號存在，但去共線化後的近期籌碼確認未通過——需近 5 日資金流（分點 5 日淨買，或新鮮外資＋投信 5 日淨買且佔量 ≥0.5%，且雙邊皆無 `≤ -1.5%` 重賣）通過，且新鮮集保（≤21 日，合併小額與總戶數為單一 `tdcc_concentration`）未同步發散；若 TDCC 超過 `MAX_TDCC_STALE_DAYS = 21` 日未更新則標記 `tdcc_stale=true`／`unknown`，改依已驗證資金流放行而不再以過期資料鎖死。
- `wait_backtest_evidence`：技術訊號存在，但同家族 walk-forward 樣本外淨期望不大於 0、Profit Factor 不大於 1，或樣本少於 30。此狀態不得顯示進場區、停損或目標，也不得由高建倉分數覆蓋。
- `wait_entry_open`：隔日開盤進場家族（`trend_filtered_reversion`、`annual_high_proximity` 以及 `persistent_momentum`／`signed_volume_continuation` 之 `time_or_emergency_stop` 變體）即使樣本外證據過關，今日也只知道收盤後訊號；隔日開盤尚未出現，不能沿用收盤價臆造可執行 entry/stop/target 或套用未回測之月線回檔掛單價。僅顯示研究規則（含 `research_execution.reference_close_stop`）與下一步觀察，後續仍受籌碼與估值 veto。
- **隔日轉強確認觸價買單（`confirmation_order`，`buy_stop_limit_p1_p3_v1`）**：經 10 年全市場 Point-in-Time 實證，被動低接限價單（掛平盤、-1%／-2%、MA5 或 3 日拉回）在所有順勢家族皆因逆向選擇（漏掉大漲贏家、100% 承接轉弱股）顯著落後隔日開盤，故系統絕不提供低接掛單價。反之，針對預先宣告且 10 年樣本外驗證具正面過濾效益的三個家族（`CONFIRMATION_ORDER_FAMILIES = {"annual_high_proximity", "ma20_pullback", "signed_volume_continuation"}`），`evaluate_confirmation_order_families()` 直接沿用同家族既定 Walk-Forward 逐年選中版本（零重選、零調參），以官方升降單位計算 `trigger_price = _ceil_tw_tick(close × 1.01)` 與 `limit_cap_price = _floor_tw_tick(close × 1.03)`（限次一交易日有效，盤中上限限價採嚴格排隊 `low < cap`，盤中成交當日仍保守計停損、不偷看當日高點，並計入買方 `15 bps` 滑價與 `30 bps` 重滑價壓力診斷）。當日新鮮訊號（`signal_age_bars == 0`）僅在父家族與觸價門檻雙雙通過、且未遭籌碼確認／`exit_alert`／綜合估值（`昂貴`/`瘋狂`）或低分（`< 62`）與歷史日期落差攔截時，才輸出 `confirmation_order` 具體觸價與上限價格。

每筆決策另有 `market_view`，無論是否已有可執行訊號，都必須輸出 `bullish` 或 `bearish` 的當下方向傾向、`-100..100` 分數、信心、`conviction`（`low <15`／`medium <35`／`high ≥35`）、`factor_scope="ohlcv_trend_defense"`、`horizon_label="5–20日量價防禦"` 與實際 coverage。為消除對稱波動度處罰強勢上漲波動與 5 日 Spearman 偏態倒掛（純對稱低波 20 日 Q5−Q1 反而為負 `-0.501%`、且造成 67.7% 多方訊號自相矛盾），`market_view` 方向核心由 `mv_low_vol_only_v1` 升級為 **`mv_ahp_downside_vol_v2`：60% 年度高點接近度（`annual_high_proximity`，以 `0.75` 為中心線性映射 `[0.50, 1.00]`）＋40% 下檔半波動防禦（`downside_volatility20` 跨斷面低波排序，僅懲罰負報酬日波動而不處罰上漲突破）**，在 `1.00` 總權重預算中對應 `0.54`／`0.36` 搭配 `0.10` `theme_opportunity`，模型版本維持 `open-data-strategy-research-v9` 並以 watermark `market_view_calibration` 自動失效舊快取。缺少可用因子（例如新股未滿 252 根無 `annual_high_proximity` 或單股日期無跨斷面 `volatility`）時維持 unknown 並從分母排除，絕不補零；**未滿 252 根缺少 `annual_high_proximity` 時，信心一律封頂為 `medium`（絕不輸出 `high`）**。題材只是一個最高 10% 權重的機會 overlay：已確認產品／公司揭露／驗證導入／市場敘事依證據狀態給不同強度。有可追溯來源的未實現題材不能只因尚未貢獻營收就被排除，應保留為 qualification/ramp 或 market-narrative opportunity；但它不能進入歷史標籤、不能代表已量產或已實現營收，也不能繞過樣本外 evidence gate。即使沒有其他因子，仍以當日 K 棒的確定性 tie-breaker 給方向，但信心必須維持 low。

`current_signals` 只列目前有效觸發，可能一檔多策略；每個家族的今日規則必須使用最近一個 walk-forward fold 實際選出的 variant，不得固定挑「優化版」或事後最好看的版本。`stock_decisions` 每檔最多一筆，供 entry signals 與個股 analysis 使用。沒有 active signal 時，僅當 `market_view` 偏空且短線過熱（`ret5_pct ≥ 5%` 或 `ma20_gap_pct ≥ 8%`）才監看 `distribution_warning`；其餘個股依自身相對動能與趨勢監看 `annual_high_proximity`、`persistent_momentum`、`breakout` 或 `ma20_pullback`，不再把非過熱的偏空／高波強勢股一律標記為 `distribution_warning`（近期 `exit_alert` 觸發時以 `final_decision="avoid_or_reduce"` 疊加警示而不覆寫原監看家族與回測數據）。`backtest.stock` 只計該 selected variant 在該股的實際樣本。

「樣本可評估」與「可執行」是兩件事。`evidence_policy` 只有在樣本外 `sample_count>=30`、扣成本 `avg_return_pct>0` 且 `profit_factor>1` 時才讓該家族產生技術買進／減碼建議。唯一的表示例外是「沒有任何虧損交易」：此時 JSON 的 `profit_factor=null` 代表數學上的無限大，只有 `win_rate_pct=100` 且其他門檻都通過時才視為 PF 分支通過；一般缺值不可套用這個例外。未通過則保留研究訊號但套用 `wait_backtest_evidence`。分點＋投信同步賣出的近期 exit veto 仍可獨立成立。

entry signals 會再把前瞻估值與 `eps_grade`、價格結構與下檔半波動、5/20 日外資投信佔量資金流、ETF 與分點分數合併為 `integrated` 判斷。即使技術＋近期籌碼通過（涵蓋 `buy_on_confirmation` 與 `wait_pullback`），若綜合建倉分數低於 62 或估值為昂貴／瘋狂，最終仍是 `wait_integrated_confirmation` 並清空進場／停損價，不可讓技術卡覆蓋風險 veto（同樣會清空 `confirmation_order`）。

出場另有近期 veto：以 `strict_recency=True` 確保投信資料新鮮（≤3 交易日），並要求近 5 日分點主力佔量賣超 `≤ -1.5%` 且近 2 日投信佔量賣超 `≤ -1.0%`（僅在缺成交量比例時退回分點 `≤ -50` 張且投信 `≤ -20` 張）時，`exit_alert.triggered=true`，於 Strategy Lab 與 entry signal 同步輸出 `final_decision="avoid_or_reduce"`（避開／減碼）並清空可執行價位。公開規則另提到投信持股超過 15% 的出場準備，但目前沒有可長期、可稽核的權威持股比例序列，因此明示 `unavailable_no_authoritative_holding_series`，不可自行估算成已通過或失敗。

## 資料與更新

- 台股 K 線 authority：`kline_technical`，成交量永遠是張。正式 `full/bootstrap` 對低於 1,280 根者補至約五年；`daily` 重疊補最新交易日並維持長度。`.github/workflows/backfill-kline-history.yml` 在平日 19:30 與週六 11:00 以 FinMind `TaiwanStockPrice` 漸進補至最多十年／約 2,520 根；候選先跑未嘗試股票，並在首次輪替內優先較早上市／可補歷史較長者，再依最舊 attempt 重試 `partial_retry`／`failed`。排程預設 240 檔，沒有 `FINMIND_TOKEN` 時即使要求更大 limit，腳本也會把 effective limit 硬限制為 240。`kline_history_backfill.status` 為 `complete`、`full_range_complete`、`recent_listing_complete`、`partial_retry` 或 `failed`；若 cache 原本已具完整十年區間或可證明是近期上市，本輪來源回傳 `loaded=0` 仍可正確標成對應 complete，不可誤判 failed。完成狀態同時要求末端仍屬近期且交易日密度合理；以廣度足夠的市場實際交易日排除休市，無可靠市場日曆才退回 70% 平日門檻，因此不要求不存在的精確 2,520 根，也不接受只有首末日期的稀疏回應。FinMind `Trading_Volume` 原始單位是股，寫入時必須除以 1,000 轉張。
- 分點 authority：`daily_chip`，買賣是張。每日 16:20 更新全市場最新一日；歷史由獨立 workflow 在平日 22:20 每批 60 檔、週日 02:20 每批 240 檔回補，23:05 watchdog 會補派缺失的平日批次，目標 60 個實際交易日。新股目標為 `min(60, 視窗內有效 K 線交易日)`，不會重試不存在的上市前日期。
- 歷史分點 loader 只根據每檔 `kline_technical` 的有效交易日建立請求：OHLC 完整且為正、成交量大於零；跳過零量停牌、週末、休市、上市前日期及已有資料。SQLite 的文字日期必須先轉為 `date`。
- 法人 `institutional_daily.buy/sell` 是股；所有策略／UI payload 在相減後除以 1000 轉張。不可對 `daily_chip` 再除 1000。
- 近期上市股可以少於 1,280 或 2,520 根，但需在 coverage／audit 標成 underfilled 或 recent listing；不可為了達標偽造上市前資料。

## API 與靜態匯出

- 動態 API：`GET /api/market/strategy-lab`；只有維運者需要時才用 `force=true` 重建。
- 靜態 canonical URL：`/api/market/strategy-lab`，只產生一個全市場 JSON。
- `/api/market/entry-signals?limit=5000` 會嵌入對應 `strategy_validation`、追價判斷與出場計畫。
- `/api/stocks/{stock_id}/analysis` 會嵌入單一 `strategy_decision`。不要建立「每股 × 每策略」檔案。
- snapshot 保存於 `strategy_lab_snapshot`，以 `as_of + MODEL_VERSION + source_watermark` 讀取，僅留最近五日。watermark 追蹤 K 線、分點、法人與 TDCC 的列數／最新日期／最後 rowid，以及策略實際使用數值欄位的總和與 rowid 加權總和，所以同日原列覆寫也會失效；正式靜態匯出在 mutating refresh 後仍固定 `force=True` 重算一次，作為最終防線。
- 正式靜態匯出先要求至少 1,800 檔四碼台股並包含 8358；8358 的 D/W/M K 線與 `/analysis` 四個資產都必須 computed/nonempty，不能使用全市場 1% 容錯。策略大市場發布閘門另要求 `status=ready`、九個指定 family ID 全數存在、至少四個有 30 筆以上樣本的 variant、至少四個各自有 30 筆以上樣本的不同家族，且至少一個多方家族同時通過樣本外 n≥30、扣成本淨期望 >0、PF>1。新增家族即使樣本不足也須明確標 `insufficient`；它們不降低既有 actionable 門檻。`stock_decisions` 缺口與無效 `market_view` 缺口各自不得超過 `max(5, ceil(股票數 × 1%))`；重複／不足家族不可湊數。2026-07-13 正式 cache 唯讀驗證有三個多方家族通過，因此此門檻是經正式資料證實後才啟用，不能為湊數放寬 n／期望值／PF。任一閘門失敗都應保留上一版。
- `.github/workflows/validate-strategy-research.yml` 在策略 PR／手動 dispatch 時還原最新正式 cache，但只用 restore action 並先建立 runner 私有副本。`scripts/export_strategy_research.py` 對副本採 SQLite `mode=ro`＋`PRAGMA query_only=ON`，直接呼叫 `build_strategy_lab_payload()`、套用上述同一個 production validator，產出 compact summary 與 full payload；它不使用 snapshot、不保存 `static-market-db-`／SQLite cache、不抓外部資料也不部署（Python dependency cache 可照常使用）。這是合併前的研究證據，不取代正式 deploy 的 freshness 與 asset gates。
- `coverage.branch` 同時回傳市場可見日期、個股視窗中位覆蓋天數、`target_trading_days=60`、`stocks_with_60_days` 與相容用的 `stocks_with_45_days`；UI 應優先讀 `stocks_with_target_days`，不可只用市場曾出現過 60 個日期就宣稱每檔都已達標。

## 已知限制

- OHLC 尚未完整還原除權息，價格報酬不含現金股利。依 `docs/reports/strategy_regression_analysis.md` 十年除權息敏感度審計，全市場 `13,923` 次除息事件中有 `13,922` 次（`99.99%`）低於現行 `35%` 斷層隔離門檻（含 `2,901` 次 `>= 5%` 跳空，例如 `2603` 於 `2026-06-17` 除息 16 元原始隔夜跳空 `-10.204%` vs 還原 `-3.178%`），在 9 個基準變體 `223,046` 筆配對交易中造成 `1,607` 筆幽靈停損、跨家族平均報酬低估 `+0.096%`。
- 日 K 無法知道同根 K 棒內的真實成交順序，因此採保守停損先發生。
- 股票池主要是目前 `stock_basic` 股票，可能有下市櫃標的未納入的存活者偏誤。
- 重疊訊號不是一個已配置資金的可交易投組；回撤只是 cohort 診斷。
- 最長十年的技術基線不能證明只有約 60 日歷史的分點因子也有相同期間的有效性；尚未完成長歷史回補的股票只能宣稱其實際 coverage。

## 離線全策略歷史回歸、Walk-Forward 參數補正與點時（PIT）防呆

- **封存實證報告與校正閘門硬化**：`docs/reports/strategy_regression_analysis.md` 與 `docs/reports/strategy_regression_summary.json`（`strategy-regression-summary-v1`，`as_of = 2026-12-24`）覆蓋全系統 22 個 canonical 策略與 28 個 Strategy Lab 變體。後續對 `strategy_optimizer.py` 的統計閘門再硬化：`market_view` 選權改採「Newey-West 滯後修正 RankIC-IR＋5 日／20 日 Q5−Q1 報酬價差」複合目標並要求樣本外多空價差（`bull_bear_spread_pct > 0`），其 DSR 改採跨候選 IC-IR 變異與 Newey-West 有效樣本數；長歷史策略（≥250 交易日之家族與候選）的 DSR 則使用同層級試次變異數，避免短視窗（6–11 日）選股器極端 Sharpe 污染 10 年策略檢定。
- **M1 點時（PIT）硬化選用契約**：為支援歷史回歸而不改動既有線上預設，10 個服務已補齊防前瞻選項——`screening_triple_confirmation(..., pit_strict=True, group_map=...)`（月營收次月 10 日、季報 EPS Q1 5/15／Q2 8/14／Q3 11/14／Q4 次年 3/31 法定延遲）、`screening_bulk`（`strict_recency=True` 強制同日、`strict_pit=True` 對 TDCC 採 `< as_of`）、`pattern_ranker`（`rebuild_pattern_rank_cache` 補傳 `end=as_of` 並新增零寫入 `compute_pattern_rankings_pit`）、`pattern_backtester`（`apply_costs`／`include_weighted`／`avoidance_for_bearish`／`persist=False`）、`branch_classifier`＆`key_branch_analyzer`（`use_nature_cache=False`）、`valuation_engine`（零寫入 `evaluate_valuation_pit`）、`etf_holdings_loader`（支援 `as_of`）、`entry_signal`（注入 `valuation_map`／`group_map`／`use_nature_cache`）與 `backtest_strong_buy`（`execution_mode="next_open", apply_costs=True`）。
- **嚴格唯讀與離線資源邊界**：`scripts/run_strategy_regression.py`（10 年 22 策略全量峰值 `VmHWM = 7,439.80 MB`，超過 OCI 6 GB 90% 上限 `5,529.6 MB`）與 `scripts/run_strategy_calibration.py`（峰值 `3,694.61 MB`）皆以 `?mode=ro&immutable=1`／`PRAGMA query_only=ON` 開啟 SQLite 並檢驗 DB／WAL／SHM SHA-256 不變；`scripts/fetch_research_dataset.py` 預設拒絕覆寫 repo 根目錄 `chip_strategy.db`（回傳 `rc=2`）。三者皆屬純離線研究工具，絕不可放入線上 `build_strategy_lab_payload()` 或 OCI systemd 排程。

## 驗證指令

```bash
SCHEDULER_ENABLED=false ./venv/bin/python -m unittest discover -s tests -v
SCHEDULER_ENABLED=false ./venv/bin/python scripts/backfill_kline_history.py --limit 240 --target-bars 2520 --years 10
SCHEDULER_ENABLED=false ./venv/bin/python scripts/backfill_mainforce.py --limit 240 --history-days 60 --min-days 60
SCHEDULER_ENABLED=false ./venv/bin/python scripts/export_strategy_research.py --database chip_strategy.db --output-dir artifacts/strategy-research --min-stock-count 1800
SCHEDULER_ENABLED=false ./venv/bin/python scripts/export_static_api.py --refresh-mode none --out frontend/public/static-api --min-stock-count 1800 --required-stock-id 8358
cd frontend && VITE_STATIC_API=true npm run build
# 離線建立研究用暫存歷史資料庫（預設拒絕覆寫 repo chip_strategy.db，需用外部暫存路徑）
SCHEDULER_ENABLED=false ./venv/bin/python scripts/fetch_research_dataset.py --output-db /tmp/twn_stock_research/market_history.db --years 10 --inst-days 120 --resume
# 離線嚴格唯讀全策略歷史回歸（輸出 regression_report.{json,md}）
SCHEDULER_ENABLED=false ./venv/bin/python scripts/run_strategy_regression.py --database /tmp/twn_stock_research/market_history.db --output-dir /tmp/twn_stock_research/outputs/regression --include-adjusted
# 離線嚴格唯讀 Walk-Forward 參數補正與候選策略檢定（輸出 calibration_report.{json,md}）
SCHEDULER_ENABLED=false ./venv/bin/python scripts/run_strategy_calibration.py --database /tmp/twn_stock_research/market_history.db --output-dir /tmp/twn_stock_research/outputs/calibration --include-adjusted
```

正式部署後另檢查 `/static-api/api_market_strategy-lab.json`、`_manifest.json` 的策略閘門欄位，並抽查至少一檔 `buy`、一檔 `wait`、一檔 `avoid` 的個股 K 線頁。
