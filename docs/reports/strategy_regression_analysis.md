# 台灣股市選股策略歷史回歸分析、Walk-Forward 參數補正與候選策略實證報告

> **原始研究需求（逐字引用）**：  
> 「根據以往記錄的歷史數據回歸分析選股策略中的每個策略（用歷史當日的預測和實際隔天或是後一段時間的走向結果比較，以判斷預測的正確性），並且尋找更好的策略或是finetune參數補正以更符合這些歷史數據」  
>  
> **定位聲明**：本研究為嚴格唯讀（Strictly Read-Only）點時歷史實證研究輔助，旨在量化既有策略之歷史預測表現、診斷虧損根因並以防過擬合統計門檻篩選參數補正與候選策略；所有數據皆為歷史回測實證，**不構成任何投資建議或保證獲利宣稱**。

### 報告元資料與唯讀稽核指紋
- **報告產出時間（UTC）**：`2026-12-28T05:55:17+00:00`
- **資料基準日（`as_of`）**：`2026-12-24`
- **評測區間與市場標的數**：`2016-12-06` 至 `2026-12-24`，共 **2,000** 檔四碼台股（含上市與上櫃）
- **研究資料庫唯讀稽核**：`database_sha256_before` = `ab8ca9566e4ea48a370fe2142a542851a80466dd7b33bcb733c2855483374652`、`database_sha256_after` = `ab8ca9566e4ea48a370fe2142a542851a80466dd7b33bcb733c2855483374652`、`database_unchanged` = `true`、開啟模式 = `mode=ro&immutable=1 + PRAGMA query_only=ON`
- **正式倉儲資料庫防誤觸核驗**：`chip_strategy.db` SHA-256 = `a6a153d5683dd0f7cf540d4a4bb29c87be28daa880514d5b7091f485ff78d075`（`unchanged` = `true`）
- **Schema 版本**：`strategy-regression-v1` / `strategy-calibration-v1` / `strategy-regression-summary-v1`
- **對應機器可讀彙總檔**：`docs/reports/strategy_regression_summary.json`（本報告所有表格與內文數值均 100% 由該檔案程式化渲染並經雙向零誤差核對）

---

## 1. 執行摘要與資料來源／樣本視窗分層

### 1.1 核心實證結論摘要
- **全系統策略涵蓋狀態**：全系統 22 個 canonical 選股與評分策略中，達 `ready` 狀態 **21** 個、`insufficient` **1** 個、`unavailable` **0** 個；Strategy Lab 全部 28 個預宣告變體包含 **12** 個 `bracket_trailing`、**13** 個 `time_or_emergency_stop`、**3** 個 `avoidance_horizon`（本研究執行模式為 `--include-adjusted`、`adjusted_data_status` = `applied`：訊號依原始 OHLC 觸發，前瞻報酬與動態出場依還原權息總報酬計算，與線上未還原 v9 之差異詳見 §1.3 與 §4）。
- **出場機制結構性實證**：`bracket_trailing` 共有 **12/12** 個變體動態淨報酬 ≤ 0；相較之下，`time_or_emergency_stop` 有 **10/13** 個變體為正，`avoidance_horizon` 有 **3/3** 個變體為正。
- **各持有期表現排行（依實際淨報酬排序）**：
  - **T+5 淨報酬前 3 名**：`high_risk` (+3.739%), `strategy_lab:distribution_warning` (+0.156%), `entry_signal` (-0.063%)；**後 3 名**：`seven_factors` (-6.852%), `triple_confirmation` (-6.977%), `rising_storm` (-9.138%)。
  - **T+20 淨報酬前 3 名**：`high_risk` (+14.139%), `next_day_pressure` (+3.474%), `strategy_lab:annual_high_proximity` (+1.598%)；**後 3 名**：`seven_factors` (-8.939%), `generate_signal` (-9.061%), `rising_storm` (-10.199%)。
  - **Strategy Lab 9 家族動態出場最佳**：`strategy_lab:annual_high_proximity`（OOS 淨報酬 +1.215%、PF 1.232、t 值 +4.242、壓力測試 PASS）；全部 9 家族中通過 `+0.20%` 成本壓力測試者共 **4** 個（`strategy_lab:annual_high_proximity`、`strategy_lab:ma20_pullback`、`strategy_lab:persistent_momentum`、`strategy_lab:signed_volume_continuation`）。
- **全域多重檢定與升級決策**：跨 4 大評測面向合計納入 **M = 289** 組結構化網格試驗，BH-FDR α = `0.10`、DSR ≥ `0.50`（並列揭露 Bonferroni 5% 雙尾診斷參考門檻 `t` ≥ **3.7555**，`require_bonferroni_t=False`）。全部 **28** 個評測面中，獲評 `promote` **1** 項、`retain_baseline` **15** 項、`diagnostic_only` **12** 項（含 **12** 個因交易日深度 `<250` 日而鎖定診斷之選股器）。
- **除權息敏感度審計**：全市場配對 **4,312,576** 列、評估 **13,923** 次除息事件，其中 **13,922** 次（99.99%）低於現行 `35.0%` 斷層隔離門檻而未被隔離、含 **2,901** 次單日除息缺口 ≥ 5%。跨 9 個 Strategy Lab 基準變體累計產生 **1,607** 筆幽靈停損，跨家族平均報酬偏差達 **+0.096%**。

### 1.2 研究資料庫覆蓋率、唯讀完整性與基準比對稽核

<!-- table:T1.1 source:summary.json#provenance.coverage -->
| 資料表 (table) | 總列數 (rows) | 不重複標的數 (distinct_stocks) | 交易日／期數 (date_count) | 起始日 (first_date) | 結束日 (last_date) |
| --- | --- | --- | --- | --- | --- |
| `stock_basic` | 2,001 | 2,001 | 0 | — | — |
| `kline_technical` | 4,355,295 | 2,058 | 2,443 | 2016-12-06 | 2026-12-24 |
| `kline_adjusted_research` | 4,355,295 | 2,058 | 2,443 | 2016-12-06 | 2026-12-24 |
| `daily_chip` | 1,752,704 | 1,999 | 118 | 2026-07-06 | 2026-12-24 |
| `institutional_daily` | 891,136 | 1,993 | 120 | 2026-07-02 | 2026-12-24 |
| `custodian_shareholders` | 3,996 | 1,998 | 2 | 2026-10-30 | 2026-11-06 |
| `monthly_revenue` | 47,643 | 1,998 | 24 | 2024-12-01 | 2026-11-01 |
| `quarterly_eps` | 15,997 | 2,001 | 14 | 2022-12-31 | 2026-09-30 |
| `monthly_pe` | 88,870 | 1,921 | 63 | 2021-09 | 2026-11 |
| `stock_capital_snapshot` | 2,001 | 2,001 | 4 | 2026-02-06 | 2026-12-21 |
| `etf_holdings` | 5,682 | 404 | 4 | 2026-11-23 | 2026-12-24 |
| `etf_basic` | 58 | 0 | 0 | — | — |
| `stock_theme_cache` | 2,001 | 2,001 | 0 | — | — |
| `branch_point_nature` | 0 | 0 | 0 | — | — |
| `valuation_snapshot` | 0 | 0 | 0 | — | — |
| `company_profile_cache` | 0 | 0 | 0 | — | — |

<!-- table:T1.2 source:summary.json#provenance -->
| 稽核項目 | 開啟模式／狀態 | SHA-256 (前 16 碼) | WAL 不變 | SHM 不變 | 完整未異動 |
| --- | --- | --- | --- | --- | --- |
| `market_history.db` (前) | `mode=ro&immutable=1 + PRAGMA query_only=ON` | `ab8ca9566e4ea48a` | PASS | PASS | PASS |
| `market_history.db` (後) | `mode=ro&immutable=1 + PRAGMA query_only=ON` | `ab8ca9566e4ea48a` | PASS | PASS | PASS |
| `chip_strategy.db` (repo) | `untouched` | `a6a153d5683dd0f7` | — | — | PASS |
| `regression_report.json` | `strategy-regression-v1` | `f75dee37f8ae554d` | — | — | PASS |
| `calibration_report.json` | `strategy-calibration-v1` | `52757d79bb593c31` | — | — | PASS |
| `api_market_strategy-lab.json` | `open-data-strategy-research-v9` | `9a90230fb26281b0` | — | — | PASS |

<!-- table:T1.2b source:summary.json#provenance.parity_verification.parity_by_stock -->
| 基準股代號 | 比對狀態 | 重疊交易日數 | 收盤最大相對誤差 | 成交量張數比中位數 | 近 60 日 MA20 最大誤差 | 2026-06-17 除息驗證 |
| --- | --- | --- | --- | --- | --- | --- |
| `2330` | `pass` | 359 | 0.0000 | 0.8861 | 0.0000 | — |
| `8358` | `fail` | 359 | 0.0000 | 0.9767 | 0.0604 | — |
| `2603` | `pass` | 359 | 0.0000 | 0.9785 | 0.0000 | PASS |

> **Phase 5 基準比對註記**：8358 close_max_rel_diff=0.0 與 median_lot_ratio 皆通過；ma20_max_rel_diff 超過 0.5% 係因線上 Cloudflare Pages 靜態快照缺漏 2026-11-26、2026-11-27、2026-11-30、2026-12-02 共 4 個真實上櫃交易日，Yahoo Finance 8358.TWO 序列實際更完整，且 SQLite quick_check 通過。

### 1.3 執行效能、記憶體證據與線上 Strategy Lab v9 基準對照

<!-- table:T1.3 source:summary.json#provenance.runtime_telemetry -->
| 執行階段 | 牆鐘耗時 (秒) | 峰值記憶體 VmHWM (MB) | 佔 OCI 6 GB 比例 (%) | 低於 90% 上限 (5,529.6 MB) |
| --- | --- | --- | --- | --- |
| `fetch_research_dataset` | 17.01 | 208.12 | 3.39% | PASS |
| `run_strategy_regression` | 1364.25 | 7439.80 | 121.09% | FAIL |
| `run_strategy_calibration` | 1332.49 | 3694.61 | 60.13% | PASS |

> **記憶體與資源預算稽核**：`fetch_research_dataset` 數據（**17.01 秒**、峰值 **208.12 MB**）為針對既有 **1582.36 MB**（`1,659,219,968` bytes）研究庫執行 `--resume` 增量補齊與 Phase 5 基準比對／`wal_checkpoint(TRUNCATE)` 核驗之實測耗時；離線全量回歸（`run_strategy_regression`）因同時載入全部 22 策略價格與特徵索引，峰值記憶體達 **7439.80 MB**，高於 OCI A1 6 GB 90% 門檻（`5,529.6 MB`），故僅限於離線研究機執行、絕不納入線上 OCI 排程；離線 Walk-Forward 校準（`run_strategy_calibration`）經分階段釋放記憶體優化後峰值僅 **3694.61 MB**，低於 90% 上限（`5,529.6 MB`），但依工程守則仍僅離線執行、絕不置入線上 `build_strategy_lab_payload()`。

線上 Production 參考基準擷取自 Cloudflare Pages（`model_version` = `open-data-strategy-research-v9`、`as_of` = `2026-12-24`、覆蓋 **2,001** 檔／**4,402,845** 列 K 線、`evidence_policy` 核准 **4/9** 家族可執行）。下表對照兩者在相同 9 個 Strategy Lab 家族上的 Walk-Forward OOS 結果差異，主要差異來源可歸納為三項：
1. **還原權息總報酬 vs 未還原原始 OHLC（主要差異來源）**：本研究啟用 `--include-adjusted`（`adjusted_data_status` = `applied`），採**原始 OHLC 產生交易訊號、還原權息調整後價格（`adj_close` 比例因子）計算前瞻報酬與動態停損出場**；線上 Production v9 則採**未還原原始 OHLC**（參見 §4 除權息敏感度審計所量化之幽靈停損與報酬低估偏差），此差異是造成 9 家族全面正向偏移（`+0.024%` 至 `+0.693%`）、通過 `+0.20%` 壓力測試之多方家族由線上 **1** 組增至 **4** 組（`time_or_emergency_stop` 正報酬變體由線上 **7/13** 增至 **10/13**）及部分家族 Walk-Forward 折別選取變體轉移（如 `ma20_pullback`）之最主要原因。
2. **樣本起始日與覆蓋視窗差異**：兩者基準日相同（皆為 `as_of` = `2026-12-24`），但本研究 Yahoo 序列起始日為 `2016-12-06`（`kline_technical` 共 **4,355,295** 列、**2,058** 檔不重複標的含 ETF；`stock_basic` 共 **2,001** 檔四碼標的、實際符合回測股票池 **2,000** 檔），較線上 v9 的 `2016-10-25`（**4,402,845** 列、**2,001** 檔）晚 **42** 天（約 6 週），致使需 252 日暖機之 `annual_high_proximity` 實測 **8** 年（線上為 **9** 年）。
3. **資料源拼接與斷層隔離差異**：Yahoo 10 年原始序列與 FinMind/TWSE 拼接及斷層隔離細節之次要差異。

<!-- table:T1.4 source:summary.json#live_v9_reference.families+strategies -->
| 策略家族 (strategy_id) | 線上 v9 N | 線上 v9 淨報酬% | 線上 v9 PF | 線上可執行 | 本研究 N | 本研究淨報酬% | 本研究 PF | 本研究壓力測試 | 淨報酬差異 (研究−線上) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | 10,827 | -0.510% | 0.897 | NO | 10,500 | +0.166% | 1.039 | FAIL | +0.676% |
| `strategy_lab:boll_squeeze` | 3,882 | -0.478% | 0.879 | NO | 3,931 | +0.048% | 1.014 | FAIL | +0.526% |
| `strategy_lab:ma20_pullback` | 15,444 | -0.227% | 0.940 | NO | 9,393 | +0.466% | 1.099 | PASS | +0.693% |
| `strategy_lab:floor_reversal` | 12,377 | -0.605% | 0.870 | NO | 12,184 | -0.325% | 0.928 | FAIL | +0.280% |
| `strategy_lab:distribution_warning` | 16,603 | +0.207% | 1.065 | YES | 16,706 | +0.231% | 1.075 | — | +0.024% |
| `strategy_lab:persistent_momentum` | 11,632 | +0.045% | 1.007 | YES | 11,353 | +0.413% | 1.067 | PASS | +0.368% |
| `strategy_lab:signed_volume_continuation` | 30,780 | +0.201% | 1.034 | YES | 30,788 | +0.398% | 1.070 | PASS | +0.197% |
| `strategy_lab:trend_filtered_reversion` | 25,314 | -0.723% | 0.830 | NO | 29,015 | -0.620% | 0.849 | FAIL | +0.103% |
| `strategy_lab:annual_high_proximity` | 13,898 | +0.820% | 1.149 | YES | 13,543 | +1.215% | 1.232 | PASS | +0.395% |

### 1.4 資料視窗不對稱分層、台股交易成本與大盤基準

<!-- table:T1.5 source:summary.json#provenance.data_horizon_stratification.tiers -->
| 分層代碼 (tier_id) | 對應資料表 | 日期／期數 (date_count) | 涵蓋區間 | 升級資格 (>=250d) | 受此分層約束之策略 |
| --- | --- | --- | --- | --- | --- |
| `ohlcv_10y` | `kline_technical`, `kline_adjusted_research` | kline_technical:2,443, kline_adjusted_research:2,443 | 2016-12-06 ~ 2026-12-24 | YES | `strategy_lab:breakout`, `strategy_lab:boll_squeeze`, `strategy_lab:ma20_pullback`, `strategy_lab:floor_reversal`, `strategy_lab:distribution_warning`, `strategy_lab:persistent_momentum`, `strategy_lab:signed_volume_continuation`, `strategy_lab:trend_filtered_reversion`, `strategy_lab:annual_high_proximity`, `strategy_lab:market_view`, `pattern_rankings` |
| `fundamental_multi_year` | `monthly_revenue`, `quarterly_eps`, `monthly_pe`, `stock_capital_snapshot` | monthly_revenue:24, quarterly_eps:14, monthly_pe:63, stock_capital_snapshot:4 | 2021-09 ~ 2026-12-21 | NO | `valuation_engine` |
| `institutional_short_window` | `institutional_daily` | institutional_daily:120 | 2026-07-02 ~ 2026-12-24 | NO | `rising_storm`, `high_risk`, `triple_confirmation`, `seven_factors`, `generate_signal`, `entry_signal` |
| `branch_and_etf_short_window` | `daily_chip`, `etf_holdings`, `etf_basic`, `custodian_shareholders` | daily_chip:118, etf_holdings:4, etf_basic:0, custodian_shareholders:2 | 2026-07-06 ~ 2026-12-24 | NO | `next_day_pressure`, `swing_main`, `key_branch`, `etf_recommendations` |
| `sparse_or_unavailable` | `stock_theme_cache`, `branch_point_nature`, `valuation_snapshot`, `company_profile_cache`, `stock_basic` | stock_theme_cache:0, branch_point_nature:0, valuation_snapshot:0, company_profile_cache:0, stock_basic:0 | — | NO | — |

> **分層升級資格與步長採樣補充說明**：`T1.5` 中 `ohlcv_10y` 標示 `升級資格 (>=250d) = YES` 係反映底層資料表時間跨度（`kline_technical` 覆蓋 **2,443** 個交易日，Strategy Lab 9 家族與 `market_view` 均達長期 Walk-Forward 深度）；但高運算量多因子選股器因計算預算採確定性步長採樣（`pattern_rankings` 步長 `s=408` → 實測 **6** 個交易日；`entry_signal` 步長 `s=306` → 實測 **8** 個交易日），於 §5.3 校準閘門（`T5.4`、`T8.1`）仍會因實際評測日數 `< 250` 日觸發 `diagnostic_only` 鎖定。

