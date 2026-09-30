# 策略實驗室與回測契約

## 定位

`backend/services/strategy_lab.py` 是依公開文章概念做的獨立、可重現實作，不是文章作者授權產品，也不沿用案例文章宣稱的勝率。正式頁面必須把結果描述為研究輔助，不得寫成保證獲利或作者認證。

既有飆風、高風險、三重確認與七因子頁負責「今日籌碼條件」；策略實驗室負責可以由歷史 OHLCV 一致重建的技術基線。正式資料先以約 1,280 根／五年為最低基線，再由獨立 workflow 漸進補到最多約 2,520 根／十年；實際回測區間必須依個股 coverage 顯示。分點、法人與 TDCC 歷史較短時，只能作今日或近期確認，不可把技術基線包裝成同期間的完整籌碼回測。

## 策略家族

每個家族保留公開規則基線與少量事前定義的條件／出場版本，避免只展示調參後最好看的版本。Model v9 不降低樣本外門檻，而是明確區分三種出場／評估政策：多方既有 `bracket_trailing` 使用停損、停利與達 5% 浮盈後的 7% peak trailing；`time_or_emergency_stop` 持有到預定日數，只保留災難停損，不設固定目標或移動停利；避跌家族固定為 `avoidance_horizon`，只衡量固定觀察期的避跌效益，不模擬放空，也不輸出停損、目標或移動停利。

v9 保留 v8 為突破、持續性動能與 signed-volume 各加入的少量、事前固定 `next_session_stop_limit` 右側版本；它們不是把原本回檔策略直接改名，也不能借用同家族其他版本的正期望。

| 家族 | 基線 | 條件／出場檢驗 |
| --- | --- | --- |
| `breakout` | 60 日壓力、量增、月線向上 | 限制單日漲幅／月線乖離，空頭不追；另測 20 日持有＋20% 災難停損及 ATR 控價右側版本 |
| `boll_squeeze` | 帶寬小於 5%、月線日斜率至少 0.4% 後突破上軌 | 加量價確認與禁追條件 |
| `ma20_pullback` | 多頭排列、回月線、量縮 | 加中期續強與盤勢確認 |
| `floor_reversal` | 自身一年負乖離尾端、黑 K、二倍量 | 只在盤整／空頭並排除加速破底；另測 20 日修復持有＋15% 災難停損 |
| `distribution_warning` | 高檔爆量黑 K | 加跌破 5MA／非多頭確認；這是避開訊號，不是假設放空 |
| `persistent_momentum` | 六個月中至少五個月正報酬、126 日相對強度前 20%、季線之上且具基本流動性 | 提高相對強度門檻、排除空頭與極端單日漲跌；另測 20 日持有＋20% 災難停損及貼近 20 日壓力的 ATR 控價右側版本；依公開台股動能研究與 FinLab 公開文章獨立實作 |
| `signed_volume_continuation` | 方向成交量 20 日比率、20 日動能與均線多頭共同確認 | 提高方向成交量門檻，限制追高與異常量比；另測 20 日持有＋20% 災難停損及相對強弱＋ATR 控價右側版本；依公開台股 signed-volume 研究獨立實作 |
| `trend_filtered_reversion` | MA120 高於 20 根前、收盤在 MA120 上、MA60 > MA120，5 日跌幅 -3% 至 -10%，成交量至少 500 張且近 20 日成交金額中位數至少 2,000 萬 | 同樣趨勢與流動性下將 5 日跌幅提高至 -5% 門檻；兩版均隔日開盤進、最多 10 日、8% 災難停損。這是受短期反轉／流動性文獻啟發的台股假說，不是論文複製。 |
| `annual_high_proximity` | 足 252 根有效 K 棒，收盤距期間最高價不超過 5%，收盤 > MA60 > MA120，並符合上述流動性限制 | 近高 2% 較嚴版本；兩版均隔日開盤進、最多 20 日、12% 災難停損。52 週高點文獻主要是海外股票與不同持有期，不能移植其獲利宣稱。 |

公開參考網址與每個 variant 的 `source_urls` 一起輸出。不得複製文章全文、圖片、付費 UI 或不可再散布的資料。

## 不可變更的回測防呆