**台股交易單位、成本與點時（PIT）規則契約**：
- **價格還原與報酬計算模式**：本研究執行模式為 `--include-adjusted`（`adjusted_data_status` = `applied`）：訊號依原始 OHLC 觸發，前瞻報酬與動態出場依還原權息總報酬（`adj_close` 比例因子）計算（與線上未還原 v9 之差異詳見 §1.3 與 §4）。
- **成交量單位契約**：`kline_technical.volume` 與 `daily_chip.buy/sell` 為**張（board lots）**；`institutional_daily.buy/sell`、`custodian_shareholders.unit` 與 `etf_holdings.shares` 為**股（shares，計算時僅除以 1,000 一次轉張）**。
- **多單顯性成本與滑價**：買進手續費 `0.1425%`＋賣出手續費 `0.1425%`＋賣出證交稅 `0.3000%`（顯性合計 `0.5850%`）＋單邊滑價 `10.0 bps`（雙邊合計約 `0.785%`）；壓力測試額外加扣 `+0.20%`（合計約 `0.985%`，僅套用於多單）。
- **進場與鎖死語意**：收盤後訊號於次一交易日開盤進場（`next_trading_day_open`）；開盤漲停鎖死直接略過計入 `limit_locked`；出場日跌停鎖死計入 `exit_limit_down_locked` 但不刪除樣本；同根 K 棒同時觸及停損停利採保守停損優先（`stop_first_same_bar`）。
- **點時法定揭露延遲**：月營收於次月 10 日後生效；Q1/Q2/Q3/Q4 季報 EPS 分別於 5/15、8/14、11/14 與次年 3/31 後生效；月本益比於次月首個交易日生效；法人、分點與 ETF 持股僅使用 `<= t` 歷史紀錄；集保股權分散（`custodian_shareholders`）則嚴格採 `< t`（`custodian_shareholders.date < as_of`）過濾，避免週五收盤洩漏週六揭露快照。

<!-- table:T1.6 source:summary.json#benchmark.horizons -->
| 持有期 | 評測日數 | 平均股票數 | 平均毛報酬% | 中位數報酬% | 日勝率% | 1d 收對收% | 1d 隔夜跳空% | 1d 開對收% |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `1d` | 2,441 | 671.3 | -0.244% | -0.146% | 42.77% | +0.071% | +0.320% | -0.244% |
| `3d` | 2,439 | 671.3 | -0.115% | +0.125% | 52.85% | — | — | — |
| `5d` | 2,437 | 671.2 | +0.027% | +0.331% | 56.26% | — | — | — |
| `10d` | 2,432 | 671.1 | +0.386% | +0.816% | 58.96% | — | — | — |
| `20d` | 2,422 | 671.2 | +1.100% | +1.505% | 61.68% | — | — | — |

---

## 2. 全策略歷史預測準確度回歸分析（T+1 隔日 vs T+3／T+5／T+10／T+20 與動態出場）

### 2.1 全 22 策略核心績效總覽

<!-- table:T2.1 source:summary.json#strategies -->
| 策略 ID | 中文名稱 | 類別 | 方向 | 狀態 | 評測日數 (步長) | 訊號數 | 不同檔數 | T+1 C2C 勝率% | T+1 淨報酬% | T+5 淨報酬% | T+5 Alpha% | T+5 PF | T+5 t 值 | T+5 MDD% | T+5 Sharpe | T+5 壓力 | T+20 淨報酬% | RankIC (主期) | 周轉率% |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | Strategy Lab — 量價突破 | `strategy_lab` | `long` | `ready` | 2,443 | 10,510 | 1,463 | 44.85% | -1.086% | -0.698% | -0.603% | 0.726 | -7.544 | -86.572% | -3.129 | FAIL | +0.189% | — | 100.00% |
| `strategy_lab:boll_squeeze` | Strategy Lab — 布林窄帶突破 | `strategy_lab` | `long` | `ready` | 2,443 | 3,932 | 832 | 45.17% | -1.084% | -0.759% | -0.576% | 0.646 | -7.679 | -83.109% | -3.559 | FAIL | +0.090% | — | 100.00% |
| `strategy_lab:ma20_pullback` | Strategy Lab — 月線拉回 | `strategy_lab` | `long` | `ready` | 2,443 | 9,407 | 1,341 | 45.74% | -1.053% | -0.773% | -0.755% | 0.713 | -6.244 | -89.027% | -2.656 | FAIL | +0.530% | — | 100.00% |
| `strategy_lab:floor_reversal` | Strategy Lab — 地板股反轉 | `strategy_lab` | `long` | `ready` | 2,443 | 12,243 | 1,759 | 48.54% | -0.838% | -1.053% | -1.077% | 0.660 | -1.788 | -100.000% | -0.671 | FAIL | +0.831% | — | 100.00% |
| `strategy_lab:distribution_warning` | Strategy Lab — 高檔量價轉弱警示 | `strategy_lab` | `avoid` | `ready` | 2,443 | 16,741 | 1,693 | 54.69% | +0.396% | +0.156% | +0.131% | 1.045 | +0.993 | -52.388% | +0.348 | — | -1.097% | — | 100.00% |
| `strategy_lab:persistent_momentum` | Strategy Lab — 報酬持續性動能 | `strategy_lab` | `long` | `ready` | 2,443 | 11,384 | 1,503 | 45.70% | -1.084% | -0.745% | -0.684% | 0.779 | -5.630 | -91.483% | -2.238 | FAIL | +0.529% | — | 100.00% |
| `strategy_lab:signed_volume_continuation` | Strategy Lab — Signed-Volume 延續 | `strategy_lab` | `long` | `ready` | 2,443 | 30,893 | 1,886 | 45.67% | -1.167% | -0.827% | -0.772% | 0.759 | -9.599 | -97.329% | -3.255 | FAIL | +0.521% | — | 100.00% |
| `strategy_lab:trend_filtered_reversion` | Strategy Lab — 上升趨勢短線超跌 | `strategy_lab` | `long` | `ready` | 2,443 | 29,048 | 1,621 | 48.31% | -1.014% | -0.628% | -0.663% | 0.796 | -4.813 | -94.101% | -1.667 | FAIL | +0.378% | — | 100.00% |
| `strategy_lab:annual_high_proximity` | Strategy Lab — 年度高點附近趨勢 | `strategy_lab` | `long` | `ready` | 2,443 | 13,592 | 1,569 | 48.47% | -1.062% | -0.360% | -0.254% | 0.894 | -2.728 | -78.939% | -1.006 | FAIL | +1.598% | — | 99.99% |
| `strategy_lab:market_view` | Strategy Lab — 全市場盤面多空分數 | `strategy_lab` | `directional` | `ready` | 2,438 | 4,281,512 | 1,998 | 44.41% | -0.411% | -0.319% | -0.270% | 0.840 | -11.467 | -80.521% | -3.690 | FAIL | -0.203% | -0.0270 | 1.66% |
| `rising_storm` | 飆風向上股 | `screener` | `long` | `ready` | 9 (s=15) | 356 | 256 | 22.19% | -3.571% | -9.138% | +0.229% | 0.079 | -2.244 | -12.388% | -9.307 | FAIL | -10.199% | +0.3106 | 87.48% |
| `high_risk` | 高危險出貨股 | `screener` | `avoid` | `ready` | 8 (s=5) | 43 | 39 | 51.16% | -0.490% | +3.739% | +0.906% | 2.030 | +0.800 | -2.091% | +5.774 | — | +14.139% | +0.1803 | 98.57% |
| `triple_confirmation` | 三重客觀驗證 | `screener` | `long` | `ready` | 8 (s=15) | 48 | 38 | 25.00% | -2.948% | -6.977% | -2.082% | 0.166 | -2.691 | -9.421% | -16.032 | FAIL | -8.484% | +0.4082 | 92.04% |
| `seven_factors` | 七因子多空篩選 | `screener` | `long` | `ready` | 9 (s=15) | 2,037 | 722 | 35.15% | -2.519% | -6.852% | -0.817% | 0.138 | -2.465 | -13.058% | -10.752 | FAIL | -8.939% | +0.0221 | 59.67% |
| `generate_signal` | 七因子整合買賣訊號 | `composite` | `directional` | `ready` | 9 (s=15) | 2,867 | 830 | 39.52% | -1.912% | -5.561% | -0.695% | 0.241 | -2.653 | -10.677% | -11.656 | FAIL | -9.061% | +0.0580 | 45.99% |
| `pattern_rankings` | 技術型態排行（含加權綜合） | `ranker` | `directional` | `ready` | 6 (s=408) | 199 | 188 | 46.73% | -0.679% | -0.461% | -0.447% | 0.800 | -1.452 | -1.071% | -7.138 | FAIL | -0.234% | +0.0333 | 96.88% |
| `next_day_pressure` | 隔日賣壓股 | `branch` | `avoid` | `ready` | 11 (s=12) | 357 | 314 | 45.10% | -0.511% | -0.221% | -0.400% | 0.944 | -0.166 | -4.751% | -0.682 | — | +3.474% | -0.1294 | 98.00% |
| `swing_main` | 波段主力佈局 | `branch` | `long` | `ready` | 11 (s=12) | 381 | 203 | 47.51% | -0.423% | -0.527% | -0.094% | 0.757 | -0.940 | -1.056% | -4.722 | FAIL | -1.059% | +0.0950 | 74.22% |
| `key_branch` | 關鍵分點買超 | `branch` | `long` | `ready` | 8 (s=15) | 560 | 421 | 35.00% | -1.780% | -4.274% | +1.762% | 0.176 | -2.326 | -7.490% | -11.304 | FAIL | -5.185% | +0.0666 | 83.54% |
| `entry_signal` | 綜合建倉進場訊號 | `composite` | `ranked` | `ready` | 8 (s=306) | 10,598 | 1,961 | 51.71% | -0.673% | -0.063% | -0.944% | 0.953 | -0.203 | -3.592% | -0.426 | FAIL | -0.291% | +0.0092 | 17.19% |
| `valuation_engine` | 六階前瞻估值引擎 | `valuation` | `ranked` | `ready` | 9 (s=114) | 1,910 | 1,088 | 43.72% | -1.461% | -0.572% | -0.568% | 0.693 | -12.922 | -1.818% | -7.298 | FAIL | +0.858% | +0.0292 | 50.52% |
| `etf_recommendations` | ETF 盤面匹配推薦 | `etf` | `ranked` | `insufficient` | 9 (s=3) | 21 | 21 | 100.00% | -0.593% | — | — | — | — | — | — | FAIL | — | -0.3257 | — |

### 2.2 T+1 隔日預測拆解：收對收（C2C）vs 隔夜跳空（Overnight Gap）vs 可執行開對收（O2C）

<!-- table:T2.2 source:summary.json#strategies[*].horizons.1d -->
| 策略 ID | 方向 | T+1 N | C2C 勝率% | C2C 平均% | 隔夜跳空 Gap% | O2C 毛報酬% | O2C 淨報酬% | O2C 勝率% | O2C 95% CI | T+1 大盤% | T+1 Alpha% | T+1 t 值 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | `long` | 10,510 | 44.85% | +0.209% | +0.517% | -0.302% | -1.086% | 25.17% | [24.35%, 26.01%] | -0.286% | -0.800% | -25.716 |
| `strategy_lab:boll_squeeze` | `long` | 3,932 | 45.17% | +0.079% | +0.382% | -0.300% | -1.084% | 21.44% | [20.18%, 22.75%] | -0.287% | -0.797% | -27.303 |
| `strategy_lab:ma20_pullback` | `long` | 9,407 | 45.74% | +0.086% | +0.357% | -0.269% | -1.053% | 25.86% | [24.99%, 26.76%] | -0.278% | -0.775% | -23.278 |
| `strategy_lab:floor_reversal` | `long` | 12,243 | 48.54% | -0.209% | -0.145% | -0.053% | -0.838% | 33.92% | [33.09%, 34.76%] | -0.077% | -0.761% | -3.810 |
| `strategy_lab:distribution_warning` | `avoid` | 16,741 | 54.69% | +0.200% | +0.205% | +0.396% | +0.396% | 57.26% | [56.51%, 58.01%] | -0.257% | +0.139% | +5.780 |
| `strategy_lab:persistent_momentum` | `long` | 11,384 | 45.70% | +0.100% | +0.406% | -0.300% | -1.084% | 30.53% | [29.69%, 31.39%] | -0.272% | -0.813% | -20.933 |
| `strategy_lab:signed_volume_continuation` | `long` | 30,893 | 45.67% | +0.330% | +0.726% | -0.383% | -1.167% | 29.35% | [28.85%, 29.86%] | -0.282% | -0.885% | -32.463 |
| `strategy_lab:trend_filtered_reversion` | `long` | 29,048 | 48.31% | +0.074% | +0.310% | -0.230% | -1.014% | 32.14% | [31.60%, 32.68%] | -0.264% | -0.750% | -19.639 |
| `strategy_lab:annual_high_proximity` | `long` | 13,592 | 48.47% | +0.529% | +0.819% | -0.278% | -1.062% | 31.56% | [30.79%, 32.35%] | -0.295% | -0.767% | -20.593 |
| `strategy_lab:market_view` | `directional` | 4,281,512 | 44.41% | +0.014% | +0.184% | -0.028% | -0.411% | 36.18% | [36.14%, 36.23%] | -0.247% | -0.399% | -40.068 |
| `rising_storm` | `long` | 356 | 22.19% | -2.877% | -0.090% | -2.792% | -3.571% | 12.92% | [9.83%, 16.81%] | -3.167% | -0.404% | -3.849 |
| `high_risk` | `avoid` | 43 | 51.16% | +0.140% | -0.615% | -0.490% | -0.490% | 44.19% | [30.43%, 58.89%] | +1.038% | +0.549% | -0.425 |
| `triple_confirmation` | `long` | 48 | 25.00% | -2.204% | -0.034% | -2.168% | -2.948% | 16.67% | [8.70%, 29.58%] | -1.644% | -1.305% | -3.716 |
| `seven_factors` | `long` | 2,037 | 35.15% | -1.341% | +0.401% | -1.738% | -2.519% | 21.55% | [19.82%, 23.39%] | -1.723% | -0.796% | -3.034 |
| `generate_signal` | `directional` | 2,867 | 39.52% | -0.827% | +0.278% | -1.182% | -1.912% | 28.46% | [26.84%, 30.14%] | -1.455% | -0.742% | -2.493 |
| `pattern_rankings` | `directional` | 199 | 46.73% | -0.094% | -0.208% | -0.289% | -0.679% | 32.16% | [26.06%, 38.94%] | -0.320% | -0.684% | -2.407 |
| `next_day_pressure` | `avoid` | 357 | 45.10% | -1.564% | +1.083% | -0.511% | -0.511% | 47.34% | [42.22%, 52.52%] | +0.383% | -0.128% | -1.014 |
| `swing_main` | `long` | 381 | 47.51% | +0.330% | -0.022% | +0.362% | -0.423% | 36.22% | [31.55%, 41.16%] | +0.327% | -0.750% | -2.017 |
| `key_branch` | `long` | 560 | 35.00% | -0.817% | +0.179% | -0.998% | -1.780% | 17.14% | [14.25%, 20.49%] | -1.906% | +0.126% | -4.221 |
| `entry_signal` | `ranked` | 10,598 | 51.71% | +0.431% | +0.322% | +0.112% | -0.673% | 21.76% | [20.98%, 22.55%] | +0.054% | -0.728% | -6.542 |
| `valuation_engine` | `ranked` | 1,910 | 43.72% | -0.108% | +0.580% | -0.678% | -1.461% | 16.86% | [15.25%, 18.60%] | -1.465% | +0.004% | -5.049 |
| `etf_recommendations` | `ranked` | 21 | 100.00% | +1.448% | +1.255% | +0.192% | -0.593% | 14.29% | [4.98%, 34.64%] | -0.947% | +0.354% | — |

**T+1 隔日預測準確度歸因**：在全部 **13** 個具 T+1 樣本之多方（`long`）策略中，僅看「收盤訊號至隔日收盤（C2C）」有 **8** 個呈正平均報酬；但扣除無法於前日收盤買進的隔夜跳空後，隔日開盤至收盤（O2C 毛報酬）維持正值者降為 **1** 個（其中 **7** 個策略 C2C 為正但 O2C 毛報酬轉負，顯示隔日漲幅已於開盤跳空提前反應完畢）；再扣除台股 `0.785%` 往返交易成本後，T+1 O2C 淨報酬仍為正者僅餘 **0** 個。此結果證實：隔日短打在台股高交易摩擦下難以直接獲利，策略價值必須往較長持有期（T+5 至 T+20）檢驗。

### 2.3 多持有期走勢評估（T+3／T+5／T+10／T+20）與風險統計

<!-- table:T2.3a source:summary.json#strategies[*].horizons -->
| 策略 ID | T+3 N | T+3 淨報酬% | T+3 Alpha% | T+5 N | T+5 勝率% (95% CI) | T+5 毛報酬% | T+5 淨報酬% | T+5 Alpha% | T+10 淨報酬% | T+10 Alpha% | T+20 N | T+20 勝率% | T+20 淨報酬% | T+20 Alpha% | T+20 t 值 | T+20 壓力 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | 10,509 | -0.852% | -0.668% | 10,506 | 37.04% [36.12%, 37.96%] | +0.087% | -0.698% | -0.603% | -0.153% | -0.389% | 10,500 | 43.41% | +0.189% | -0.310% | +0.849 | FAIL |
| `strategy_lab:boll_squeeze` | 3,932 | -0.918% | -0.748% | 3,931 | 36.07% [34.59%, 37.59%] | +0.026% | -0.759% | -0.576% | -0.244% | -0.331% | 3,931 | 44.44% | +0.090% | -0.282% | +0.401 | FAIL |
| `strategy_lab:ma20_pullback` | 9,406 | -0.954% | -0.834% | 9,401 | 38.03% [37.05%, 39.01%] | +0.012% | -0.773% | -0.755% | -0.422% | -0.699% | 9,393 | 43.56% | +0.530% | -0.122% | +1.760 | PASS |
| `strategy_lab:floor_reversal` | 12,237 | -1.086% | -0.907% | 12,225 | 44.34% [43.46%, 45.22%] | -0.268% | -1.053% | -1.077% | -0.883% | -1.138% | 12,184 | 50.34% | +0.831% | -1.369% | +1.723 | PASS |
| `strategy_lab:distribution_warning` | 16,706 | +0.344% | +0.146% | 16,662 | 57.63% [56.88%, 58.38%] | +0.156% | +0.156% | +0.131% | -0.370% | -0.037% | 16,501 | 57.30% | -1.097% | -0.040% | -3.489 | — |
| `strategy_lab:persistent_momentum` | 11,381 | -0.946% | -0.755% | 11,373 | 39.15% [38.26%, 40.05%] | +0.040% | -0.745% | -0.684% | -0.214% | -0.484% | 11,353 | 42.74% | +0.529% | -0.238% | +1.744 | PASS |
| `strategy_lab:signed_volume_continuation` | 30,874 | -0.999% | -0.825% | 30,843 | 37.19% [36.65%, 37.73%] | -0.042% | -0.827% | -0.772% | -0.145% | -0.434% | 30,788 | 41.00% | +0.521% | -0.136% | +2.575 | PASS |
| `strategy_lab:trend_filtered_reversion` | 29,040 | -0.855% | -0.727% | 29,035 | 41.86% [41.30%, 42.43%] | +0.157% | -0.628% | -0.663% | -0.431% | -0.654% | 28,971 | 43.38% | +0.378% | -0.523% | +1.535 | PASS |
| `strategy_lab:annual_high_proximity` | 13,589 | -0.671% | -0.467% | 13,578 | 41.02% [40.20%, 41.85%] | +0.425% | -0.360% | -0.254% | +0.518% | +0.189% | 13,543 | 46.30% | +1.598% | +0.766% | +5.934 | PASS |
| `strategy_lab:market_view` | 4,276,294 | -0.365% | -0.336% | 4,271,098 | 43.79% [43.75%, 43.84%] | +0.064% | -0.319% | -0.270% | -0.222% | -0.128% | 4,232,863 | 46.42% | -0.203% | +0.070% | -3.767 | FAIL |
| `rising_storm` | 356 | -4.358% | -0.269% | 356 | 16.85% [13.32%, 21.09%] | -8.370% | -9.138% | +0.229% | -6.669% | -0.091% | 245 | 24.08% | -10.199% | +0.051% | -2.440 | FAIL |
| `high_risk` | 43 | -0.188% | +1.347% | 37 | 59.46% [43.49%, 73.65%] | +3.739% | +3.739% | +0.906% | +4.602% | +0.185% | 9 | 77.78% | +14.139% | +3.929% | +7.770 | — |
| `triple_confirmation` | 48 | -4.684% | -1.907% | 48 | 14.58% [7.25%, 27.17%] | -6.204% | -6.977% | -2.082% | -6.046% | -2.219% | 42 | 30.95% | -8.484% | -2.069% | -1.228 | FAIL |
| `seven_factors` | 2,037 | -3.947% | -0.784% | 2,037 | 20.96% [19.25%, 22.78%] | -6.080% | -6.852% | -0.817% | -5.827% | -0.927% | 1,833 | 27.77% | -8.939% | -0.964% | -1.783 | FAIL |
| `generate_signal` | 2,867 | -3.342% | -0.720% | 2,867 | 25.67% [24.11%, 27.30%] | -4.839% | -5.561% | -0.695% | -5.621% | -0.812% | 2,579 | 28.58% | -9.061% | -1.025% | -2.132 | FAIL |
| `pattern_rankings` | 197 | -0.692% | -0.688% | 197 | 44.16% [37.41%, 51.14%] | -0.069% | -0.461% | -0.447% | -0.648% | -0.648% | 196 | 48.47% | -0.234% | -0.234% | -0.464 | FAIL |
| `next_day_pressure` | 356 | +0.046% | -0.209% | 356 | 55.34% [50.14%, 60.42%] | -0.221% | -0.221% | -0.400% | +0.289% | -1.324% | 317 | 64.67% | +3.474% | +0.964% | +0.919 | — |
| `swing_main` | 381 | -0.647% | -0.837% | 381 | 41.47% [36.63%, 46.48%] | +0.258% | -0.527% | -0.094% | -0.072% | +1.227% | 344 | 46.80% | -1.059% | +0.530% | -0.407 | FAIL |
| `key_branch` | 560 | -2.873% | +0.350% | 560 | 22.86% [19.57%, 26.51%] | -3.496% | -4.274% | +1.762% | -2.784% | +1.454% | 480 | 27.08% | -5.185% | +1.927% | -1.860 | FAIL |
| `entry_signal` | 10,597 | -0.473% | -0.731% | 10,597 | 38.33% [37.41%, 39.26%] | +0.723% | -0.063% | -0.944% | +0.188% | -0.853% | 10,585 | 40.35% | -0.291% | -0.283% | -0.422 | FAIL |
| `valuation_engine` | 1,910 | -0.288% | -1.136% | 1,910 | 34.45% [32.35%, 36.61%] | +0.214% | -0.572% | -0.568% | -2.585% | +1.044% | 1,908 | 43.97% | +0.858% | -2.065% | +1.794 | PASS |
| `etf_recommendations` | 0 | — | — | 0 | — | — | — | — | — | — | 0 | — | — | — | — | FAIL |

<!-- table:T2.3b source:summary.json#strategies -->
| 策略 ID | 評測基準 | N | 中位數淨報酬% | P10 尾端% | 最差單筆% | 盈虧比 Payoff | PF | Petersen t 值 | 出場日數 | 等權 MDD% | 年化 Sharpe | 年化 Sortino | 壓力後淨報酬% | 壓力測試 | 正報酬年數 | 日均/最大選股數 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | `managed` | 10,500 | -1.304% | -13.046% | -28.164% | 1.363 | 1.039 | +0.678 | 1,446 | -35.297% | +0.284 | +0.362 | -0.034% | FAIL | 4/9 | 7.44 / 57 |
| `strategy_lab:boll_squeeze` | `managed` | 3,931 | -0.785% | -11.372% | -22.379% | 1.271 | 1.014 | +0.198 | 1,142 | -21.630% | +0.093 | +0.121 | -0.152% | FAIL | 6/9 | 3.48 / 31 |
| `strategy_lab:ma20_pullback` | `managed` | 9,393 | -1.552% | -15.755% | -23.334% | 1.460 | 1.099 | +1.431 | 1,462 | -33.299% | +0.595 | +0.863 | +0.266% | PASS | 5/9 | 6.86 / 52 |
| `strategy_lab:floor_reversal` | `managed` | 12,184 | -0.442% | -15.755% | -37.939% | 1.019 | 0.928 | -0.463 | 1,797 | -63.527% | -0.174 | -0.230 | -0.525% | FAIL | 4/9 | 6.79 / 355 |
| `strategy_lab:distribution_warning` | `managed` | 16,706 | +1.284% | -10.469% | -63.967% | 0.776 | 1.075 | +1.685 | 2,059 | -59.794% | +0.590 | +0.863 | — | — | 6/9 | 8.13 / 68 |
| `strategy_lab:persistent_momentum` | `managed` | 11,353 | -2.480% | -20.745% | -30.590% | 1.453 | 1.067 | +1.285 | 1,680 | -29.225% | +0.498 | +0.718 | +0.213% | PASS | 6/9 | 7.26 / 61 |
| `strategy_lab:signed_volume_continuation` | `managed` | 30,788 | -2.529% | -19.859% | -56.773% | 1.561 | 1.070 | +1.661 | 2,115 | -41.120% | +0.577 | +0.732 | +0.198% | PASS | 7/9 | 14.44 / 70 |
| `strategy_lab:trend_filtered_reversion` | `managed` | 29,015 | -2.646% | -8.769% | -19.902% | 1.356 | 0.849 | -2.995 | 2,091 | -84.828% | -1.014 | -1.215 | -0.820% | FAIL | 3/9 | 13.81 / 152 |
| `strategy_lab:annual_high_proximity` | `managed` | 13,543 | -2.234% | -12.761% | -26.486% | 1.652 | 1.232 | +4.242 | 1,793 | -26.917% | +1.638 | +2.313 | +1.015% | PASS | 7/8 | 7.38 / 59 |
| `strategy_lab:market_view` | `5d` | 4,271,098 | -0.417% | -5.924% | -100.966% | 1.065 | 0.840 | -11.467 | 2,433 | -80.521% | -3.690 | -4.797 | -0.417% | FAIL | 0/11 | 1756.88 / 1,985 |
| `rising_storm` | `5d` | 356 | -7.113% | -26.014% | -39.691% | 0.392 | 0.079 | -2.244 | 7 | -12.388% | -9.307 | -8.493 | -9.338% | FAIL | 0/1 | 50.86 / 111 |
| `high_risk` | `5d` | 37 | +5.136% | -14.596% | -18.116% | 1.384 | 2.030 | +0.800 | 5 | -2.091% | +5.774 | +15.321 | — | — | 1/1 | 7.17 / 14 |
| `triple_confirmation` | `5d` | 48 | -6.596% | -17.549% | -38.033% | 0.974 | 0.166 | -2.691 | 7 | -9.421% | -16.032 | -11.863 | -7.177% | FAIL | 0/1 | 6.86 / 10 |
| `seven_factors` | `5d` | 2,037 | -5.427% | -20.995% | -38.141% | 0.520 | 0.138 | -2.465 | 10 | -13.058% | -10.752 | -9.231 | -7.052% | FAIL | 0/1 | 254.62 / 315 |
| `generate_signal` | `5d` | 2,867 | -4.886% | -19.356% | -38.197% | 0.698 | 0.241 | -2.653 | 10 | -10.677% | -11.656 | -9.719 | -5.748% | FAIL | 0/1 | 358.38 / 418 |
| `pattern_rankings` | `5d` | 197 | -0.456% | -5.657% | -27.454% | 1.011 | 0.800 | -1.452 | 9 | -1.071% | -7.138 | -7.406 | -0.560% | FAIL | 1/5 | 39.80 / 40 |
| `next_day_pressure` | `5d` | 356 | +1.785% | -13.799% | -41.481% | 0.734 | 0.944 | -0.166 | 15 | -4.751% | -0.682 | -1.130 | — | — | 0/1 | 35.70 / 50 |
| `swing_main` | `5d` | 381 | -1.018% | -6.072% | -16.799% | 1.068 | 0.757 | -0.940 | 10 | -1.056% | -4.722 | -5.402 | -0.727% | FAIL | 0/1 | 38.10 / 50 |
| `key_branch` | `5d` | 560 | -2.907% | -14.033% | -31.399% | 0.594 | 0.176 | -2.326 | 9 | -7.490% | -11.304 | -9.570 | -4.474% | FAIL | 0/1 | 80.00 / 80 |
| `entry_signal` | `5d` | 10,597 | -0.638% | -3.765% | -22.193% | 1.534 | 0.953 | -0.203 | 57 | -3.592% | -0.426 | -0.652 | -0.263% | FAIL | 2/7 | 1514.00 / 1,631 |
| `valuation_engine` | `5d` | 1,910 | -0.993% | -4.916% | -31.843% | 1.318 | 0.693 | -12.922 | 16 | -1.818% | -7.298 | -6.810 | -0.772% | FAIL | 0/2 | 636.67 / 867 |
| `etf_recommendations` | `1d` | 21 | -0.426% | -1.772% | -2.132% | 0.377 | 0.063 | — | 1 | -0.593% | — | — | -0.793% | FAIL | 0/1 | 21.00 / 21 |

<!-- table:T2.3c source:summary.json#strategies[strategy_lab:*].managed_metrics -->
| 策略家族 ID | 選取模式 | 方向 | N | 勝率% (95% CI) | 毛報酬% | 淨報酬% | 超額 Alpha% | PF | Petersen t 值 | MDD% | 年化 Sharpe | 年化 Sortino | 平均持有日 | 平均 MFE% | 平均 MAE% | 壓力測試 | 正報酬年數 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | `walk_forward_oos` | `long` | 10,500 | 43.26% [42.31%, 44.21%] | +0.953% | +0.166% | -0.333% | 1.039 | +0.678 | -35.297% | +0.284 | +0.362 | 19.64 | +10.120% | -7.005% | FAIL | 4/9 |
| `strategy_lab:boll_squeeze` | `walk_forward_oos` | `long` | 3,931 | 44.37% [42.82%, 45.92%] | +0.834% | +0.048% | -0.324% | 1.014 | +0.198 | -21.630% | +0.093 | +0.121 | 19.55 | +8.156% | -5.848% | FAIL | 6/9 |
| `strategy_lab:ma20_pullback` | `walk_forward_oos` | `long` | 9,393 | 42.95% [41.95%, 43.95%] | +1.253% | +0.466% | -0.186% | 1.099 | +1.431 | -33.299% | +0.595 | +0.863 | 18.75 | +11.349% | -7.502% | PASS | 5/9 |
| `strategy_lab:floor_reversal` | `walk_forward_oos` | `long` | 12,184 | 47.66% [46.77%, 48.55%] | +0.461% | -0.325% | -2.525% | 0.928 | -0.463 | -63.527% | -0.174 | -0.230 | 18.04 | +8.805% | -7.359% | FAIL | 4/9 |
| `strategy_lab:distribution_warning` | `walk_forward_oos` | `avoid` | 16,706 | 57.94% [57.19%, 58.69%] | +0.231% | +0.231% | +0.156% | 1.075 | +1.685 | -59.794% | +0.590 | +0.863 | 4.13 | +6.068% | -6.836% | — | 6/9 |
| `strategy_lab:persistent_momentum` | `walk_forward_oos` | `long` | 11,353 | 42.33% [41.43%, 43.24%] | +1.200% | +0.413% | -0.354% | 1.067 | +1.285 | -29.225% | +0.498 | +0.718 | 19.02 | +14.643% | -9.988% | PASS | 6/9 |
| `strategy_lab:signed_volume_continuation` | `walk_forward_oos` | `long` | 30,788 | 40.67% [40.13%, 41.22%] | +1.186% | +0.398% | -0.258% | 1.070 | +1.661 | -41.120% | +0.577 | +0.732 | 19.25 | +13.746% | -9.099% | PASS | 7/9 |
| `strategy_lab:trend_filtered_reversion` | `walk_forward_oos` | `long` | 29,015 | 38.48% [37.93%, 39.04%] | +0.165% | -0.620% | -0.843% | 0.849 | -2.995 | -84.828% | -1.014 | -1.215 | 8.22 | +8.368% | -5.902% | FAIL | 3/9 |
| `strategy_lab:annual_high_proximity` | `walk_forward_oos` | `long` | 13,543 | 42.72% [41.88%, 43.55%] | +2.004% | +1.215% | +0.383% | 1.232 | +4.242 | -26.917% | +1.638 | +2.313 | 16.56 | +14.152% | -7.815% | PASS | 7/8 |

### 2.4 Strategy Lab 全部 28 個預宣告變體完整明細