- 訊號只使用交易日 `t` 收盤後已知欄位。一般版本成交價是 `t+1` 開盤；右側版本只在 `t+1` stop-limit 規則成交，兩者都不可用訊號日收盤成交。
- 右側 `trigger=max(t 日收盤, t 日 prior-20-day high)`；`chase_cap=min(trigger+0.5 ATR, trigger×1.025)`。次日開盤位於 trigger–cap 時以開盤成交；開盤低於 trigger、盤中 high 觸發時以 trigger 保守成交；開盤高於 cap 或整日未觸發則整筆略過。成交同日若低點碰停損仍採先成交再停損的保守順序。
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
- `buy_on_confirmation` 且 `execution_lane=right_side`：只有該 exact stop-limit variant 的固定規則時間切分結果與當前 regime 結果都通過，且當日趨勢、相對強弱、位置與量價均通過時，才提供一根有效的 trigger–cap 價帶；開高超過 cap 絕不改價追單。
- `right_side.status=experimental_pilot`：不是一般可執行等級。只在 fixed-rule 時間切分驗證通過、唯一失敗項為當前空頭 regime、其他七項條件全過、資料日精確、三項籌碼全過且無 material exit veto 時，才允許 stop-limit 逆風小倉；當前 regime 仍須至少 100 筆、平均報酬 > -0.50%、PF >= 0.90，且最近 12 個月至少 100 筆、平均報酬 > 0、PF > 1，避免把明顯失效的策略包裝成逆勢機會。有效最大部位不得超過投組 0.5%、首次試單不得超過 0.25%，UI 必須揭露當前 regime 的負期望／PF<1，不能稱為 evidence-supported buy。
- `wait_pullback`：有近期訊號但不宜追價，只等月線／突破區回測。
- `avoid_or_reduce`：出現高檔轉弱 veto，優先於多方訊號。
- `wait_for_signal`：目前沒有有效訊號；不製造買點，`entry.range=[]`。
- `wait_right_side_confirmation`：exact 右側 variant 已觸發，但固定規則時間切分／當前 regime／趨勢／相對強弱／位置／量價至少一項未通過；不提供進場區。
- `wait_chip_confirmation`：技術訊號存在，但近期籌碼不足。回檔與一般突破仍需近 5 日分點主力續買、TDCC 小額級距戶數下降、TDCC 總戶數下降三項全過；右側只允許一個縮半的 starter 例外：分點主力續買必須通過，且兩個 TDCC 集中訊號至少一項通過。這不是完整籌碼確認，payload 必須標 `conditional_pass` 並揭露部位倍率。
- `wait_backtest_evidence`：技術訊號存在，但同家族 walk-forward 樣本外淨期望不大於 0、Profit Factor 不大於 1，或樣本少於 30。此狀態不得顯示進場區、停損或目標，也不得由高建倉分數覆蓋。
- `wait_entry_open`：v9 新家族即使樣本外證據過關，今日也只知道收盤後訊號；隔日開盤尚未出現，不能沿用收盤價臆造可執行 entry/stop/target。只能顯示研究規則和下一步觀察，後續仍受籌碼與估值 veto。

每筆決策另有 `market_view`，無論是否已有可執行訊號，都必須輸出 `bullish` 或 `bearish` 的相容方向、`-100..100` 分數、`bias_band` 強弱、信心與實際 coverage。偏多的既有相容門檻只是加權分數大於 0，不應把弱市中偏多檔數少誤解為門檻很高；UI 必須同時揭露市場廣度、中位報酬與弱偏多／弱偏空區間。趨勢、126 日橫截面相對強弱與方向成交量是可由 K 線重建的核心；當日籌碼以明示的 10% current-context overlay 納入，缺少產業相對強弱、估值或題材時維持 unknown 並從分母排除，不得補零。題材只是一個最高 10% 權重的機會 overlay：已確認產品／公司揭露／驗證導入／市場敘事依證據狀態給不同強度。有可追溯來源的未實現題材不能只因尚未貢獻營收就被排除，應保留為 qualification/ramp 或 market-narrative opportunity；但它不能進入歷史標籤、不能代表已量產或已實現營收，也不能繞過樣本外 evidence gate。即使沒有其他因子，仍以當日 K 棒的確定性 tie-breaker 給方向，但信心必須維持 low。