<!-- table:T2.4 source:summary.json#strategy_lab_variants -->
| 變體 ID | 所屬家族 | 方向 | 基準/優化 | 出場政策 | 主期/停損/停利 | 動態 N | 動態勝率% | 動態淨報酬% | 動態 Alpha% | 動態 PF | 動態 t 值 | 動態 MDD% | 動態壓力 | T+1 淨報酬% | T+5 淨報酬% | T+20 淨報酬% | 正報酬年數 | 首要出場原因 (佔比%) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `breakout_base` | `breakout` | `long` | 基準 | `bracket_trailing` | 10d / 6.0% / 12.0% | 37,418 | 39.10% | -0.848% | -1.044% | 0.745 | -11.338 | -96.940% | FAIL | -1.220% | -0.865% | +0.474% | 0/10 | `risk_stop` (37.49%) |
| `breakout_no_chase` | `breakout` | `long` | 優化 | `bracket_trailing` | 10d / 5.5% / 11.0% | 12,874 | 40.70% | -0.433% | -0.602% | 0.819 | -4.519 | -64.298% | FAIL | -0.971% | -0.626% | +0.381% | 1/10 | `time_stop` (58.44%) |
| `breakout_hold20` | `breakout` | `long` | 優化 | `time_or_emergency_stop` | 20d / 20.0% / — | 11,100 | 44.06% | +0.358% | -0.142% | 1.109 | +2.145 | -22.794% | PASS | -0.977% | -0.630% | +0.389% | 6/10 | `time_stop` (98.05%) |
| `breakout_trend_hold20` | `breakout` | `long` | 優化 | `time_or_emergency_stop` | 20d / 20.0% / — | 15,205 | 42.64% | +0.455% | -0.224% | 1.082 | +1.775 | -39.076% | PASS | -1.225% | -0.818% | +0.488% | 6/10 | `time_stop` (89.60%) |
| `boll_squeeze_base` | `boll_squeeze` | `long` | 基準 | `bracket_trailing` | 10d / 5.0% / 10.0% | 1,533 | 29.03% | -1.816% | -2.031% | 0.498 | -11.731 | -97.648% | FAIL | -1.603% | -1.788% | -1.263% | 0/10 | `risk_stop` (51.34%) |
| `boll_squeeze_confirmed` | `boll_squeeze` | `long` | 優化 | `bracket_trailing` | 10d / 5.0% / 10.0% | 4,636 | 39.41% | -0.592% | -0.633% | 0.755 | -5.262 | -67.792% | FAIL | -1.063% | -0.739% | +0.098% | 0/10 | `time_stop` (53.82%) |
| `boll_squeeze_hold20` | `boll_squeeze` | `long` | 優化 | `time_or_emergency_stop` | 20d / 15.0% / — | 4,354 | 44.33% | +0.085% | -0.259% | 1.024 | +0.375 | -21.709% | FAIL | -1.069% | -0.754% | +0.121% | 7/10 | `time_stop` (93.20%) |
| `ma20_pullback_base` | `ma20_pullback` | `long` | 基準 | `bracket_trailing` | 10d / 5.0% / 8.0% | 41,987 | 39.80% | -0.711% | -0.840% | 0.752 | -7.744 | -93.689% | FAIL | -0.990% | -0.684% | +0.155% | 0/10 | `risk_stop` (36.59%) |
| `ma20_pullback_confirmed` | `ma20_pullback` | `long` | 優化 | `bracket_trailing` | 10d / 4.5% / 8.0% | 28,096 | 38.41% | -0.687% | -0.894% | 0.745 | -7.344 | -89.719% | FAIL | -0.999% | -0.734% | +0.094% | 0/10 | `risk_stop` (38.71%) |
| `ma20_pullback_hold20` | `ma20_pullback` | `long` | 優化 | `time_or_emergency_stop` | 20d / 15.0% / — | 10,038 | 43.00% | +0.442% | -0.236% | 1.095 | +1.445 | -33.283% | PASS | -1.059% | -0.813% | +0.503% | 6/10 | `time_stop` (85.38%) |
| `floor_reversal_base` | `floor_reversal` | `long` | 基準 | `bracket_trailing` | 5d / 5.0% / 6.0% | 14,411 | 41.29% | -1.097% | -1.296% | 0.566 | -4.881 | -99.957% | FAIL | -0.790% | -0.806% | +1.182% | 0/10 | `time_stop` (46.65%) |
| `floor_reversal_regime` | `floor_reversal` | `long` | 優化 | `bracket_trailing` | 5d / 4.5% / 6.0% | 12,509 | 40.77% | -1.041% | -1.090% | 0.569 | -5.044 | -99.742% | FAIL | -0.781% | -0.971% | +0.957% | 0/10 | `time_stop` (45.60%) |
| `floor_reversal_hold20` | `floor_reversal` | `long` | 優化 | `time_or_emergency_stop` | 20d / 15.0% / — | 12,868 | 47.72% | -0.257% | -2.503% | 0.942 | -0.387 | -63.719% | FAIL | -0.845% | -1.026% | +0.845% | 5/10 | `time_stop` (83.63%) |
| `distribution_warning_base` | `distribution_warning` | `avoid` | 基準 | `avoidance_horizon` | 5d / 0.0% / — | 22,663 | 57.77% | +0.131% | +0.116% | 1.038 | +0.989 | -46.257% | — | +0.394% | +0.131% | -1.096% | 6/11 | `avoidance_horizon` (100.00%) |
| `distribution_warning_confirmed` | `distribution_warning` | `avoid` | 優化 | `avoidance_horizon` | 5d / 0.0% / — | 16,209 | 57.22% | +0.070% | +0.034% | 1.020 | +0.430 | -58.309% | — | +0.389% | +0.070% | -1.218% | 5/11 | `avoidance_horizon` (100.00%) |
| `distribution_warning_short3d` | `distribution_warning` | `avoid` | 優化 | `avoidance_horizon` | 3d / 0.0% / — | 13,264 | 57.36% | +0.307% | +0.089% | 1.116 | +2.351 | -43.948% | — | +0.320% | +0.106% | -1.008% | 6/11 | `avoidance_horizon` (100.00%) |
| `persistent_momentum_base` | `persistent_momentum` | `long` | 基準 | `bracket_trailing` | 20d / 8.0% / 16.0% | 16,407 | 48.03% | -0.423% | -1.241% | 0.897 | -2.675 | -70.557% | FAIL | -1.085% | -0.653% | +0.735% | 2/10 | `risk_stop` (36.81%) |
| `persistent_momentum_regime` | `persistent_momentum` | `long` | 優化 | `bracket_trailing` | 20d / 7.0% / 15.0% | 11,378 | 45.60% | -0.461% | -1.315% | 0.884 | -3.003 | -72.686% | FAIL | -1.072% | -0.670% | +0.713% | 1/10 | `risk_stop` (42.19%) |
| `persistent_momentum_hold20` | `persistent_momentum` | `long` | 優化 | `time_or_emergency_stop` | 20d / 20.0% / — | 16,407 | 42.77% | +0.523% | -0.295% | 1.086 | +1.729 | -39.845% | PASS | -1.085% | -0.653% | +0.735% | 6/10 | `time_stop` (86.65%) |
| `persistent_momentum_regime_hold20` | `persistent_momentum` | `long` | 優化 | `time_or_emergency_stop` | 20d / 20.0% / — | 11,378 | 42.63% | +0.594% | -0.260% | 1.097 | +1.860 | -28.960% | PASS | -1.072% | -0.670% | +0.713% | 7/10 | `time_stop` (86.81%) |
| `signed_volume_base` | `signed_volume_continuation` | `long` | 基準 | `bracket_trailing` | 20d / 7.0% / 14.0% | 39,163 | 43.94% | -0.608% | -1.301% | 0.844 | -5.168 | -81.600% | FAIL | -1.141% | -0.833% | +0.563% | 0/10 | `risk_stop` (40.09%) |
| `signed_volume_confirmed` | `signed_volume_continuation` | `long` | 優化 | `bracket_trailing` | 20d / 6.5% / 13.0% | 23,664 | 43.64% | -0.522% | -1.243% | 0.859 | -4.002 | -72.403% | FAIL | -1.133% | -0.661% | +0.732% | 2/10 | `risk_stop` (41.21%) |
| `signed_volume_hold20` | `signed_volume_continuation` | `long` | 優化 | `time_or_emergency_stop` | 20d / 20.0% / — | 33,305 | 40.68% | +0.415% | -0.253% | 1.074 | +1.858 | -41.502% | PASS | -1.161% | -0.813% | +0.533% | 8/10 | `time_stop` (90.60%) |
| `signed_volume_confirmed_hold20` | `signed_volume_continuation` | `long` | 優化 | `time_or_emergency_stop` | 20d / 20.0% / — | 19,643 | 41.83% | +0.510% | -0.189% | 1.090 | +1.925 | -36.226% | PASS | -1.137% | -0.645% | +0.545% | 7/10 | `time_stop` (89.89%) |
| `trend_filtered_reversion_base` | `trend_filtered_reversion` | `long` | 基準 | `time_or_emergency_stop` | 10d / 8.0% / — | 34,335 | 38.90% | -0.572% | -0.826% | 0.856 | -2.990 | -84.918% | FAIL | -1.031% | -0.608% | +0.405% | 4/10 | `time_stop` (65.72%) |
| `trend_filtered_reversion_deep` | `trend_filtered_reversion` | `long` | 優化 | `time_or_emergency_stop` | 10d / 8.0% / — | 24,732 | 38.18% | -0.626% | -0.891% | 0.850 | -2.898 | -87.385% | FAIL | -1.007% | -0.555% | +0.483% | 3/10 | `time_stop` (62.88%) |
| `annual_high_proximity_base` | `annual_high_proximity` | `long` | 基準 | `time_or_emergency_stop` | 20d / 12.0% / — | 15,130 | 42.67% | +1.126% | +0.452% | 1.219 | +4.288 | -27.028% | PASS | -1.058% | -0.390% | +1.490% | 8/10 | `time_stop` (70.12%) |
| `annual_high_proximity_tight` | `annual_high_proximity` | `long` | 優化 | `time_or_emergency_stop` | 20d / 12.0% / — | 10,868 | 41.35% | +0.816% | +0.183% | 1.147 | +2.931 | -28.305% | PASS | -1.188% | -0.593% | +1.171% | 8/10 | `time_stop` (66.17%) |

### 2.5 橫截面排序能力分析（Pearson IC／Spearman RankIC／IC-IR／五分位價差）

<!-- table:T2.5 source:summary.json#strategies[*].cross_sectional -->
| 策略 ID | 方向語意 | 主期 | IC 日數 | Pearson IC | Spearman RankIC | IC-IR | Q5 前段報酬% | Q1 後段報酬% | Q5−Q1 價差% | 1d RankIC | 5d RankIC | 10d RankIC | 20d RankIC |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:market_view` | `bullish_higher_is_better` | `5d` | 2,432 | +0.0055 | -0.0270 | -0.2430 | +0.169% | +0.040% | +0.128% | -0.0360 | -0.0270 | -0.0194 | -0.0164 |
| `rising_storm` | `bullish_higher_is_better` | `5d` | 7 | +0.2199 | +0.3106 | +1.2074 | -3.206% | -8.052% | +4.846% | +0.1770 | +0.3106 | +0.1736 | +0.1444 |
| `high_risk` | `risk_inverted_higher_risk_predicts_lower_return` | `5d` | 4 | +0.3239 | +0.1803 | +0.2669 | -3.392% | -10.006% | +6.614% | +0.2109 | +0.1803 | +0.6386 | -0.0286 |
| `triple_confirmation` | `bullish_higher_is_better` | `5d` | 1 | +0.5798 | +0.4082 | — | -5.339% | -12.898% | +7.559% | -0.4082 | +0.4082 | +0.6124 | +0.4082 |
| `seven_factors` | `bullish_higher_is_better` | `5d` | 8 | +0.0210 | +0.0221 | +0.3146 | -5.637% | -5.978% | +0.341% | -0.0205 | +0.0221 | -0.0061 | -0.0160 |
| `generate_signal` | `bullish_higher_is_better` | `5d` | 8 | +0.0537 | +0.0580 | +0.5561 | -5.551% | -6.458% | +0.907% | +0.0218 | +0.0580 | +0.0252 | +0.0276 |
| `pattern_rankings` | `bullish_higher_is_better` | `5d` | 5 | +0.0316 | +0.0333 | +0.9459 | +1.625% | +1.108% | +0.517% | +0.0179 | +0.0333 | +0.0207 | +0.0205 |
| `next_day_pressure` | `risk_inverted_higher_risk_predicts_lower_return` | `5d` | 10 | -0.0774 | -0.1294 | -0.9761 | +0.943% | +1.285% | -0.343% | -0.1361 | -0.1294 | -0.1103 | -0.1055 |
| `swing_main` | `bullish_higher_is_better` | `5d` | 10 | +0.0643 | +0.0950 | +0.4659 | +0.773% | -0.721% | +1.494% | +0.0580 | +0.0950 | +0.0333 | +0.0903 |
| `key_branch` | `bullish_higher_is_better` | `5d` | 7 | +0.0607 | +0.0666 | +0.4549 | -2.637% | -3.724% | +1.086% | +0.0395 | +0.0666 | +0.0829 | +0.0395 |
| `entry_signal` | `bullish_higher_is_better` | `5d` | 7 | -0.0465 | +0.0092 | +0.1646 | +0.735% | +1.348% | -0.612% | +0.0271 | +0.0092 | +0.0385 | +0.0842 |
| `valuation_engine` | `bullish_higher_is_better` | `5d` | 3 | -0.0140 | +0.0292 | +0.3233 | +0.002% | +0.190% | -0.188% | +0.0743 | +0.0292 | +0.0702 | +0.0179 |
| `etf_recommendations` | `bullish_higher_is_better` | `1d` | 1 | -0.3602 | -0.3257 | — | +0.269% | +0.874% | -0.605% | -0.3257 | — | — | — |

### 2.6 關鍵策略子分組拆解（`sub_buckets`）

#### `generate_signal`（七因子整合買賣訊號分層）

<!-- table:T2.6a source:summary.json#strategies.generate_signal.sub_buckets -->
| 子分組 (sub_bucket) | 方向 | 樣本數 N | 勝率% | 主持有期淨報酬% | 大盤基準% | 超額 Alpha% | PF | Petersen t 值 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `normal_buy` | `long` | 110 | 19.09% | -5.862% | -5.875% | +0.013% | 0.176 | -3.344 |
| `observe_buy` | `long` | 2,568 | 22.00% | -6.645% | -5.700% | -0.945% | 0.148 | -2.471 |
| `all_buy` | `long` | 2,678 | 21.88% | -6.613% | -5.707% | -0.905% | 0.149 | -2.523 |
| `neutral` | `long` | 1,301 | 21.21% | -5.780% | -4.527% | -1.253% | 0.179 | -2.869 |
| `normal_sell` | `avoid` | 125 | 71.20% | +4.088% | -3.564% | +0.524% | 3.486 | +1.641 |
| `strong_sell` | `avoid` | 64 | 95.31% | +19.610% | -13.873% | +5.737% | 141.337 | +2.375 |
| `all_sell` | `avoid` | 189 | 79.37% | +9.344% | -7.055% | +2.289% | 9.232 | +2.043 |

#### `valuation_engine`（六階估值與 EPS 評級分層）

<!-- table:T2.6b source:summary.json#strategies.valuation_engine.sub_buckets -->
| 子分組 (sub_bucket) | 方向 | 樣本數 N | 勝率% | 主持有期淨報酬% | 大盤基準% | 超額 Alpha% | PF | Petersen t 值 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `tier:特價` | `long` | 1,427 | 33.92% | -0.599% | -0.045% | -0.554% | 0.674 | -6.108 |
| `tier:便宜` | `long` | 483 | 36.02% | -0.491% | +0.117% | -0.608% | 0.745 | -3.640 |
| `tier:合理` | `long` | 432 | 39.35% | -0.097% | +0.264% | -0.362% | 0.949 | -0.241 |
| `tier:偏高` | `long` | 379 | 36.94% | -0.795% | +0.133% | -0.927% | 0.657 | -5.129 |
| `tier:昂貴` | `long` | 284 | 34.86% | -0.411% | +0.204% | -0.615% | 0.836 | -0.915 |
| `tier:瘋狂` | `long` | 1,499 | 35.16% | -0.671% | +0.511% | -1.182% | 0.747 | -1.429 |
| `eps_grade:S` | `long` | 156 | 64.10% | +3.002% | -0.071% | +3.073% | 3.429 | +17.671 |
| `eps_grade:AA` | `long` | 112 | 43.75% | +1.030% | +0.076% | +0.953% | 1.541 | +1.035 |
| `eps_grade:A` | `long` | 154 | 45.45% | +0.758% | -0.064% | +0.822% | 1.359 | +1.717 |
| `eps_grade:B` | `long` | 182 | 41.21% | -0.150% | +0.055% | -0.205% | 0.922 | -0.638 |
| `eps_grade:無` | `long` | 3,900 | 33.33% | -0.828% | +0.252% | -1.080% | 0.636 | -3.767 |

#### `pattern_rankings`（加權綜合排行與單一型態前 5 名／後 5 名代表）

<!-- table:T2.6c source:summary.json#strategies.pattern_rankings.sub_buckets -->
| 子分組 (sub_bucket) | 方向 | 樣本數 N | 勝率% | 主持有期淨報酬% | 大盤基準% | 超額 Alpha% | PF | Petersen t 值 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `weighted:ALL:bearish` | `avoid` | 99 | 40.40% | -1.358% | +1.715% | +0.357% | 0.528 | -0.867 |
| `weighted:ALL:bullish` | `long` | 98 | 47.96% | +0.446% | +1.705% | -1.260% | 1.259 | +0.429 |
| `weighted:D:bearish` | `avoid` | 99 | 40.40% | -1.076% | +1.715% | +0.639% | 0.566 | -0.834 |
| `weighted:D:bullish` | `long` | 99 | 50.51% | +0.615% | +1.715% | -1.100% | 1.473 | +0.525 |
| `weighted:W:bearish` | `avoid` | 99 | 35.35% | -1.735% | +1.715% | -0.019% | 0.430 | -0.988 |
| `weighted:W:bullish` | `long` | 98 | 56.12% | +0.845% | +1.661% | -0.816% | 1.618 | +0.787 |
| `pattern:W:bullish:falling_wedge` | `long` | 99 | 55.56% | +2.306% | +1.817% | +0.490% | 2.644 | +2.426 |
| `pattern:D:bullish:bull_flag` | `long` | 34 | 61.76% | +2.039% | +4.391% | -2.352% | 3.183 | +0.928 |
| `pattern:W:bullish:morning_star` | `long` | 98 | 61.22% | +1.555% | +1.661% | -0.106% | 2.174 | +1.075 |
| `pattern:D:bullish:hammer` | `long` | 93 | 51.61% | +1.469% | +1.687% | -0.219% | 2.290 | +2.678 |
| `pattern:D:bullish:double_bottom` | `long` | 100 | 47.00% | +1.415% | +1.768% | -0.353% | 2.045 | +0.990 |
| `pattern:D:bearish:three_black_crows` | `avoid` | 98 | 42.86% | -1.532% | +1.755% | +0.223% | 0.509 | -0.992 |
| `pattern:D:bearish:harami_bearish` | `avoid` | 97 | 40.21% | -1.611% | +1.656% | +0.045% | 0.365 | -1.813 |
| `pattern:W:bearish:double_top` | `avoid` | 100 | 36.00% | -1.661% | +1.768% | +0.107% | 0.290 | -1.479 |
| `pattern:D:bearish:evening_star` | `avoid` | 98 | 44.90% | -2.371% | +1.733% | -0.639% | 0.335 | -1.338 |
| `pattern:D:bearish:bearish_engulfing` | `avoid` | 100 | 39.00% | -3.038% | +1.768% | -1.270% | 0.349 | -2.288 |

#### `strategy_lab:market_view`、`entry_signal` 與 `etf_recommendations` 子分組

<!-- table:T2.6d source:summary.json#strategies.market_view+entry_signal+etf.sub_buckets -->
| 策略 ID | 子分組 (sub_bucket) | 方向 | 樣本數 N | 勝率% | 主持有期淨報酬% | 大盤基準% | 超額 Alpha% | PF | Petersen t 值 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:market_view` | `bearish` | `avoid` | 2,185,330 | 50.90% | -0.042% | +0.068% | +0.026% | 0.975 | -0.632 |
| `strategy_lab:market_view` | `bullish` | `long` | 2,085,768 | 36.35% | -0.610% | -0.030% | -0.580% | 0.735 | -14.119 |
| `strategy_lab:market_view` | `confidence:high` | `directional` | 1,300,528 | 43.07% | -0.478% | +0.136% | -0.299% | 0.827 | -7.181 |
| `strategy_lab:market_view` | `confidence:low` | `directional` | 1,626,701 | 43.31% | -0.300% | -0.052% | -0.306% | 0.806 | -42.708 |
| `strategy_lab:market_view` | `confidence:medium` | `directional` | 1,343,869 | 45.07% | -0.189% | -0.005% | -0.197% | 0.895 | -7.931 |
| `entry_signal` | `分三批建倉` | `long` | 311 | 27.97% | -0.793% | +1.661% | -2.453% | 0.530 | -12.118 |
| `entry_signal` | `分兩批建倉` | `long` | 7,079 | 38.54% | -0.050% | +0.832% | -0.882% | 0.960 | -0.164 |
| `entry_signal` | `少量試單` | `long` | 3,207 | 38.88% | -0.020% | +0.914% | -0.935% | 0.987 | -0.058 |
| `entry_signal` | `等待回檔／確認` | `long` | 1,792 | 43.64% | +0.710% | +1.016% | -0.306% | 1.316 | +1.450 |
| `etf_recommendations` | `active_etf` | `long` | 27 | 59.26% | +0.164% | -0.947% | +1.111% | 2.170 | — |
| `etf_recommendations` | `passive_etf` | `long` | 38 | 7.89% | -0.925% | -1.075% | +0.150% | 0.014 | -2.811 |
| `etf_recommendations` | `中性配置` | `long` | 25 | 48.00% | -0.070% | -0.947% | +0.876% | 0.746 | — |
| `etf_recommendations` | `優先布局` | `long` | 5 | 20.00% | -0.419% | -0.947% | +0.527% | 0.129 | — |
| `etf_recommendations` | `分批觀察` | `long` | 16 | 12.50% | -0.647% | -0.947% | +0.299% | 0.048 | — |
| `etf_recommendations` | `暫緩` | `long` | 13 | 30.77% | -0.127% | -0.884% | +0.757% | 0.623 | -0.467 |
| `etf_recommendations` | `資料待補` | `long` | 6 | 0.00% | -2.477% | -1.898% | -0.580% | 0.000 | -3.940 |

### 2.7 避險與賣壓警示策略計分原則

本系統所有避險警示策略（`strategy_lab:distribution_warning`、`high_risk`、`next_day_pressure`、空方型態與 `generate_signal` 賣出子組）一律採用**零放空成本避跌效益** `r_avoid = -(close[t+H] / open[t+1] - 1)` 衡量「避開後續下跌」的保護效果，因此**不套用虛構放空成本**、多單壓力測試欄位標示為 `—`（不適用），不可詮釋為實際放空可獲利策略；其相對大盤超額避跌 Alpha 定義為 `r_avoid + B = -(r_stock - B)`（即標的相對於大盤之落後幅度）。

---

## 3. 失效與虧損策略根因診斷

### 3.1 `bracket_trailing` 出場機制結構性失效歸因

<!-- table:T3.1 source:summary.json#strategy_lab_variants -->
| 出場政策 (exit_policy) | 機制說明 | 變體數 | 淨報酬 ≤ 0 變體數 | 平均動態淨報酬% | 中位數動態淨報酬% | 平均 PF | 平均持有日 | 停損類出場平均佔比% | 時間／期滿出場平均佔比% |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `bracket_trailing` | 停損停利＋移動停利 | 12 | 12 | -0.770% | -0.647% | 0.744 | 6.77 | 42.27% | 31.98% |
| `time_or_emergency_stop` | 時間出場＋災難停損 | 13 | 3 | +0.298% | +0.442% | 1.052 | 17.04 | 17.79% | 82.21% |
| `avoidance_horizon` | 固定觀察期避險 | 3 | 0 | +0.169% | +0.131% | 1.058 | 4.33 | 0.00% | 100.00% |

上表實證證實 `bracket_trailing`（固定停損／停利＋浮盈 `+8%` 後啟動 `+1%` 保護與峰值回落 `7%` 移動停利）於全部 **12** 個變體中有 **12/12** 個呈虧損。在台股 10% 漲跌幅與高波動環境下，緊密固定停損與較早鎖死上行空間的停利會截斷右尾贏家、保留左尾停損單。下表針對 6 個同時具備 `bracket_trailing` 與 `time_or_emergency_stop` 的家族做同家族對照，量化改採 20 日時間出場＋災難停損後的績效變化：

<!-- table:T3.1b source:summary.json#strategy_lab_variants -->
| 策略家族 ID | 最佳 bracket 變體 | bracket 淨報酬% | bracket PF | 最佳 hold20 變體 | hold20 淨報酬% | hold20 PF | 淨報酬改善% | PF 改善 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | `breakout_no_chase` | -0.433% | 0.819 | `breakout_trend_hold20` | +0.455% | 1.082 | +0.888% | +0.263 |
| `strategy_lab:boll_squeeze` | `boll_squeeze_confirmed` | -0.592% | 0.755 | `boll_squeeze_hold20` | +0.085% | 1.024 | +0.677% | +0.269 |
| `strategy_lab:ma20_pullback` | `ma20_pullback_confirmed` | -0.687% | 0.745 | `ma20_pullback_hold20` | +0.442% | 1.095 | +1.129% | +0.350 |
| `strategy_lab:floor_reversal` | `floor_reversal_regime` | -1.041% | 0.569 | `floor_reversal_hold20` | -0.257% | 0.942 | +0.784% | +0.373 |
| `strategy_lab:persistent_momentum` | `persistent_momentum_base` | -0.423% | 0.897 | `persistent_momentum_regime_hold20` | +0.594% | 1.097 | +1.017% | +0.200 |
| `strategy_lab:signed_volume_continuation` | `signed_volume_confirmed` | -0.522% | 0.859 | `signed_volume_confirmed_hold20` | +0.510% | 1.090 | +1.032% | +0.231 |

### 3.2 未過關策略之成本侵蝕、隔夜跳空、鎖死略過與盤勢依賴

<!-- table:T3.2 source:summary.json#strategies -->
| 策略 ID | 毛報酬% | 淨報酬% | 成本拖累 (毛−淨)% | T+1 跳空 Gap% | 漲停略過 | 跌停鎖死離場 | 斷層隔離 | 表現最佳盤勢 | 表現最差盤勢 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | +0.953% | +0.166% | +0.787% | +0.517% | 24 | 23 | 1 | `bull_normal_vol` (+1.116%, N=3,448) | `bull_high_vol` (-1.546%, N=1,749) |
| `strategy_lab:boll_squeeze` | +0.834% | +0.048% | +0.786% | +0.382% | 0 | 3 | 0 | `bull_normal_vol` (+0.377%, N=1,215) | `range_high_vol` (-0.242%, N=930) |
| `strategy_lab:ma20_pullback` | +1.253% | +0.466% | +0.787% | +0.357% | 6 | 23 | 3 | `bull_normal_vol` (+1.920%, N=2,223) | `bull_high_vol` (-1.353%, N=1,093) |
| `strategy_lab:floor_reversal` | +0.461% | -0.325% | +0.786% | -0.145% | 48 | 300 | 18 | `bear_high_vol` (+0.890%, N=6,312) | `bull_high_vol` (-2.975%, N=325) |
| `strategy_lab:distribution_warning` | +0.231% | +0.231% | 0.000% | +0.205% | 0 | 0 | 8 | `bear_high_vol` (+0.588%, N=2,427) | `bull_normal_vol` (-0.031%, N=2,524) |
| `strategy_lab:persistent_momentum` | +1.200% | +0.413% | +0.787% | +0.406% | 10 | 54 | 2 | `bull_normal_vol` (+1.027%, N=2,048) | `bear_high_vol` (-0.453%, N=352) |
| `strategy_lab:signed_volume_continuation` | +1.186% | +0.398% | +0.788% | +0.726% | 266 | 161 | 14 | `range_high_vol` (+1.076%, N=6,654) | `range_normal_vol` (-0.394%, N=6,307) |
| `strategy_lab:trend_filtered_reversion` | +0.165% | -0.620% | +0.785% | +0.310% | 13 | 225 | 7 | `bull_normal_vol` (-0.042%, N=3,051) | `bear_normal_vol` (-1.204%, N=4,642) |
| `strategy_lab:annual_high_proximity` | +2.004% | +1.215% | +0.789% | +0.819% | 90 | 76 | 3 | `bull_normal_vol` (+2.827%, N=2,681) | `bull_high_vol` (-0.281%, N=1,865) |
| `strategy_lab:market_view` | +0.064% | -0.319% | +0.383% | +0.184% | 3,506 | 5,995 | 26,448 | `bear_normal_vol` (-0.109%, N=510,728) | `bull_high_vol` (-0.425%, N=381,113) |
| `rising_storm` | -8.370% | -9.138% | +0.768% | -0.090% | 1 | 7 | 0 | `range_normal_vol` (-1.540%, N=68) | `bear_high_vol` (-18.516%, N=125) |
| `triple_confirmation` | -6.204% | -6.977% | +0.773% | -0.034% | 0 | 2 | 0 | `range_normal_vol` (-2.303%, N=15) | `bear_high_vol` (-12.782%, N=10) |
| `seven_factors` | -6.080% | -6.852% | +0.772% | +0.401% | 3 | 30 | 0 | `range_normal_vol` (-1.586%, N=555) | `bear_high_vol` (-15.546%, N=567) |
| `generate_signal` | -4.839% | -5.561% | +0.722% | +0.278% | 5 | 35 | 0 | `range_normal_vol` (-1.746%, N=685) | `bear_high_vol` (-12.626%, N=751) |
| `pattern_rankings` | -0.069% | -0.461% | +0.392% | -0.208% | 1 | 0 | 3 | `range_normal_vol` (+0.021%, N=80) | `bear_high_vol` (-1.136%, N=40) |
| `swing_main` | +0.258% | -0.527% | +0.785% | -0.022% | 2 | 0 | 0 | `bear_normal_vol` (+2.075%, N=17) | `bear_high_vol` (-1.311%, N=143) |
| `key_branch` | -3.496% | -4.274% | +0.778% | +0.179% | 0 | 1 | 0 | `range_high_vol` (-1.446%, N=160) | `bear_high_vol` (-10.514%, N=160) |
| `entry_signal` | +0.723% | -0.063% | +0.786% | +0.322% | 2 | 6 | 15 | `range_normal_vol` (+0.182%, N=3,069) | `bull_normal_vol` (-0.724%, N=1,602) |
| `valuation_engine` | +0.214% | -0.572% | +0.786% | +0.580% | 1 | 1 | 2 | `bear_high_vol` (-0.505%, N=867) | `range_normal_vol` (-0.678%, N=414) |
| `etf_recommendations` | — | — | — | +1.255% | 0 | 0 | 0 | `range_high_vol` (-0.593%, N=21) | `range_high_vol` (-0.593%, N=21) |

**摩擦與盤勢依賴歸因統計**：在所有多方策略中，T+5 出現「毛報酬為正但扣完台股交易成本後淨報酬 ≤ 0」者共 **7** 個，T+20 則有 **0** 個。對於未過關策略，問題主要分屬四類：(A) 進場訊號於扣費前即無正期望值（毛報酬 ≤ 0）；(B) 毛邊際微薄而被 `0.785%` 往返摩擦吞噬；(C) T+1 開盤跳空提前消化預期漲幅（共 **7** 個多方策略 C2C 為正但 O2C 毛報酬轉負）；(D) 高度依賴特定多頭低波動盤勢，於空頭或高波動區間顯著回撤（見上表各策略最佳／最差 `by_regime` 實測值）。

### 3.3 短視窗籌碼／分點／估值／ETF 策略診斷

<!-- table:T3.3 source:summary.json#strategies[screeners] -->
| 策略 ID | 狀態 | 評測日數 / 總視窗日數 | 步長 (stride) | 訊號數 | 代理佔比% | T+5 淨報酬% | RankIC | 主要 PIT 註記 (pit_caveats) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `rising_storm` | `ready` | 9 / 120 | 15 | 356 | 2.45% | -9.138% | +0.3106 | `institutional_proxy_used_for_main_force`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_15d_applied_for_compute_budget` |
| `high_risk` | `ready` | 8 / 34 | 5 | 43 | 32.56% | +3.739% | +0.1803 | `avoidance_metric_zero_short_costs`, `institutional_proxy_used_for_main_force`, `tdcc_snapshot_sparsity`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_5d_applied_for_compute_budget` |
| `triple_confirmation` | `ready` | 8 / 119 | 15 | 48 | 0.00% | -6.977% | +0.4082 | `undated_stock_theme_cache`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_15d_applied_for_compute_budget` |
| `seven_factors` | `ready` | 9 / 120 | 15 | 2,037 | 0.00% | -6.852% | +0.0221 | `partial_factor_coverage_missing_branch_or_institutional`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_15d_applied_for_compute_budget` |
| `generate_signal` | `ready` | 9 / 120 | 15 | 2,867 | 0.00% | -5.561% | +0.0580 | `liquid_universe_min_volume_1000_applied_matching_seven_factors`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_15d_applied_for_compute_budget` |
| `pattern_rankings` | `ready` | 6 / 2,404 | 408 | 199 | 0.00% | -0.461% | +0.0333 | `bearish_patterns_scored_as_zero_cost_avoidance`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_408d_applied_for_compute_budget` |
| `next_day_pressure` | `ready` | 11 / 120 | 12 | 357 | 69.60% | -0.221% | -0.1294 | `avoidance_metric_zero_short_costs`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_12d_applied_for_compute_budget` |
| `swing_main` | `ready` | 11 / 120 | 12 | 381 | 0.00% | -0.527% | +0.0950 | `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_12d_applied_for_compute_budget` |
| `key_branch` | `ready` | 8 / 118 | 15 | 560 | 0.00% | -4.274% | +0.0666 | `branch_nature_cache_disabled_strict_pit_daily_chip_classification`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_15d_applied_for_compute_budget` |
| `entry_signal` | `ready` | 8 / 2,442 | 306 | 10,598 | 0.00% | -0.063% | +0.0092 | `strategy_decisions_omitted_base_setup_score_only`, `undated_stock_theme_cache`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_306d_applied_for_compute_budget` |
| `valuation_engine` | `ready` | 9 / 908 | 114 | 1,910 | 0.00% | -0.572% | +0.0292 | `undated_stock_theme_cache`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_114d_applied_for_compute_budget` |
| `etf_recommendations` | `insufficient` | 9 / 23 | 3 | 21 | 0.00% | — | -0.3257 | `conservative_equity_sell_tax_0.30pct_applied_actual_tw_etf_tax_0.10pct`, `adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals`, `deterministic_stride_3d_applied_for_compute_budget` |

在 12 個非 Strategy Lab 選股器中，共有 **12** 個實際評測交易日低於 `250` 日門檻（見 §5.3 深度警示）。對於這些短視窗籌碼、分點、估值或 ETF 策略，任何單期正或負報酬皆須嚴格區分「統計檢定力不足（無法推論跨週期有效性）」與「短區間內呈現擁擠追高反轉」，不可將短期樣本外推為長期結論。

---

## 4. 除權息與分割敏感度審計

### 4.1 除權息隔夜跳空與 35% 斷層隔離盲區量化