`current_signals` 只列目前有效觸發，可能一檔多策略；每個家族的今日規則必須使用最近一個 walk-forward fold 實際選出的 variant，不得固定挑「優化版」或事後最好看的版本。`stock_decisions` 每檔最多一筆，供 entry signals 與個股 analysis 使用。沒有 active signal 時，偏空股票監看 `distribution_warning`，偏多股票依自身相對動能與趨勢監看 `persistent_momentum`、`breakout` 或 `ma20_pullback`；不可再用全市場 bear regime 將大多數股票一律指派為 `floor_reversal`。`backtest.stock` 只計該 selected variant 在該股的實際樣本。

「樣本可評估」與「可執行」是兩件事。`evidence_policy` 只有在樣本外 `sample_count>=30`、扣成本 `avg_return_pct>0` 且 `profit_factor>1` 時才讓該家族產生技術買進／減碼建議。唯一的表示例外是「沒有任何虧損交易」：此時 JSON 的 `profit_factor=null` 代表數學上的無限大，只有 `win_rate_pct=100` 且其他門檻都通過時才視為 PF 分支通過；一般缺值不可套用這個例外。右側推薦不得借用 family selector 的結果：exact variant 必須排除第一個有訊號曆年後，以未重新選參數的 `fixed_rule_temporal_validation` 自己通過同一硬門檻，且當前 regime 至少 100 筆、淨期望 >0、PF>1。exact 歷史 mask 與今日計畫共用 `technical_market_view_score>=20`、趨勢、相對強弱、突破位置、量比與單日漲幅條件；突破右側另共用相對強弱至少 70% 與 signed-volume 為正，不能在今日額外加未回測的篩選。未成交或跳空超價的 stop-limit 訊號不啟動 cooldown，讓下一個仍符合條件的交易日可重新掛單。這是回溯式時間切分驗證，不是尚未發生的前瞻實盤 OOS，也不是機率；payload 必須明示 evidence class。未通過則只保留研究／接近條件訊號。

2026-08-04 以正式 authority 副本完成的唯讀全市場 v8 稽核證實「偏多數量少」不是分數閾值過高：1,972 檔可用品種中 418 檔偏多（21.2%），但全市場僅 23.47% 站上月線、20 日中位報酬為 -8.407%，盤勢為 `bear_high_vol`。三個 exact 右側版本的固定規則時間切分皆通過，當前空頭高波動分組卻都未達一般推薦門檻；只有 signed-volume 的當前分組仍落在逆風試單安全地板內，因此 2006 東和鋼鐵以初始 0.25%、硬上限 0.5% 列為 `experimental_pilot`，6669 緯穎則因當前分組平均 -1.124%、PF 0.799 維持觀察。這份結果用來驗證門檻語意，不可把單一日期候選硬編成永久白名單。

entry signals 會再把估值、價格位置、法人、ETF 與分點分數合併為 `integrated` 判斷。綜合建倉分數低於 62 對一般回檔／突破仍是硬等待；估值為昂貴／瘋狂時，一般回檔／突破也仍等待。只有已通過 exact 固定規則時間切分、regime、stop-limit 價帶、近期籌碼與完整出場資料的 `right_side` 不再被這個偏向回檔的綜合分數或估值單獨二次否決，否則會把動能策略重新套回低乖離邏輯；其原始綜合分數與風險旗標仍完整揭露，昂貴／瘋狂估值的部位倍率固定再降為 0.65。這項分流不能覆蓋 evidence、價格上限、同步賣出、資料品質或部位硬上限 veto。