<!-- table:T4.1 source:summary.json#ex_dividend_sensitivity.ex_dividend_gap_summary -->
| 審計指標 (metric) | 數值 |
| --- | --- |
| `matched_rows` | 4,312,576 |
| `matched_stocks` | 2,000 |
| `dividend_events` | 13,926 |
| `split_events` | 1,712 |
| `evaluated_dividend_events` | 13,923 |
| `quarantined_by_35pct_count` | 1 |
| `unquarantined_dividend_events` | 13,922 |
| `severe_unquarantined_gaps_ge_5pct` | 2,901 |
| `avg_raw_overnight_gap_pct` | -2.719% |
| `median_raw_overnight_gap_pct` | -2.567% |
| `worst_raw_overnight_gap_pct` | -40.710% |
| `avg_adjusted_overnight_gap_pct` | +1.060% |
| `avg_gap_distortion_pct` | +3.779% |

現行 `strategy_lab.py` 採用未還原 OHLC 價格並以單日漲跌幅絕對值 `> 35.0%` 作為資料斷層隔離（`RESEARCH_MAX_ABS_RAW_RETURN_PCT`）。然而台股高殖利率現金股利多落在 3%–12% 之間，實測 **13,923** 次除息事件中僅 **1** 次觸發 35% 隔離，高達 **13,922** 次（**99.99%**）完全未被隔離，其中 **2,901** 次單日除息缺口達 `-5%` 以上。這導致未還原回測將現金股利誤判為股價暴跌，平均造成 **+3.779%** 的隔夜缺口失真。

### 4.2 固定訊號下「未還原 vs 還原權息」各家族績效與幽靈停損對照

<!-- table:T4.2 source:summary.json#ex_dividend_sensitivity.by_family -->
| 策略家族 ID | 基準變體 | 配對交易數 | 跨除息交易數 | 未還原淨報酬% | 還原後淨報酬% | 報酬差值% | 未還原勝率% | 還原後勝率% | 未還原停損率% | 還原停損率% | 停損率差值% | 幽靈停損筆數 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | `breakout_base` | 37,418 | 1,462 | -0.940% | -0.848% | +0.092% | 38.50% | 39.09% | 51.15% | 50.22% | -0.93% | 350 |
| `strategy_lab:boll_squeeze` | `boll_squeeze_base` | 1,533 | 43 | -1.852% | -1.816% | +0.036% | 28.83% | 29.03% | 60.14% | 59.75% | -0.39% | 6 |
| `strategy_lab:ma20_pullback` | `ma20_pullback_base` | 41,987 | 1,709 | -0.805% | -0.711% | +0.094% | 39.10% | 39.80% | 42.30% | 41.32% | -0.98% | 394 |
| `strategy_lab:floor_reversal` | `floor_reversal_base` | 14,411 | 148 | -1.134% | -1.096% | +0.038% | 40.99% | 41.29% | 32.15% | 31.84% | -0.31% | 41 |
| `strategy_lab:distribution_warning` | `distribution_warning_base` | 22,663 | 292 | +0.161% | +0.131% | -0.030% | 57.73% | 57.88% | 0.00% | 0.00% | 0.00% | 0 |
| `strategy_lab:persistent_momentum` | `persistent_momentum_base` | 16,407 | 1,385 | -0.562% | -0.423% | +0.139% | 47.34% | 48.03% | 67.51% | 66.79% | -0.72% | 137 |
| `strategy_lab:signed_volume_continuation` | `signed_volume_base` | 39,163 | 2,972 | -0.726% | -0.609% | +0.117% | 43.34% | 43.94% | 64.33% | 63.52% | -0.81% | 347 |
| `strategy_lab:trend_filtered_reversion` | `trend_filtered_reversion_base` | 34,334 | 1,260 | -0.660% | -0.573% | +0.088% | 38.40% | 38.90% | 34.85% | 34.28% | -0.58% | 186 |
| `strategy_lab:annual_high_proximity` | `annual_high_proximity_base` | 15,130 | 1,471 | +0.834% | +1.126% | +0.292% | 41.51% | 42.67% | 30.85% | 29.88% | -0.97% | 146 |
| `SUMMARY` | — | 223,046 | 10,742 | — | — | +0.096% | — | — | — | — | -0.63% | 1,607 |

在固定同一批進場訊號、僅切換「未還原 OHLC」與「還原權息總報酬序列」進行動態出場重播後，9 個 Strategy Lab 基準變體累計發生 **1,607** 筆因除息缺口觸發之**幽靈停損（phantom stop-outs）**，跨家族平均報酬被未還原價格低估 **+0.096%**，停損率平均變化 **-0.63%**。下表同步揭露大盤等權重基準於未還原 vs 還原權息下之各持有期報酬差異：

<!-- table:T4.2b source:summary.json#ex_dividend_sensitivity.regression_adjusted_comparison.benchmark_raw_vs_adjusted -->
| 持有期 | 大盤未還原平均報酬% | 大盤還原後平均報酬% | 還原差值 (還原−未還原)% |
| --- | --- | --- | --- |
| `1d` | -0.245% | -0.244% | +0.001% |
| `3d` | -0.143% | -0.115% | +0.028% |
| `5d` | -0.028% | +0.027% | +0.055% |
| `10d` | +0.267% | +0.386% | +0.119% |
| `20d` | +0.859% | +1.100% | +0.241% |

### 4.3 具體個股除息實例（全市場前 5 大除息缺口＋`2603` 長榮歷年實例）

<!-- table:T4.3a source:summary.json#ex_dividend_sensitivity.ex_dividend_gap_summary.notable_examples -->
| 股票代號 | 除息日 | 每股現金股利 (元) | 未還原隔夜跳空% | 還原後隔夜跳空% | 未還原收對收% | 是否觸發 35% 隔離 |
| --- | --- | --- | --- | --- | --- | --- |
| `2603` | 2023-06-30 | 70.0000 | -40.710% | +8.118% | -39.677% | YES |
| `4420` | 2024-03-28 | 20.0000 | -32.107% | -5.325% | -29.844% | NO |
| `3373` | 2021-08-18 | 9.0909 | -25.643% | -12.389% | -25.416% | NO |
| `6204` | 2023-08-24 | 16.5700 | -24.823% | -1.724% | -22.695% | NO |
| `6158` | 2019-07-23 | 8.4000 | -24.390% | -15.761% | -25.976% | NO |

以航運指標股 `2603`（長榮）為具體案例驗證：於 `2026-06-17` 除息日發放現金股利 **16.0000 元**（前交易日 `2026-06-16` 收盤 `220.50` → 除息日開盤 `198.00`、收盤 `194.00`），未還原隔夜跳空為 **-10.204%**、未還原收對收為 **-12.018%**（觸發 35% 隔離：`NO`），但還原權息後實際隔夜跳空僅為 **-3.178%**、還原收對收為 **-5.134%**，單日缺口失真達 **+7.026%**。下表完整列出 `2603` 歷年有效交易日之除權息事件（註：2022-09-07 現金減資屬 2022-09-07～2022-09-16 零量停牌區間已於 K 線過濾，且 Yahoo 原始價已預先還原分割）：

<!-- table:T4.3b source:summary.json#ex_dividend_sensitivity.stock_2603_verification.historical_events -->
| 除息／事件日 | 前交易日 | 前日未還原收盤 | 事件日開盤 | 事件日收盤 | 現金股利 (元) | 分割比率 | 未還原隔夜跳空% | 還原後隔夜跳空% | 未還原收對收% | 還原後收對收% | 缺口失真% | 觸發 35% 隔離 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `2026-06-17` | 2026-06-16 | 220.50 | 198.00 | 194.00 | 16.0000 | 1.0000 | -10.204% | -3.178% | -12.018% | -5.134% | +7.026% | NO |
| `2025-06-19` | 2025-06-18 | 246.50 | 214.50 | 212.50 | 32.5000 | 1.0000 | -12.982% | +0.234% | -13.793% | -0.701% | +13.215% | NO |
| `2024-06-27` | 2024-06-26 | 200.00 | 190.50 | 194.50 | 9.9650 | 1.0000 | -4.750% | +0.245% | -2.750% | +2.350% | +4.995% | NO |
| `2023-06-30` | 2023-06-29 | 155.00 | 91.90 | 93.50 | 70.0000 | 1.0000 | -40.710% | +8.118% | -39.677% | +10.000% | +48.827% | YES |
| `2022-06-29` | 2022-06-28 | 271.25 | 233.75 | 222.50 | 45.0000 | 1.0000 | -13.825% | +3.315% | -17.972% | -1.657% | +17.140% | NO |
| `2021-08-18` | 2021-08-16 | 326.25 | 310.00 | 340.00 | 6.2165 | 1.0000 | -4.981% | -3.135% | +4.215% | +6.239% | +1.846% | NO |
| `2018-08-29` | 2018-08-28 | 31.93 | 31.55 | 32.17 | 0.4949 | 1.0500 | -1.199% | +0.356% | +0.738% | +2.324% | +1.555% | NO |

---

## 5. 巢狀 Walk-Forward 參數微調前後（Before vs After OOS）實證

### 5.1 Strategy Lab 全部 9 家族參數微調前後對照（嚴格保護不可變 `_base`）

<!-- table:T5.1 source:summary.json#before_after -->
| 策略家族 ID | 不可變基準 | 網格數 | 基準 N | 基準淨報酬% | 微調 N | 微調淨報酬% | 淨報酬 Delta% | 微調 Alpha% | 微調 PF | 微調 t 值 | 微調 MDD% | 微調 Sharpe | 壓力 | 正報酬年數 | L1 高原穩定度 | FDR q | DSR | 決策 | 原因碼 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | `breakout_base` | 18 | 34,382 | -0.849% | 20,313 | +0.875% | +1.724% | -0.163% | 1.141 | +2.645 | -33.237% | +0.966 | PASS | 6/9 | 2/3 (OK) | 0.339982 | 0.0000 | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `strategy_lab:boll_squeeze` | `boll_squeeze_base` | 12 | 1,282 | -1.830% | 4,515 | +0.407% | +2.237% | -0.444% | 1.091 | +1.102 | -23.652% | +0.506 | PASS | 6/9 | 1/3 (NO) | 1.000000 | 0.0000 | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold`, `unstable_parameter_plateau` |
| `strategy_lab:ma20_pullback` | `ma20_pullback_base` | 18 | 38,554 | -0.718% | 15,182 | +1.006% | +1.724% | -0.660% | 1.175 | +2.388 | -34.697% | +0.940 | PASS | 6/9 | 1/4 (NO) | 0.496250 | 0.0000 | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold`, `unstable_parameter_plateau` |
| `strategy_lab:floor_reversal` | `floor_reversal_base` | 18 | 13,675 | -1.116% | 11,522 | +0.612% | +1.728% | -2.630% | 1.119 | +0.635 | -49.118% | +0.238 | PASS | 7/9 | 1/3 (NO) | 1.000000 | 0.0000 | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold`, `unstable_parameter_plateau` |
| `strategy_lab:distribution_warning` | `distribution_warning_base` | 12 | 21,127 | +0.137% | 21,771 | +0.301% | +0.164% | +0.137% | 1.107 | +2.678 | -47.503% | +0.919 | — | 6/9 | 2/3 (OK) | 0.339982 | 0.0000 | `retain_baseline` | `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `strategy_lab:persistent_momentum` | `persistent_momentum_base` | 18 | 15,503 | -0.478% | 8,519 | +1.904% | +2.382% | +0.202% | 1.229 | +3.224 | -31.614% | +1.280 | PASS | 7/9 | 3/3 (OK) | 0.074457 | 0.0000 | `retain_baseline` | `deflated_sharpe_below_threshold` |
| `strategy_lab:signed_volume_continuation` | `signed_volume_base` | 18 | 36,257 | -0.597% | 22,158 | +1.594% | +2.191% | -0.147% | 1.221 | +3.422 | -32.368% | +1.253 | PASS | 6/9 | 2/3 (OK) | 0.045815 | 0.0000 | `retain_baseline` | `benchmark_alpha_not_positive`, `deflated_sharpe_below_threshold` |
| `strategy_lab:trend_filtered_reversion` | `trend_filtered_reversion_base` | 12 | 32,789 | -0.605% | 17,003 | +0.484% | +1.089% | -1.031% | 1.075 | +1.059 | -42.887% | +0.383 | PASS | 6/9 | 2/3 (OK) | 1.000000 | 0.0000 | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `strategy_lab:annual_high_proximity` | `annual_high_proximity_base` | 18 | 13,993 | +1.216% | 9,718 | +2.536% | +1.320% | +0.603% | 1.371 | +4.964 | -25.398% | +1.997 | PASS | 6/8 | 3/3 (OK) | 0.000110 | 0.0000 | `retain_baseline` | `deflated_sharpe_below_threshold` |

<!-- table:T5.2 source:summary.json#before_after[*].calibrated_params -->
| 策略家族 ID | 最新折獲選組態 | 眾數組態 | 跨年一致率% | 主持有期 | 出場政策 | 停損% / 停利% | 濾網層級 (filter_tier) | 決策 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | `breakout_h30_emerg_20_base` | `breakout_h30_emerg_20_base` | 77.8% | 30d | `time_or_emergency_stop` | 20.0% / — | `base` | `retain_baseline` |
| `strategy_lab:boll_squeeze` | `boll_squeeze_h30_emerg_18_squeeze_lt12_vol` | `boll_squeeze_h30_emerg_18_squeeze_lt12_vol` | 88.9% | 30d | `time_or_emergency_stop` | 18.0% / — | `squeeze_lt12_vol` | `retain_baseline` |
| `strategy_lab:ma20_pullback` | `ma20_pullback_h30_emerg_12_long_trend_sv` | `ma20_pullback_h30_emerg_18_long_trend_sv` | 55.6% | 30d | `time_or_emergency_stop` | 12.0% / — | `long_trend_sv` | `retain_baseline` |
| `strategy_lab:floor_reversal` | `floor_reversal_h30_emerg_18_base` | `floor_reversal_h30_emerg_18_base` | 100.0% | 30d | `time_or_emergency_stop` | 18.0% / — | `base` | `retain_baseline` |
| `strategy_lab:distribution_warning` | `distribution_warning_h3_all_liq_base` | `distribution_warning_h3_all_liq_base` | 66.7% | 3d | `avoidance_horizon` | 0.0% / — | `base` | `retain_baseline` |
| `strategy_lab:persistent_momentum` | `persistent_momentum_h40_emerg_22_base` | `persistent_momentum_h40_emerg_22_regime_top15` | 66.7% | 40d | `time_or_emergency_stop` | 22.0% / — | `base` | `retain_baseline` |
| `strategy_lab:signed_volume_continuation` | `signed_volume_h40_emerg_22_base` | `signed_volume_h40_emerg_22_base` | 77.8% | 40d | `time_or_emergency_stop` | 22.0% / — | `base` | `retain_baseline` |
| `strategy_lab:trend_filtered_reversion` | `trend_reversion_h30_emerg_14_dip_3_10` | `trend_reversion_h30_emerg_14_dip_3_10` | 44.4% | 30d | `time_or_emergency_stop` | 14.0% / — | `dip_3_10` | `retain_baseline` |
| `strategy_lab:annual_high_proximity` | `annual_high_h40_emerg_18_prox_95` | `annual_high_h40_emerg_18_prox_95` | 50.0% | 40d | `time_or_emergency_stop` | 18.0% / — | `prox_95` | `retain_baseline` |

本輪 9 個既有 Strategy Lab 家族中**無任何參數微調組態同時通過全數防過擬合與高原穩定度門檻**，建議全數維持既有 `_base` 或現行基準版本（詳細失敗原因碼見 `T5.1` 與 `T7.2`）。值得注意的是，以下 **2** 個家族已通過正向淨報酬、PF > 1、大盤超額 Alpha、壓力測試、跨年一致、BH-FDR 與 L1 高原穩定度，僅因全域異質試驗池（M=289）下跨試驗 Sharpe 變異度極寬而未達 DSR ≥ 0.50：`strategy_lab:persistent_momentum`（基準 -0.478% → 微調 +1.904%，Alpha +0.202%，PF 1.229，t=+3.224，FDR q=0.074457，高原 3/3 (OK)）；`strategy_lab:annual_high_proximity`（基準 +1.216% → 微調 +2.536%，Alpha +0.603%，PF 1.371，t=+4.964，FDR q=0.000110，高原 3/3 (OK)），依嚴格紀律本輪仍維持原基準，列為後續獨立追蹤研究標的。

### 5.2 `market_view` 五因子權重補正實證（補齊 `industry_relative_strength` 等因子）

<!-- table:T5.3a source:summary.json#market_view_calibration.factor_diagnostics -->
| 因子名稱 | 覆蓋率% | IC 日數 | Spearman RankIC | IC-IR | Q5−Q1 價差% | 方向勝率% | 備註 (同業覆蓋/大盤回退) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `trend` | 98.78% | 2,175 | -0.0400 | -0.2783 | +0.209% | 47.43% | — |
| `industry_relative_strength` | 98.72% | 2,175 | -0.0374 | -0.3191 | +0.116% | 48.85% | 同業覆蓋 95.25% / 大盤回退 4.75% |
| `signed_volume` | 99.42% | 2,175 | -0.0337 | -0.3356 | +0.097% | 47.30% | — |
| `annual_high_proximity` | 86.34% | 2,175 | +0.0314 | +0.2037 | +0.596% | 50.86% | — |
| `volatility` | 99.03% | 2,175 | +0.0824 | +0.3914 | +0.154% | 52.85% | — |

<!-- table:T5.3b source:summary.json#market_view_calibration -->
| 組別 | 持有期 | IC 日數 | Pearson IC | Spearman RankIC | IC-IR | Q5−Q1 價差% | 方向勝率% | 正報酬年數 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `baseline` | `5d` (主期) | 2,175 | +0.0048 | -0.0407 | -0.2969 | +0.201% | 47.32% | 0/9 |
| `baseline` | `1d` | 2,179 | -0.0200 | -0.0467 | -0.3384 | -0.124% | 44.61% | — |
| `baseline` | `5d` | 2,175 | +0.0048 | -0.0407 | -0.2969 | +0.201% | 47.32% | — |
| `baseline` | `10d` | 2,170 | +0.0173 | -0.0343 | -0.2584 | +0.642% | 47.60% | — |
| `baseline` | `20d` | 2,160 | +0.0228 | -0.0326 | -0.2507 | +1.178% | 47.32% | — |
| `calibrated` | `5d` (主期) | 2,175 | +0.0295 | +0.0830 | +0.3896 | +0.444% | 52.86% | 9/9 |
| `calibrated` | `1d` | 2,179 | +0.0433 | +0.0935 | +0.4657 | +0.301% | 51.60% | — |
| `calibrated` | `5d` | 2,175 | +0.0295 | +0.0830 | +0.3896 | +0.444% | 52.86% | — |
| `calibrated` | `10d` | 2,170 | +0.0281 | +0.0859 | +0.4118 | +0.602% | 52.78% | — |
| `calibrated` | `20d` | 2,160 | +0.0286 | +0.0925 | +0.4419 | +0.720% | 52.92% | — |

- **基準權重**：`trend`=0.70, `industry_relative_strength`=0.00, `signed_volume`=0.30, `annual_high_proximity`=0.00, `volatility`=0.00
- **最新折微調獲選權重**：`trend`=0.00, `industry_relative_strength`=0.00, `signed_volume`=0.00, `annual_high_proximity`=0.30, `volatility`=0.70
- **全域多重檢定**：試驗數 `25`、IC t 值 `+18.170`、雙尾 p 值 `0.000000`、BH-FDR q 值 `0.000000`、DSR `1.0000`、Bonferroni t `PASS`、決策 `promote`（原因碼：—）。

`strategy_lab:market_view` 五因子權重補正**通過升級門檻 (`promote`)**：OOS 5d Spearman RankIC 由基準 -0.0407 提升至 +0.0830（Delta +0.1237），IC-IR 由 -0.2969 提升至 +0.3896，Q5−Q1 價差由 +0.201% 變為 +0.444%，FDR q=0.000000、DSR=1.0000。

### 5.3 非 Strategy Lab 12 個選股器參數微調與 `<250` 交易日深度閘門

<!-- table:T5.4 source:summary.json#screener_calibration -->
| 選股器 ID | 評測模式 | 評測日 / 總視窗 (步長) | 深度警示 | 試驗數 | 基準 N | 基準淨報酬% | 微調 N | 微調淨報酬% | Delta% | 微調 Alpha% | 微調 PF | 微調 t 值 | 壓力 | 高原穩定度 | FDR q | DSR | 決策 | 原因碼 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `rising_storm` | `split_sample` | 9 / 120 (s=15) | YES (<250d) | 6 | 277 | -10.755% | 116 | -8.024% | +2.731% | +2.722% | 0.130 | -1.692 | FAIL | 0/2 (NO) | 1.000000 | 0.0000 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `high_risk` | `split_sample` | 8 / 34 (s=5) | YES (<250d) | 6 | 14 | -5.544% | 16 | -4.554% | +0.990% | -3.175% | 0.291 | -1.044 | — | 0/2 (NO) | 1.000000 | 0.0000 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_sample_insufficient`, `oos_exit_days_insufficient` |
| `triple_confirmation` | `split_sample` | 8 / 119 (s=15) | YES (<250d) | 6 | 18 | -15.799% | 32 | -17.515% | -1.716% | -5.903% | 0.042 | -2.554 | FAIL | 0/2 (NO) | 1.000000 | 0.0000 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `seven_factors` | `split_sample` | 9 / 120 (s=15) | YES (<250d) | 6 | 1,083 | -9.047% | 67 | -8.019% | +1.028% | +1.998% | 0.122 | -2.195 | FAIL | 0/2 (NO) | 1.000000 | 0.0000 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `generate_signal` | `split_sample` | 9 / 120 (s=15) | YES (<250d) | 6 | 1,407 | -7.607% | 197 | +5.054% | +12.661% | +1.395% | 2.412 | +1.109 | PASS | 1/2 (OK) | 1.000000 | 0.0173 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `pattern_rankings` | `split_sample` | 6 / 2,404 (s=408) | YES (<250d) | 6 | 79 | -0.254% | 79 | -0.157% | +0.097% | -0.123% | 0.912 | -0.298 | FAIL | 0/3 (NO) | 1.000000 | 0.0007 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `next_day_pressure` | `split_sample` | 11 / 120 (s=12) | YES (<250d) | 6 | 167 | -1.487% | 138 | -1.506% | -0.019% | -0.980% | 0.409 | -2.082 | — | 0/2 (NO) | 1.000000 | 0.0000 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `swing_main` | `split_sample` | 11 / 120 (s=12) | YES (<250d) | 6 | 195 | -0.924% | 79 | -0.804% | +0.120% | +2.030% | 0.769 | -0.289 | FAIL | 0/2 (NO) | 1.000000 | 0.0004 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `key_branch` | `split_sample` | 8 / 118 (s=15) | YES (<250d) | 6 | 599 | -7.294% | 599 | -7.294% | 0.000% | +3.851% | 0.067 | -1.889 | FAIL | 0/3 (NO) | 1.000000 | 0.0000 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `entry_signal` | `split_sample` | 8 / 2,442 (s=306) | YES (<250d) | 6 | 4,621 | +0.864% | 4,621 | +0.864% | 0.000% | -1.387% | 1.459 | +0.959 | PASS | 2/2 (OK) | 1.000000 | 0.0018 | `diagnostic_only` | `sample_depth_below_250_trading_days` |
| `valuation_engine` | `split_sample` | 9 / 908 (s=114) | YES (<250d) | 6 | 1,908 | +0.858% | 1,908 | +0.858% | 0.000% | -2.065% | 1.290 | +1.794 | PASS | 2/2 (OK) | 1.000000 | 0.0000 | `diagnostic_only` | `sample_depth_below_250_trading_days` |
| `etf_recommendations` | `split_sample` | 9 / 23 (s=3) | YES (<250d) | 6 | 0 | — | 0 | — | — | — | — | — | FAIL | 0/2 (NO) | 1.000000 | 0.0000 | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_sample_insufficient`, `oos_exit_days_insufficient` |

本系統嚴格執行 `MIN_SCREENER_PROMOTION_DAYS = 250` 交易日升級防線：凡實際評測日數 `< 250` 日者一律標記 `YES (<250d)` 並強制鎖定 `promotion_decision = diagnostic_only`（原因碼含 `sample_depth_below_250_trading_days`）。本輪共 **12** 個選股器觸發此深度警示，獲評 `promote` 者共 **0** 個。短視窗參數敏感度僅供診斷觀察，**嚴禁據此直接改動線上選股門檻**。

---

## 6. 候選新策略探索實證（6 個台灣市場經濟動機候選策略）

### 6.1 預宣告候選策略經濟假說與參數網格定義

<!-- table:T6.1 source:summary.json#candidate_strategies -->
| 候選策略 ID | 中文名稱 | 對照基準家族 | 方向 | 出場政策 | 網格數 | 最新獲選組態 | 台灣市場經濟動機與規則摘要 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `low_vol_52w_leader` | 低波動年度高點領漲 | `annual_high_proximity` | `long` | `time_or_emergency_stop` | 8 | `low_vol_52w_leader_p94_v65_h30` | 52 週高點接近度結合低波動過濾（20 日年化波動低分位＋均線多頭），抑制台股高檔追漲雜訊並採時間出場＋災難停損。 |
| `industry_rs_trend_leader` | 產業相對強弱趨勢領漲 | `signed_volume_continuation` | `long` | `time_or_emergency_stop` | 8 | `industry_rs_trend_leader_rs80_sv20_h20` | 台股類股輪動效應：同業點時相對強弱（PIT Industry RS）前段班搭配價量動能與多頭排列，捕捉主流族群延續行情。 |
| `vcp_liquidity_breakout` | 波動收斂流動性突破 (VCP) | `boll_squeeze` | `long` | `time_or_emergency_stop` | 8 | `vcp_liquidity_breakout_atr85_vr120_h20` | 波動收斂型態（Volatility Contraction Pattern）＋量能放大流動性門檻，解決傳統布林窄帶假突破與低量滑價問題。 |
| `trend_pullback_vol_dryup_hold20` | 長多量縮拉回趨勢持有 | `ma20_pullback` | `long` | `time_or_emergency_stop` | 8 | `trend_pullback_vol_dryup_hold20_g35_vd95_h30` | 長期多頭趨勢中量縮拉回月線（MA20）支撐，改用 20 日時間持有＋災難停損，避免 `bracket_trailing` 提前洗盤出局。 |
| `multi_horizon_momentum_quality` | 多週期高品質動能 | `persistent_momentum` | `long` | `time_or_emergency_stop` | 8 | `multi_horizon_momentum_quality_m85_dv55_h30` | 結合中短期多週期報酬持續性與正報酬日比率（勝率品質濾網），過濾單日暴漲型虛假動能，保留平滑趨勢股。 |
| `overextended_volume_climax_avoid` | 高檔爆量上影警示 (避險) | `distribution_warning` | `avoid` | `avoidance_horizon` | 8 | `overextended_volume_climax_avoid_r10_vc18_h5` | 高檔乖離過大伴隨爆量長上影出貨特徵之避險警示（零放空成本避跌效益評估），補充 `distribution_warning` 的極端高檔風險過濾。 |

### 6.2 嚴格 Walk-Forward OOS 實證與對照基準家族比較

<!-- table:T6.2 source:summary.json#candidate_strategies -->
| 候選策略 ID | 狀態 | OOS N | 不同檔數 | 勝率% (95% CI) | 淨報酬% | 對照基準淨報酬% | 超額基準 Delta% | 大盤 Alpha% | PF | Petersen t 值 | MDD% | 年化 Sharpe | 年化 Sortino | 壓力後淨報酬% | 壓力 | 正報酬年數 | 高原穩定度 | FDR q | DSR | Bonf. t | 決策 | 原因碼 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `low_vol_52w_leader` | `ready` | 3,813 | 779 | 49.65% [48.06%, 51.23%] | +1.668% | +1.216% | +0.452% | +0.533% | 1.400 | +3.819 | -20.578% | +1.690 | +2.262 | +1.468% | PASS | 7/8 | 3/3 (OK) | 0.013476 | 0.0000 | PASS | `retain_baseline` | `deflated_sharpe_below_threshold` |
| `industry_rs_trend_leader` | `ready` | 20,276 | 1,620 | 41.18% [40.51%, 41.86%] | +0.267% | -0.597% | +0.864% | -0.417% | 1.049 | +1.087 | -30.762% | +0.413 | +0.568 | +0.067% | PASS | 6/9 | 2/3 (OK) | 1.000000 | 0.0000 | FAIL | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `vcp_liquidity_breakout` | `ready` | 1,571 | 666 | 46.53% [44.08%, 49.00%] | +0.820% | -1.830% | +2.650% | -0.159% | 1.180 | +1.843 | -19.380% | +1.086 | +1.832 | +0.620% | PASS | 5/9 | 3/3 (OK) | 1.000000 | 0.0000 | FAIL | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `trend_pullback_vol_dryup_hold20` | `ready` | 14,235 | 1,495 | 42.57% [41.76%, 43.39%] | +0.920% | -0.718% | +1.638% | -0.350% | 1.157 | +2.385 | -32.528% | +0.869 | +1.068 | +0.720% | PASS | 7/9 | 2/3 (OK) | 0.496250 | 0.0000 | FAIL | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `multi_horizon_momentum_quality` | `ready` | 5,071 | 1,256 | 43.46% [42.10%, 44.83%] | +1.106% | -0.478% | +1.584% | -0.043% | 1.182 | +2.591 | -30.317% | +0.999 | +1.374 | +0.906% | PASS | 6/9 | 2/3 (OK) | 0.348543 | 0.0000 | FAIL | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `overextended_volume_climax_avoid` | `ready` | 13,966 | 1,511 | 57.74% [56.92%, 58.56%] | +0.218% | +0.137% | +0.081% | +0.101% | 1.063 | +1.345 | -45.723% | +0.476 | +0.730 | — | — | 5/9 | 2/3 (OK) | 1.000000 | 0.0000 | FAIL | `retain_baseline` | `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |

### 6.3 候選策略成敗關鍵歸因

本輪 6 個預宣告台灣市場候選策略中**無任何策略同時通過全數嚴格升級門檻**，各候選策略於 OOS、超額報酬、多重檢定或高原穩定度之具體落差詳列於 `T6.2`。其中具顯著經濟邊際、僅受全域 DSR 門檻擋下之候選策略共 **1** 個：`low_vol_52w_leader`（低波動年度高點領漲：OOS N=3,813，淨報酬 +1.668%，大盤 Alpha +0.533%，PF 1.400，t=+3.819，正報酬年數 7/8，FDR q=0.013476，高原 3/3 (OK)）。嚴格遵循證據紀律，本輪仍評定 `retain_baseline` 而未強行升版。

---

## 7. 防過擬合多重檢定審計與誠實研究限制

### 7.1 全域多重檢定控制參數與方法

<!-- table:T7.1 source:summary.json#multiple_testing -->
| 多重檢定控制項 | 實測值 |
| --- | --- |
| `total_trials` (全域總試驗數 M) | 289 |
| `trial_breakdown.strategy_lab_families` | 144 |
| `trial_breakdown.market_view` | 25 |
| `trial_breakdown.screeners` | 72 |
| `trial_breakdown.candidates` | 48 |
| `fdr_alpha` (Benjamini-Hochberg 門檻) | 0.10 |
| `bonferroni_alpha` (雙尾顯著水準) | 0.05 |
| `bonferroni_t_threshold` | 3.7555 |
| `dsr_min_prob` (Deflated Sharpe 門檻) | 0.50 |
| `method` | `benjamini_hochberg_fdr_positive_edge + deflated_sharpe_ratio_bailey_lopez_de_prado_2014 + bonferroni_t_threshold + l1_plateau_stability` |

本引擎將全部 4 大面向的結構化網格試驗彙整為單一全域多重檢定池（**M = 289**），避免個別策略分開挑選造成資料探勘偏誤。依 `backend/services/strategy_optimizer.py` 實作，升級（`promote`）必備門檻依交易網格面與橫截面排序面分別定義如下：
- **交易網格面（Strategy Lab 9 家族、12 個選股器、6 個候選策略）升級（`promote`）必備門檻**：(1) 嚴格 OOS 樣本與檢定力下限（`sample_count >= 30`、`exit_day_count >= 20`、`years_tested >= 2`，且非 Strategy Lab 選股器須額外滿足 `evaluated_trading_days >= 250`，不足者鎖定 `diagnostic_only`）；(2) 嚴格 OOS 淨報酬 > 0、PF > 1、通過 `+0.20%` 成本壓力測試（僅非避險多單）、相對大盤超額 Alpha > 0、**跨年正報酬年數比例 ≥ 50%（且實測年數 ≥ 2）**；(3) 優於既有不可變基準（`beats_baseline`，適用於具既有基準之家族與選股器）；(4) 正向邊際 Benjamini-Hochberg FDR `q <= 0.10`（具反搭便車保護，統計量 ≤ 0 一律鎖定 `p = 1.0`）；(5) Bailey & López de Prado (2014) Deflated Sharpe Ratio `DSR >= 0.50`；(6) L1 鄰近參數網格高原穩定度（鄰居過關率 ≥ 50% 且績效保留 ≥ 50%，排除孤島參數尖峰）。
- **`strategy_lab:market_view` 橫截面排序面升級（`promote`）必備門檻**：`years_tested >= 2`、`ic_day_count >= 20`、OOS `Spearman RankIC > 0`、`IC-IR > 0`、`Q5−Q1` 五分位價差 > 0、同時優於原基準之 `RankIC` 與 `IC-IR`、**跨年正報酬年數比例 ≥ 50%**、正向邊際 BH-FDR `q <= 0.10` 與 `DSR >= 0.50`（屬 5 因子單純形權重配置，無交易網格 L1 高原穩定度項目，故 `T7.2` 顯示 `—`）。
- **Bonferroni 5% 雙尾門檻（`t >= 3.7555`）定位**：`passes_bonferroni_t` 係採 `require_bonferroni_t=False` 並列揭露之**嚴格 FWER 診斷參考指標**，並非強制阻擋 `promote` 的硬門檻（因此如 `T5.1`/`T7.2` 中 `strategy_lab:persistent_momentum` 雖 `t = +3.224 < 3.7555`、`Bonf. t = FAIL`，其唯一阻擋原因碼仍僅為 `deflated_sharpe_below_threshold`）。

### 7.2 全域多重檢定明細總表（全 28 個評測面向）

<!-- table:T7.2 source:summary.json#before_after+market_view+screeners+candidates -->
| 策略 ID | 面向 | 網格試驗數 | OOS 統計量 (t / IC-t) | 雙尾 p 值 | BH-FDR q 值 | DSR 機率 | 通過 Bonf. t | L1 高原穩定 | 最終決策 | 原因碼 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:breakout` | `strategy_lab_family` | 18 | +2.645 | 0.008235 | 0.339982 | 0.0000 | FAIL | 2/3 (OK) | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `strategy_lab:boll_squeeze` | `strategy_lab_family` | 12 | +1.102 | 0.270680 | 1.000000 | 0.0000 | FAIL | 1/3 (NO) | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold`, `unstable_parameter_plateau` |
| `strategy_lab:ma20_pullback` | `strategy_lab_family` | 18 | +2.388 | 0.017049 | 0.496250 | 0.0000 | FAIL | 1/4 (NO) | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold`, `unstable_parameter_plateau` |
| `strategy_lab:floor_reversal` | `strategy_lab_family` | 18 | +0.635 | 0.525511 | 1.000000 | 0.0000 | FAIL | 1/3 (NO) | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold`, `unstable_parameter_plateau` |
| `strategy_lab:distribution_warning` | `strategy_lab_family` | 12 | +2.678 | 0.007463 | 0.339982 | 0.0000 | FAIL | 2/3 (OK) | `retain_baseline` | `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `strategy_lab:persistent_momentum` | `strategy_lab_family` | 18 | +3.224 | 0.001288 | 0.074457 | 0.0000 | FAIL | 3/3 (OK) | `retain_baseline` | `deflated_sharpe_below_threshold` |
| `strategy_lab:signed_volume_continuation` | `strategy_lab_family` | 18 | +3.422 | 0.000634 | 0.045815 | 0.0000 | FAIL | 2/3 (OK) | `retain_baseline` | `benchmark_alpha_not_positive`, `deflated_sharpe_below_threshold` |
| `strategy_lab:trend_filtered_reversion` | `strategy_lab_family` | 12 | +1.059 | 0.289728 | 1.000000 | 0.0000 | FAIL | 2/3 (OK) | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `strategy_lab:annual_high_proximity` | `strategy_lab_family` | 18 | +4.964 | 0.000001 | 0.000110 | 0.0000 | PASS | 3/3 (OK) | `retain_baseline` | `deflated_sharpe_below_threshold` |
| `strategy_lab:market_view` | `market_view` | 25 | +18.170 | 0.000000 | 0.000000 | 1.0000 | PASS | — | `promote` | — |
| `rising_storm` | `screener` | 6 | -1.692 | 0.189223 | 1.000000 | 0.0000 | FAIL | 0/2 (NO) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `high_risk` | `screener` | 6 | -1.044 | 0.486298 | 1.000000 | 0.0000 | FAIL | 0/2 (NO) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_sample_insufficient`, `oos_exit_days_insufficient` |
| `triple_confirmation` | `screener` | 6 | -2.554 | 0.125164 | 1.000000 | 0.0000 | FAIL | 0/2 (NO) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `seven_factors` | `screener` | 6 | -2.195 | 0.115712 | 1.000000 | 0.0000 | FAIL | 0/2 (NO) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `generate_signal` | `screener` | 6 | +1.109 | 0.348339 | 1.000000 | 0.0173 | FAIL | 1/2 (OK) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `pattern_rankings` | `screener` | 6 | -0.298 | 0.793810 | 1.000000 | 0.0007 | FAIL | 0/3 (NO) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `next_day_pressure` | `screener` | 6 | -2.082 | 0.105783 | 1.000000 | 0.0000 | FAIL | 0/2 (NO) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `swing_main` | `screener` | 6 | -0.289 | 0.791401 | 1.000000 | 0.0004 | FAIL | 0/2 (NO) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `key_branch` | `screener` | 6 | -1.889 | 0.199484 | 1.000000 | 0.0000 | FAIL | 0/3 (NO) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` |
| `entry_signal` | `screener` | 6 | +0.959 | 0.347121 | 1.000000 | 0.0018 | FAIL | 2/2 (OK) | `diagnostic_only` | `sample_depth_below_250_trading_days` |
| `valuation_engine` | `screener` | 6 | +1.794 | 0.083247 | 1.000000 | 0.0000 | FAIL | 2/2 (OK) | `diagnostic_only` | `sample_depth_below_250_trading_days` |
| `etf_recommendations` | `screener` | 6 | — | — | 1.000000 | 0.0000 | FAIL | 0/2 (NO) | `diagnostic_only` | `sample_depth_below_250_trading_days`, `oos_sample_insufficient`, `oos_exit_days_insufficient` |
| `low_vol_52w_leader` | `candidate_strategy` | 8 | +3.819 | 0.000140 | 0.013476 | 0.0000 | PASS | 3/3 (OK) | `retain_baseline` | `deflated_sharpe_below_threshold` |
| `industry_rs_trend_leader` | `candidate_strategy` | 8 | +1.087 | 0.277186 | 1.000000 | 0.0000 | FAIL | 2/3 (OK) | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `vcp_liquidity_breakout` | `candidate_strategy` | 8 | +1.843 | 0.065739 | 1.000000 | 0.0000 | FAIL | 3/3 (OK) | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `trend_pullback_vol_dryup_hold20` | `candidate_strategy` | 8 | +2.385 | 0.017171 | 0.496250 | 0.0000 | FAIL | 2/3 (OK) | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `multi_horizon_momentum_quality` | `candidate_strategy` | 8 | +2.591 | 0.009648 | 0.348543 | 0.0000 | FAIL | 2/3 (OK) | `retain_baseline` | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |
| `overextended_volume_climax_avoid` | `candidate_strategy` | 8 | +1.345 | 0.178778 | 1.000000 | 0.0000 | FAIL | 2/3 (OK) | `retain_baseline` | `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` |