所有可執行右側計畫都要輸出可驗算的部位算術：`effective_position_multiplier = market_regime_multiplier × chip_position_multiplier`、`effective_max_position_pct = max_position_pct × effective_position_multiplier`、`suggested_initial_position_pct = effective_max_position_pct × starter_pct / 100`。entry signals 遇昂貴／瘋狂估值時，再把後兩者乘 0.65；前端不可自行放大或把 conditional／experimental 當完整部位。觸發價、追價上限與防守價另須套用上市櫃普通股的官方六級升降單位；買進觸發價向上、買進上限與保護停損向下取合法價位，且歷史 `_entry_fill` 與當日計畫共用同一 helper。級距以 [TWSE 升降單位說明](https://www.twse.com.tw/downloads/zh/trading/introduce/introduce004.pdf) 與 [TPEx 上櫃交易制度](https://www.tpex.org.tw/zh-tw/mainboard/trading/rules/system.html) 為準；例如 83.66 元的追價上限會保守取 83.6 元，不可輸出無法掛單的價格。

出場另有近期 veto，但不能只看正負號：近 5 日分點淨賣須達最新日成交量 1%，且近 2 日投信淨賣須達同期成交量 0.2%，兩者同時成立才令 `exit_alert.triggered=true`，可用研究資料的 canonical strategy payload 與 entry signal 都必須立即清空買價並改為避開／減碼。研究資料已隔離的股票仍可揭露此籌碼診斷，但必須維持 `wait_for_signal`、inactive、low confidence 及空白交易價位，不可讓 exit overlay 將資料品質隔離改成有效策略決策。公開規則另提到投信持股超過 15% 的出場準備，但目前沒有可長期、可稽核的權威持股比例序列，因此明示 `unavailable_no_authoritative_holding_series`，不可自行估算成已通過或失敗。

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
- actionable／conditional 右側項目仍必須逐筆驗 `scope=fixed_rule_temporal_validation` 與明示 evidence class、exact variant 與 current-regime criteria 都通過、進場價／追價上限／停損完整、籌碼狀態相符且無 exit veto；summary 數量不一致直接擋下。v9 增加研究家族不豁免這些 v8 既有安全契約。
- `.github/workflows/validate-strategy-research.yml` 在策略 PR／手動 dispatch 時還原最新正式 cache，但只用 restore action 並先建立 runner 私有副本。`scripts/export_strategy_research.py` 對副本採 SQLite `mode=ro`＋`PRAGMA query_only=ON`，直接呼叫 `build_strategy_lab_payload()`、套用上述同一個 production validator，產出 compact summary 與 full payload；它不使用 snapshot、不保存 `static-market-db-`／SQLite cache、不抓外部資料也不部署（Python dependency cache 可照常使用）。這是合併前的研究證據，不取代正式 deploy 的 freshness 與 asset gates。
- `coverage.branch` 同時回傳市場可見日期、個股視窗中位覆蓋天數、`target_trading_days=60`、`stocks_with_60_days` 與相容用的 `stocks_with_45_days`；UI 應優先讀 `stocks_with_target_days`，不可只用市場曾出現過 60 個日期就宣稱每檔都已達標。

## 已知限制

- OHLC 尚未完整還原除權息，價格報酬不含現金股利。
- 日 K 無法知道同根 K 棒內的真實成交順序，因此採保守停損先發生。
- 股票池主要是目前 `stock_basic` 股票，可能有下市櫃標的未納入的存活者偏誤。
- 重疊訊號不是一個已配置資金的可交易投組；回撤只是 cohort 診斷。
- 最長十年的技術基線不能證明只有約 60 日歷史的分點因子也有相同期間的有效性；尚未完成長歷史回補的股票只能宣稱其實際 coverage。

## 驗證指令

```bash
SCHEDULER_ENABLED=false ./venv/bin/python -m unittest discover -s tests -v
SCHEDULER_ENABLED=false ./venv/bin/python scripts/backfill_kline_history.py --limit 240 --target-bars 2520 --years 10
SCHEDULER_ENABLED=false ./venv/bin/python scripts/backfill_mainforce.py --limit 240 --history-days 60 --min-days 60
SCHEDULER_ENABLED=false ./venv/bin/python scripts/export_strategy_research.py --database chip_strategy.db --output-dir artifacts/strategy-research --min-stock-count 1800
SCHEDULER_ENABLED=false ./venv/bin/python scripts/export_static_api.py --refresh-mode none --out frontend/public/static-api --min-stock-count 1800 --required-stock-id 8358
cd frontend && VITE_STATIC_API=true npm run build
```

正式部署後另檢查 `/static-api/api_market_strategy-lab.json`、`_manifest.json` 的策略閘門欄位，並抽查至少一檔 `buy`、一檔 `wait`、一檔 `avoid` 的個股 K 線頁。