### 7.3 誠實研究限制與點時（PIT）殘餘風險揭露

1. **存活者偏誤（Survivorship Bias）**：股票池取自最新 `stock_basic`（**2,001** 檔四碼台股），未包含過去 10 年已下市櫃公司，長期回測報酬可能存在正向高估。
2. **資料視窗嚴重不對稱**：OHLCV（`kline_technical`）具 **2,443** 個交易日（`2016-12-06` 至 `2026-12-24`），但三大法人僅 **120** 日、分點僅 **118** 日、ETF 持股僅 **4** 日、集保僅 **2** 期，且資料庫完全缺少歷史融資融券表；切忌以技術面 10 年結果外推籌碼策略。
3. **無生效日之現行分類殘餘前瞻風險**：`stock_theme_cache`、`branch_point_nature` 與 `stock_basic.industry` 為現行靜態分類快照，缺乏歷史生效日，凡引用上述欄位之策略（含 `triple_confirmation`、`valuation_engine`、`entry_signal` 及 `market_view` 的 `industry_relative_strength`）均已於 `pit_caveats` 揭露。
4. **日內撮合順序與跌停鎖死滑價**：日 K 資料無法還原盤中逐筆順序（同根同時觸及停損停利採保守停損優先）；開盤漲停鎖死已略過，但跌停鎖死離場僅追蹤計數而不刪樣本，實盤處分流動性折價可能大於 10 bps。
5. **計算預算確定性步長採樣（Deterministic Stride）**：針對高運算量多因子選股器，系統依確定性步長進行日期採樣（各策略實際 `sampling_stride` 與評測日數已透明揭露於 `T2.1`、`T3.3` 與 `T5.4`）。
6. **ETF 交易稅率保守高估**：`etf_recommendations` 統一套用股票賣出證交稅 `0.30%`（台灣股票型 ETF 實務為 `0.10%`），實盤顯性成本低 `0.20%`。
7. **未還原除權息與現金股利偏差**：線上生產資料庫仍以未還原 OHLC 為主，未還原對停損率與報酬之具體影響已於 §4 量化揭露。

---

## 8. 實證門檻驅動之 M3 生產整合建議

### 8.1 三級證據門檻分級清冊（`promote` / `retain_baseline` / `diagnostic_only`）

<!-- table:T8.1 source:summary.json#m3_promotion_recommendations -->
| 策略 ID | 決策分級 | 面向 | 中文名稱 | 核心 OOS 指標摘要 | 原因碼 (reason_codes) | M3 建議執行動作 |
| --- | --- | --- | --- | --- | --- | --- |
| `strategy_lab:market_view` | `promote` | `market_view` | Strategy Lab — 全市場盤面多空分數 | IC日=2,175, RankIC=+0.0830, IC-IR=+0.3896, Q5-Q1=+0.444% | — | 納入 M3 升級，於 `strategy_lab.py` 實作補齊因子權重並做靜態匯出驗證 |
| `strategy_lab:annual_high_proximity` | `retain_baseline` | `strategy_lab_family` | Strategy Lab — 年度高點附近趨勢 | N=9,718, 淨報酬=+2.536%, PF=1.371, t=+4.964 | `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `strategy_lab:boll_squeeze` | `retain_baseline` | `strategy_lab_family` | Strategy Lab — 布林窄帶突破 | N=4,515, 淨報酬=+0.407%, PF=1.091, t=+1.102 | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold`, `unstable_parameter_plateau` | 維持既有線上基準，不修改參數門檻 |
| `strategy_lab:breakout` | `retain_baseline` | `strategy_lab_family` | Strategy Lab — 量價突破 | N=20,313, 淨報酬=+0.875%, PF=1.141, t=+2.645 | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `strategy_lab:distribution_warning` | `retain_baseline` | `strategy_lab_family` | Strategy Lab — 高檔量價轉弱警示 | N=21,771, 淨報酬=+0.301%, PF=1.107, t=+2.678 | `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `strategy_lab:floor_reversal` | `retain_baseline` | `strategy_lab_family` | Strategy Lab — 地板股反轉 | N=11,522, 淨報酬=+0.612%, PF=1.119, t=+0.635 | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold`, `unstable_parameter_plateau` | 維持既有線上基準，不修改參數門檻 |
| `strategy_lab:ma20_pullback` | `retain_baseline` | `strategy_lab_family` | Strategy Lab — 月線拉回 | N=15,182, 淨報酬=+1.006%, PF=1.175, t=+2.388 | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold`, `unstable_parameter_plateau` | 維持既有線上基準，不修改參數門檻 |
| `strategy_lab:persistent_momentum` | `retain_baseline` | `strategy_lab_family` | Strategy Lab — 報酬持續性動能 | N=8,519, 淨報酬=+1.904%, PF=1.229, t=+3.224 | `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `strategy_lab:signed_volume_continuation` | `retain_baseline` | `strategy_lab_family` | Strategy Lab — Signed-Volume 延續 | N=22,158, 淨報酬=+1.594%, PF=1.221, t=+3.422 | `benchmark_alpha_not_positive`, `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `strategy_lab:trend_filtered_reversion` | `retain_baseline` | `strategy_lab_family` | Strategy Lab — 上升趨勢短線超跌 | N=17,003, 淨報酬=+0.484%, PF=1.075, t=+1.059 | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `industry_rs_trend_leader` | `retain_baseline` | `candidate_strategy` | 產業相對強弱趨勢領漲 | N=20,276, 淨報酬=+0.267%, PF=1.049, t=+1.087 | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `low_vol_52w_leader` | `retain_baseline` | `candidate_strategy` | 低波動年度高點領漲 | N=3,813, 淨報酬=+1.668%, PF=1.400, t=+3.819 | `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `multi_horizon_momentum_quality` | `retain_baseline` | `candidate_strategy` | 多週期高品質動能 | N=5,071, 淨報酬=+1.106%, PF=1.182, t=+2.591 | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `overextended_volume_climax_avoid` | `retain_baseline` | `candidate_strategy` | 高檔爆量上影警示 (避險) | N=13,966, 淨報酬=+0.218%, PF=1.063, t=+1.345 | `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `trend_pullback_vol_dryup_hold20` | `retain_baseline` | `candidate_strategy` | 長多量縮拉回趨勢持有 | N=14,235, 淨報酬=+0.920%, PF=1.157, t=+2.385 | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `vcp_liquidity_breakout` | `retain_baseline` | `candidate_strategy` | 波動收斂流動性突破 (VCP) | N=1,571, 淨報酬=+0.820%, PF=1.180, t=+1.843 | `benchmark_alpha_not_positive`, `fdr_q_value_above_alpha`, `deflated_sharpe_below_threshold` | 維持既有線上基準，不修改參數門檻 |
| `entry_signal` | `diagnostic_only` | `screener` | 綜合建倉進場訊號 | 日數=8, N=4,621, 淨報酬=+0.864%, PF=1.459 | `sample_depth_below_250_trading_days` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `etf_recommendations` | `diagnostic_only` | `screener` | ETF 盤面匹配推薦 | 日數=9, N=0, 淨報酬=—, PF=— | `sample_depth_below_250_trading_days`, `oos_sample_insufficient`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `generate_signal` | `diagnostic_only` | `screener` | 七因子整合買賣訊號 | 日數=9, N=197, 淨報酬=+5.054%, PF=2.412 | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `high_risk` | `diagnostic_only` | `screener` | 高危險出貨股 | 日數=8, N=16, 淨報酬=-4.554%, PF=0.291 | `sample_depth_below_250_trading_days`, `oos_sample_insufficient`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `key_branch` | `diagnostic_only` | `screener` | 關鍵分點買超 | 日數=8, N=599, 淨報酬=-7.294%, PF=0.067 | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `next_day_pressure` | `diagnostic_only` | `screener` | 隔日賣壓股 | 日數=11, N=138, 淨報酬=-1.506%, PF=0.409 | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `pattern_rankings` | `diagnostic_only` | `screener` | 技術型態排行（含加權綜合） | 日數=6, N=79, 淨報酬=-0.157%, PF=0.912 | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `rising_storm` | `diagnostic_only` | `screener` | 飆風向上股 | 日數=9, N=116, 淨報酬=-8.024%, PF=0.130 | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `seven_factors` | `diagnostic_only` | `screener` | 七因子多空篩選 | 日數=9, N=67, 淨報酬=-8.019%, PF=0.122 | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `swing_main` | `diagnostic_only` | `screener` | 波段主力佈局 | 日數=11, N=79, 淨報酬=-0.804%, PF=0.769 | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `triple_confirmation` | `diagnostic_only` | `screener` | 三重客觀驗證 | 日數=8, N=32, 淨報酬=-17.515%, PF=0.042 | `sample_depth_below_250_trading_days`, `oos_exit_days_insufficient` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |
| `valuation_engine` | `diagnostic_only` | `screener` | 六階前瞻估值引擎 | 日數=9, N=1,908, 淨報酬=+0.858%, PF=1.290 | `sample_depth_below_250_trading_days` | 僅留作診斷監控（樣本深度不足或資料不可用），禁止改動線上規則 |

### 8.2 M3 整合範圍界定與防呆原則

依嚴格證據門檻，本輪全系統 28 個評測面向中共有 **1** 項獲評 `promote`：`strategy_lab:market_view`。M3 生產整合應**僅針對上述明確通過門檻之清單**進行可控升級，其餘 15 項 `retain_baseline` 與 12 項 `diagnostic_only` 一律維持原線上基準或僅留作診斷監控，不得未經實證放寬門檻。

- **嚴禁線上即時網格搜尋**：離線 Walk-Forward 參數搜尋與多重檢定僅限研究腳本執行，絕不可置入線上 `build_strategy_lab_payload()`，以嚴守 OCI A1（1 OCPU / 6 GB RAM）與 `--stock-workers 1` 資源預算。
- **文檔飄移修正項目**：`docs/strategy-backtest.md` 第 11 行仍記載浮盈 `5%` 啟動移動停利，但實作程式（`strategy_lab.py`、`strategy_optimizer.py`）均為 **`+8%` MFE** 後自次根啟動 `max(+1% 進場保護, 峰值回落 7%)`，應於 M3 同步更正。

### 8.3 M3 必守契約檢核表（5-Way Lockstep、不可變契約與資源上限）

<!-- table:T8.2 source:summary.json#m3_promotion_recommendations.m3_guardrails -->
| 契約項目 | 具體約束內容 |
| --- | --- |
| `model_version_lockstep` | 現行 `open-data-strategy-research-v9`；若升版須同步更新 `backend/services/strategy_lab.py`, `scripts/export_static_api.py`, `scripts/ops/oci_pipeline.py`, `scripts/ops/oci_shadow_acceptance.py`, `frontend/src/models/strategyEvidenceModel.js`, `tests/test_static_export_quality.py`，且保留回滾相容 `warrant-brother-open-data-v7` |
| `immutable_base_variants` | 不可刪除或竄改 9 個不可變基準變體：`breakout_base`, `boll_squeeze_base`, `ma20_pullback_base`, `floor_reversal_base`, `distribution_warning_base`, `persistent_momentum_base`, `signed_volume_base`, `trend_filtered_reversion_base`, `annual_high_proximity_base` |
| `pinned_extension_variants` | `tests/test_strategy_research_extensions.py` 釘選變體須全數保留：`trend_filtered_reversion_base`, `trend_filtered_reversion_deep`, `annual_high_proximity_base`, `annual_high_proximity_tight` |
| `operational_invariants` | 純 NumPy/Pandas/stdlib、Cloudflare Pages 20,000 檔上限（禁止個股×策略獨立檔）、OCI A1 1 OCPU/6 GB RAM（`--stock-workers 1`，禁止於線上 `build_strategy_lab_payload()` 跑離線網格）、僅後端核定 `evidence_gate.actionable === true`、`high_risk` 固定 `required=3`、保留既定 8 個排程 workflow |
| `handover_docs_sync` | 同步修正 `docs/strategy-backtest.md` 第 11 行移動停利門檻飄移（實作係 `+8%` MFE 而非 `5%`），並依 `AGENTS.md` 同步更新 `docs/backend-maintenance.md`、`AGENTS.md`、`README.md`、`docs/deployment.md` |
