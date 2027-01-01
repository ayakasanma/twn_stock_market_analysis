<template>
  <div class="strategy-lab">
    <section class="card hero-card">
      <div class="hero-head">
        <div class="hero-title-wrap">
          <h2>策略實驗室</h2>
          <p class="hero-sub">
            收盤後成立，隔日開盤或轉強觸價確認進場，依扣成本後樣本外表現篩選
            <span v-if="ready && payload.as_of" class="asof-inline num"> · 基準日 {{ payload.as_of }}</span>
          </p>
        </div>
        <button type="button" :disabled="loading" @click="load(true)">
          {{ loading ? "計算中…" : (isStaticApiMode ? "重新載入" : "重新計算") }}
        </button>
      </div>
      <p v-if="error" class="error hero-error">{{ error }}</p>
      <p v-if="payload?.status && payload.status !== 'ready'" class="status-warning">
        策略快照尚未就緒（{{ payload.reason || payload.status }}），目前名單不可視為已驗證勝率。
      </p>
      <p v-if="ready && isSnapshotHistorical" class="status-warning" role="status">
        歷史訊號（策略日 {{ strategySnapshotDate }}，K 線已至 {{ manifestKlineDate }}）：最新收盤 K 線已更新，完整策略重算前僅供歷史檢視，暫不顯示可執行交易價位。
      </p>
      <div v-if="ready" class="hero-kpis">
        <div>
          <span>目前盤勢</span>
          <strong>{{ regimeLabel(payload.regime?.regime) }}</strong>
          <small class="num">
            月線上方 {{ ratioPct(payload.regime?.breadth_above_ma20) }}
            <template v-if="finite(payload.regime?.median_volatility_20d) != null">
              · 波動 {{ number(payload.regime.median_volatility_20d, 1) }}%
            </template>
          </small>
        </div>
        <div>
          <span>{{ isSnapshotHistorical ? "歷史有效訊號" : "今日有效訊號" }}</span>
          <strong class="num">{{ integer(payload.current_count) }} <em class="kpi-sub">（{{ integer(uniqueSignalStocksCount) }} 檔）</em></strong>
          <small class="num">
            可執行計畫 {{ integer(signalCounts.tradePlan) }}<template v-if="signalCounts.confirmationOrder > 0"> · 觸價買單 {{ integer(signalCounts.confirmationOrder) }}</template> · 避開 {{ integer(signalCounts.avoid) }} · 觀察 {{ integer(signalCounts.researchOnly) }}
          </small>
        </div>
        <div>
          <span>樣本外通過家族</span>
          <strong class="num">{{ actionableFamilyCount }} / {{ (payload.families || []).length }}</strong>
          <small class="num">
            多方 {{ actionableLongCount }}（壓力穩健 {{ stressSolidLongCount }}）· 避跌 {{ actionableAvoidCount }}
          </small>
        </div>
        <div>
          <span>回測覆蓋</span>
          <strong class="num">{{ integer(payload.coverage?.stocks) }} 檔</strong>
          <small class="num">
            {{ payload.coverage?.evaluation_first_date || payload.coverage?.first_date }} ～ {{ payload.coverage?.last_date }}
          </small>
        </div>
      </div>
    </section>

    <template v-if="ready">
      <nav class="lab-tabs" aria-label="策略實驗室分頁" role="tablist">
        <button
          v-for="item in tabs"
          :key="item.id"
          type="button"
          role="tab"
          :aria-selected="tab === item.id"
          class="secondary"
          :class="{ active: tab === item.id }"
          @click="tab = item.id"
        >
          <span>{{ item.label }}</span>
          <span v-if="item.badge != null" class="tab-badge num">{{ item.badge }}</span>
        </button>
      </nav>

      <!-- ===================== TAB 1: 今日決策 ===================== -->
      <section v-if="tab === 'signals'" class="signals-panel">
        <div class="card filter-card">
          <div class="bucket-strip" role="group" aria-label="訊號快速篩選">
            <button
              v-for="bucket in signalBuckets"
              :key="bucket.id"
              type="button"
              class="bucket-pill"
              :class="[bucket.tone, { active: signalBucket === bucket.id }]"
              @click="signalBucket = bucket.id"
            >
              <span>{{ bucket.label }}</span>
              <b class="num">{{ integer(bucket.count) }}</b>
            </button>
          </div>

          <div class="filters primary-filters">
            <label>搜尋股票
              <input v-model.trim="signalQuery" placeholder="代號或名稱（如 2330）" />
            </label>
            <label>策略家族
              <select v-model="signalFamily">
                <option value="">全部家族</option>
                <option v-for="family in availableFamilies" :key="family" :value="family">
                  {{ familyLabel(family) }}（{{ signalCountsByFamily[family] || 0 }}）
                </option>
              </select>
            </label>
            <label>排序方式
              <select v-model="signalSort">
                <option value="priority">決策優先序（預設）</option>
                <option value="expectancy">樣本外淨平均 高→低</option>
                <option value="pf">樣本外 PF 高→低</option>
                <option value="score">方向分數 高→低</option>
                <option value="day_return">當日漲幅 高→低</option>
                <option value="ma20_gap">月線乖離 低→高</option>
                <option value="volume_ratio">量比 高→低</option>
                <option v-if="hasTurnoverData" value="turnover">20日均額 高→低</option>
                <option value="stock_id">股票代號</option>
              </select>
            </label>
          </div>

          <details class="ui-disclosure filter-advanced">
            <summary>
              <span>進階篩選</span>
              <span v-if="advancedFilterCount > 0" class="adv-badge num">已套用 {{ advancedFilterCount }} 項</span>
            </summary>
            <div class="ui-disclosure__body advanced-body">
              <div class="filters">
                <label>決策狀態
                  <select v-model="signalDecision">
                    <option value="">全部決策</option>
                    <option value="buy_on_confirmation">確認後買進</option>
                    <option value="wait_pullback">等待回檔條件</option>
                    <option value="wait_entry_open">等待隔日開盤</option>
                    <option value="wait_chip_confirmation">等待籌碼確認</option>
                    <option value="wait_integrated_confirmation">等待綜合條件確認</option>
                    <option value="avoid_or_reduce">避開／減碼</option>
                    <option value="wait_backtest_evidence">樣本外證據不支持</option>
                  </select>
                </label>
                <label>方向／觀點
                  <select v-model="signalDirectionFilter">
                    <option value="">全部方向</option>
                    <option value="long">多方訊號</option>
                    <option value="avoid">出貨避開</option>
                    <option value="stance:bullish">偏多觀點</option>
                    <option value="stance:bearish">偏空觀點</option>
                  </select>
                </label>
              </div>
              <div class="filter-toggles">
                <label class="inline-check">
                  <input v-model="signalChipOnly" type="checkbox" />
                  <span>只看籌碼通過</span>
                </label>
                <label v-if="hasTurnoverData" class="inline-check">
                  <input v-model="signalLiquidOnly" type="checkbox" />
                  <span>20日均額 ≥ 2,000萬</span>
                </label>
              </div>
            </div>
          </details>

          <div class="filter-footer">
            <p class="muted result-count num">
              顯示 {{ visibleSignals.length }} / {{ filteredSignals.length }} 筆（{{ filteredUniqueStockCount }} 檔標的）
            </p>
            <button v-if="hasActiveSignalFilter" type="button" class="link-btn" @click="resetSignalFilters">重設篩選</button>
          </div>
        </div>

        <div v-if="visibleSignals.length" class="signal-grid">
          <article
            v-for="item in visibleSignals"
            :key="`${item.stock_id}-${item.strategy_id}`"
            class="card signal-card"
            :class="[
              itemDateStatus(item).isHistorical || !itemDateStatus(item).isConsistent
                ? 'decision-historical'
                : decisionTone(effectiveDecision(item)),
              { 'signal-blocked': item.evidence_gate?.actionable !== true || !itemDateStatus(item).isConsistent },
            ]"
          >
            <div class="signal-head">
              <div class="signal-identity">
                <div class="signal-title-row">
                  <router-link :to="`/chart?stock_id=${encodeURIComponent(item.stock_id)}&auto=1`" class="stock-title num">
                    {{ item.stock_id }} {{ item.name || "" }}
                  </router-link>
                  <div class="quick-links">
                    <router-link :to="`/intraday?stock_id=${encodeURIComponent(item.stock_id)}`" class="mini-link">盤中</router-link>
                    <router-link :to="`/key-branch?stock_id=${encodeURIComponent(item.stock_id)}`" class="mini-link">分點</router-link>
                  </div>
                </div>
                <p class="signal-meta num" :title="item.strategy_id ? `策略版本：${item.strategy_id}` : undefined">
                  {{ familyLabel(item.family) }}
                  · 訊號日 {{ item.signal_date }}
                  <template v-if="finite(item.signal_age_bars) != null && item.signal_age_bars > 0">（{{ item.signal_age_bars }} 根前）</template>
                  <template v-if="item.as_of && item.as_of !== item.signal_date"> · 策略日 {{ item.as_of }}</template>
                </p>
              </div>
              <div class="signal-badges">
                <span v-if="itemDateStatus(item).isHistorical" class="historical-badge">歷史訊號</span>
                <span v-else-if="!itemDateStatus(item).isConsistent" class="historical-badge">{{ itemDateStatus(item).label || "日期未對齊" }}</span>
                <span class="decision-badge">{{ itemDateStatus(item).isHistorical ? `原：${decisionLabel(effectiveDecision(item))}` : decisionLabel(effectiveDecision(item)) }}</span>
                <button
                  v-if="stockSignalMeta(item.stock_id)?.hasConflict"
                  type="button"
                  class="conflict-badge"
                  title="點擊只看這檔股票的所有訊號"
                  @click="filterByStock(item.stock_id)"
                >
                  {{ signalDirection(item) === "avoid" ? "同股另有多方" : "同股另有出貨警示" }}
                </button>
                <button
                  v-else-if="(stockSignalMeta(item.stock_id)?.count || 0) > 1"
                  type="button"
                  class="multi-badge"
                  title="點擊只看這檔股票的所有訊號"
                  @click="filterByStock(item.stock_id)"
                >
                  多家族 ×{{ stockSignalMeta(item.stock_id).count }}
                </button>
              </div>
            </div>

            <div class="tech-strip num" aria-label="技術與量能快照">
              <span>收盤 <b>{{ money(item.close) }}</b></span>
              <span v-if="finite(item.technical?.day_return_pct) != null">
                漲跌 <b :class="twPriceTone(item.technical.day_return_pct)">{{ signedPct(item.technical.day_return_pct) }}</b>
              </span>
              <span v-if="finite(item.technical?.ma20_gap_pct) != null">
                月線乖離 <b :class="item.technical.ma20_gap_pct > 15 ? 'warn-text' : ''">{{ signedPct(item.technical.ma20_gap_pct, 1) }}</b>
              </span>
              <span v-if="finite(item.technical?.volume_ratio) != null">
                量比 <b>{{ number(item.technical.volume_ratio, 2) }}x</b>
              </span>
              <span v-if="finite(item.technical?.median_turnover_20d_million) != null">
                均額 <b>{{ formatTurnover(item.technical.median_turnover_20d_million) }}</b>
              </span>
            </div>

            <div v-if="item.market_view" class="market-view-summary" :class="marketViewMeta(item.market_view).tone">
              <div class="market-view-title">
                <div class="market-view-heading">
                  <strong>{{ marketViewMeta(item.market_view).label }}</strong>
                  <small class="market-view-scope">{{ marketViewMeta(item.market_view).scopeLabel }}</small>
                </div>
                <span v-if="!marketViewMeta(item.market_view).isQuarantined" class="num">分數 {{ number(item.market_view.score, 0) }} · {{ marketConfidenceLabel(item.market_view.confidence) }}</span>
              </div>
              <div v-if="marketViewDrivers(item.market_view).length" class="market-view-drivers" aria-label="方向主要驅動">
                <span
                  v-for="driver in marketViewDrivers(item.market_view)"
                  :key="driver.id"
                  :class="marketDriverClass(driver)"
                  :title="marketDriverTooltip(driver)"
                >
                  {{ marketDriverSummary(driver) }}
                </span>
              </div>
              <p v-if="marketThemeOpportunity(item.market_view)" class="market-theme-opportunity">
                題材：<strong>{{ marketThemeOpportunity(item.market_view).name }}</strong>
                · {{ marketThemeStatusLabel(marketThemeOpportunity(item.market_view).status) }}
              </p>
            </div>

            <!-- HARD INVARIANT: trade plan prices ONLY render when hasStrategyTradePlan(item) (evidence_gate.actionable === true && date consistent) -->
            <div v-if="hasStrategyTradePlan(item)" class="plan-block">
              <div class="plan-chase">{{ chaseLabel(item.chase) }}</div>
              <div class="trade-plan num">
                <div>
                  <span>{{ effectiveDecision(item) === "buy_on_confirmation" ? "建議區" : "條件觀察區" }}</span>
                  <strong>{{ range(item.entry?.range) }}</strong>
                  <small>有效 {{ item.entry?.valid_bars || "-" }} 根</small>
                </div>
                <div>
                  <span>{{ usesTimeExit(item) ? "災難停損" : "防守" }}</span>
                  <strong>{{ money(item.exit?.stop) }}</strong>
                  <small>{{ usesTimeExit(item) ? "不設移動停利" : `移動停利 ${pct(item.exit?.trailing_stop_pct)}` }}</small>
                </div>
                <div>
                  <span>{{ usesTimeExit(item) ? "出場規則" : "目標" }}</span>
                  <strong>{{ usesTimeExit(item) ? `${item.exit?.time_stop_days || "-"} 日時間出場` : targets(item.exit?.targets) }}</strong>
                  <small>{{ usesTimeExit(item) ? "不設固定停利" : `時間出場 ${item.exit?.time_stop_days || "-"} 日` }}</small>
                </div>
              </div>
            </div>
            <div v-else-if="itemDateStatus(item).isHistorical || !itemDateStatus(item).isConsistent" class="card-status status-historical">
              <strong>{{ itemDateStatus(item).detail || "策略與 K 線日期未對齊" }}</strong>
              <small>暫不顯示可執行交易價位，請待完整盤後分析更新。</small>
            </div>
            <div v-else-if="item.evidence_gate?.actionable === false" class="card-status status-blocked">
              <strong>樣本外門檻未過・僅研究觀察</strong>
              <small>{{ gateReasonSummary(item.evidence_gate) }}（不顯示交易價位）</small>
            </div>
            <div v-else-if="typeof item.evidence_gate?.actionable !== 'boolean'" class="card-status status-historical">
              <strong>樣本外門檻狀態未知・鎖定觀察</strong>
              <small>門檻確認前不顯示交易價位。</small>
            </div>
            <div v-else-if="effectiveDecision(item) === 'avoid_or_reduce'" class="card-status status-avoid">
              <strong>{{ strategyWatchCondition(item) }}</strong>
              <small>出貨風險警示（衡量避開跌幅，非做空建議，不顯示價位）。</small>
            </div>
            <div v-else class="card-status status-watch">
              <strong>{{ strategyWatchCondition(item) }}</strong>
              <small v-if="item.evidence_gate?.actionable === true && item.research_execution">
                研究規則（非執行價）：隔日開盤進場 · 持有 {{ item.research_execution.holding_sessions || "-" }} 日 · 災難停損 {{ pct(item.research_execution.stop_pct) }}
              </small>
            </div>

            <!-- Verified Next-Day Confirmation Conditional Order (Buy-Stop-Limit +1%..+3%) -->
            <div v-if="hasConfirmationOrder(item)" class="confirmation-order-block">
              <div class="co-head">
                <strong>{{ item.confirmation_order.label || "隔日轉強確認觸價買單（停損限價 +1%～+3%）" }}</strong>
                <span class="co-pill num">{{ item.confirmation_order.valid_sessions || 1 }} 日有效 · 智慧條件單</span>
              </div>
              <div class="trade-plan co-grid num">
                <div>
                  <span>觸價啟動 → 最高限價</span>
                  <strong>{{ money(item.confirmation_order.trigger_price) }} → {{ money(item.confirmation_order.limit_cap_price) }}</strong>
                  <small>突破昨收 +{{ number(item.confirmation_order.trigger_pct ?? 1, 0) }}% 啟動，不追逾 +{{ number(item.confirmation_order.limit_cap_pct ?? 3, 0) }}%</small>
                </div>
                <div>
                  <span>對應災難停損</span>
                  <strong>{{ confirmationStopLabel(item.confirmation_order) }}</strong>
                  <small>-{{ number(item.confirmation_order.stop_pct, 0) }}% · {{ item.confirmation_order.time_stop_days || "-" }} 日時間出場</small>
                </div>
                <div>
                  <span>樣本外觸價表現</span>
                  <strong :class="metricTone(item.confirmation_order.oos_comparison?.avg_return_pct)">
                    {{ signedPct(item.confirmation_order.oos_comparison?.avg_return_pct) }}
                  </strong>
                  <small>
                    成交率 {{ pct(item.confirmation_order.oos_comparison?.fill_rate_pct, 1) }}
                    · PF {{ number(item.confirmation_order.oos_comparison?.profit_factor, 2) }}
                  </small>
                </div>
              </div>
              <p class="co-footnote num">
                <span v-if="finite(item.confirmation_order.oos_comparison?.slip30_avg_return_pct) != null">
                  30bps 重滑價壓力 <b :class="metricTone(item.confirmation_order.oos_comparison.slip30_avg_return_pct)">{{ signedPct(item.confirmation_order.oos_comparison.slip30_avg_return_pct) }}</b> ·
                </span>
                <span v-if="finite(item.confirmation_order.oos_comparison?.missed_signals_open_avg_pct) != null">
                  濾除弱勢未成交均報 <b :class="metricTone(item.confirmation_order.oos_comparison.missed_signals_open_avg_pct)">{{ signedPct(item.confirmation_order.oos_comparison.missed_signals_open_avg_pct) }}</b> ·
                </span>
                須券商條件單執行且具觸價滑價風險；未達觸價或跳空逾上限未回落則不成交。
              </p>
            </div>

            <div v-if="item.exit_alert?.triggered" class="exit-alert">
              <strong>{{ itemDateStatus(item).isHistorical ? `歷史出場警戒（${itemDateStatus(item).strategyDate}）：主力與投信同步轉賣` : "主力與投信同步轉賣：持股應檢查減碼／出場" }}</strong>
              <FactorStateBadges :items="item.exit_alert.factors" polarity="risk" />
            </div>

            <div v-if="item.chip_confirmation" class="chip-confirmation">
              <span class="chip-label num">近期籌碼 {{ item.chip_confirmation.pass_count }}/{{ item.chip_confirmation.required_count }}</span>
              <FactorStateBadges :items="item.chip_confirmation.factors" />
            </div>

            <div class="validation-strip num">
              <span>
                樣本外 {{ item.family === "distribution_warning" ? "避跌" : "淨均" }}
                <b :class="metricTone(item.backtest?.walk_forward_market?.avg_return_pct)">
                  {{ signedPct(item.backtest?.walk_forward_market?.avg_return_pct) }}
                </b>
              </span>
              <span>勝率 <b>{{ pct(item.backtest?.walk_forward_market?.win_rate_pct) }}</b></span>
              <span>PF <b>{{ profitFactor(item.backtest?.walk_forward_market) }}</b></span>
              <span>n={{ integer(item.backtest?.walk_forward_market?.sample_count) }}</span>
              <span v-if="finite(item.backtest?.stock?.sample_count) > 0">個股 n={{ integer(item.backtest.stock.sample_count) }}</span>
              <button type="button" class="inline-jump" @click="inspectFamilyValidation(item.family)">家族驗證 →</button>
            </div>
          </article>
        </div>
        <div v-else class="card empty-card">
          <p class="muted">目前沒有符合篩選條件的訊號。</p>
          <button v-if="hasActiveSignalFilter" type="button" class="secondary mini-btn" @click="resetSignalFilters">重設篩選</button>
        </div>

        <div v-if="remainingSignalCount > 0" class="load-more-bar">
          <button type="button" class="secondary" @click="signalLimit += 36">
            再顯示 {{ Math.min(36, remainingSignalCount) }} 筆（剩餘 {{ remainingSignalCount }} 筆）
          </button>
          <button type="button" class="link-btn" @click="signalLimit = filteredSignals.length">
            顯示全部 {{ filteredSignals.length }} 筆
          </button>
        </div>
      </section>

      <!-- ===================== TAB 2: 樣本外驗證 ===================== -->
      <section v-else-if="tab === 'validation'" class="validation-panel">
        <!-- 9-Family OOS Comparison Matrix -->
        <div class="card matrix-card">
          <div class="table-head">
            <div>
              <h3>九大家族樣本外（Walk-Forward OOS）總覽</h3>
              <p class="muted">
                僅統計逐年擴張訓練選出之次年樣本外交易；壓力測試另加 +0.20% 摩擦成本。點選任一列查看明細。
              </p>
            </div>
            <div class="evidence-controls">
              <label class="inline-check">
                <input v-model="evidenceOnly" type="checkbox" />
                <span>只看通過門檻</span>
              </label>
              <label>排序
                <select v-model="evidenceSort">
                  <option value="stress">壓力後淨平均</option>
                  <option value="expectancy">原成本淨平均</option>
                  <option value="pf">Profit Factor</option>
                  <option value="years">正收益年比例</option>
                  <option value="drawdown">風險回落</option>
                  <option value="samples">樣本數</option>
                </select>
              </label>
            </div>
          </div>

          <div v-if="researchEvidence.long.length" class="table-wrap">
            <table class="matrix-table num">
              <thead>
                <tr>
                  <th>多方研究家族</th>
                  <th>門檻狀態</th>
                  <th>樣本</th>
                  <th>淨平均／中位</th>
                  <th>壓力後 (+0.2%)</th>
                  <th>PF／賺賠</th>
                  <th>勝率 (95%)</th>
                  <th>正年／最差</th>
                  <th title="每日 1/H 資金分槽最大回落與 P10 尾端報酬">分槽回落／P10</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="row in researchEvidence.long"
                  :key="row.family"
                  class="matrix-row"
                  :class="{ selected: focusedFamily === row.family, blocked: row.actionable !== true }"
                  @click="selectFocusedFamily(row.family)"
                >
                  <td class="family-cell">
                    <strong>{{ row.label }}</strong>
                    <span v-if="focusedFamily === row.family" class="selected-cue">檢視中</span>
                  </td>
                  <td :title="row.gate.reasonLabels.length ? row.gate.reasonLabels.join('、') : undefined">
                    <div class="gate-cell-pills">
                      <span :class="['gate-pill', gateBadgeClass(row)]">{{ gateBadgeLabel(row) }}</span>
                      <span v-if="isStressFragile(row)" class="gate-pill warn-pill">壓力轉負</span>
                      <span v-else-if="isStressThin(row)" class="gate-pill warn-pill">邊際薄弱</span>
                    </div>
                  </td>
                  <td>
                    <b>{{ integer(row.metrics.sampleCount) }}</b>
                    <small>{{ integer(row.distinctStocks) }} 檔</small>
                  </td>
                  <td>
                    <b :class="metricTone(row.metrics.avgReturnPct)">{{ signedPct(row.metrics.avgReturnPct) }}</b>
                    <small>中位 {{ signedPct(row.metrics.medianReturnPct) }}</small>
                  </td>
                  <td>
                    <b :class="metricTone(row.stressed?.avgReturnPct)">{{ signedPct(row.stressed?.avgReturnPct) }}</b>
                    <small>PF {{ row.stressed?.profitFactorLabel || "-" }}</small>
                  </td>
                  <td>
                    <b>{{ cleanPf(row.metrics.profitFactorLabel) }}</b>
                    <small v-if="row.metrics.payoffRatio != null">賺賠 {{ number(row.metrics.payoffRatio, 2) }}x</small>
                    <small v-else>等級 {{ row.metrics.stabilityGrade || "-" }}</small>
                  </td>
                  <td>
                    <b>{{ pct(row.metrics.winRatePct) }}</b>
                    <small>{{ interval(row.metrics.winRateCi95) }}</small>
                  </td>
                  <td>
                    <b>{{ formatYearRatio(row.positiveYears, row.testYears) }}</b>
                    <small :class="metricTone(row.worstTestYearReturnPct)">最差 {{ signedPct(row.worstTestYearReturnPct) }}</small>
                    <div v-if="yearDots(row).length" class="year-dots" aria-label="逐年正負分布">
                      <span
                        v-for="dot in yearDots(row)"
                        :key="dot.year"
                        :class="['year-dot', dot.tone]"
                        :title="`${dot.year} 年：${signedPct(dot.avgReturnPct)} (n=${integer(dot.sampleCount)})`"
                      ></span>
                    </div>
                  </td>
                  <td>
                    <template v-if="row.metrics.sleeveMaxDrawdownPct != null">
                      <b class="negative">{{ pct(row.metrics.sleeveMaxDrawdownPct) }}</b>
                      <small>P10 {{ pct(row.metrics.p10ReturnPct) }}</small>
                    </template>
                    <template v-else>
                      <b class="negative">P10 {{ pct(row.metrics.p10ReturnPct) }}</b>
                      <small>群組 {{ pct(row.metrics.maxDrawdownPct) }}</small>
                    </template>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="muted">
            {{ evidenceOnly ? "目前沒有通過樣本外門檻的多方家族；可取消勾選檢視研究假說。" : "目前沒有可呈現的多方樣本外資料。" }}
          </p>

          <!-- Separate Avoid Family Strip -->
          <div v-if="researchEvidence.avoid.length" class="avoid-matrix-block">
            <div class="avoid-matrix-head">
              <strong>避跌警示家族（衡量空手避跌效益，非做空獲利）</strong>
            </div>
            <div
              v-for="row in researchEvidence.avoid"
              :key="row.family"
              class="avoid-matrix-row num"
              :class="{ selected: focusedFamily === row.family }"
              @click="selectFocusedFamily(row.family)"
            >
              <div class="avoid-row-id">
                <strong>{{ row.label }}</strong>
                <span :class="['gate-pill', gateBadgeClass(row)]">{{ gateBadgeLabel(row) }}</span>
              </div>
              <div class="avoid-row-metrics">
                <span>避跌效益 <b :class="metricTone(row.metrics.avgReturnPct)">{{ signedPct(row.metrics.avgReturnPct) }}</b>（中位 {{ signedPct(row.metrics.medianReturnPct) }}）</span>
                <span>勝率 <b>{{ pct(row.metrics.winRatePct) }}</b></span>
                <span>PF <b>{{ cleanPf(row.metrics.profitFactorLabel) }}</b></span>
                <span>樣本 <b>{{ integer(row.metrics.sampleCount) }}</b>（{{ integer(row.distinctStocks) }} 檔）</span>
                <span>正年 <b>{{ formatYearRatio(row.positiveYears, row.testYears) }}</b></span>
                <span v-if="row.metrics.sleeveMaxDrawdownPct != null">分槽回落 <b class="negative">{{ pct(row.metrics.sleeveMaxDrawdownPct) }}</b></span>
              </div>
            </div>
          </div>
        </div>

        <!-- Focused Family OOS Deep-Dive Card -->
        <article v-if="focusedFamilyRow" class="card family-detail-card">
          <div class="family-switcher" role="group" aria-label="切換檢視家族">
            <button
              v-for="row in allEvidenceRows"
              :key="row.family"
              type="button"
              class="switcher-chip"
              :class="{ active: focusedFamilyRow.family === row.family }"
              @click="selectFocusedFamily(row.family)"
            >
              <i :class="['status-dot', row.actionable === true ? (row.direction === 'avoid' ? 'dot-avoid' : 'dot-pass') : 'dot-fail']"></i>
              <span>{{ row.label }}</span>
            </button>
          </div>

          <div class="detail-head">
            <div>
              <div class="detail-title-row">
                <h3>{{ focusedFamilyRow.label }}</h3>
                <span :class="['gate-pill', gateBadgeClass(focusedFamilyRow)]">{{ gateBadgeLabel(focusedFamilyRow) }}</span>
                <span v-if="isStressFragile(focusedFamilyRow)" class="gate-pill warn-pill">成本壓力轉負</span>
                <span v-else-if="isStressThin(focusedFamilyRow)" class="gate-pill warn-pill">成本邊際薄弱</span>
              </div>
              <p v-if="focusedFamilyRow.hypothesis" class="muted detail-hypothesis">{{ focusedFamilyRow.hypothesis }}</p>
            </div>
            <div class="detail-actions">
              <button type="button" class="secondary mini-btn" @click="jumpToFamilySignals(focusedFamilyRow.family)">
                今日訊號（{{ signalCountsByFamily[focusedFamilyRow.family] || 0 }}）
              </button>
              <button type="button" class="secondary mini-btn" @click="jumpToFamilyBreakdown(focusedFamilyRow.family)">
                逐年／盤勢詳表 →
              </button>
            </div>
          </div>

          <div v-if="focusedFamilyRow.actionable !== true" class="evidence-veto compact">
            <strong>樣本外門檻未通過，列為研究觀察（不顯示交易價位）</strong>
            <small v-if="focusedFamilyRow.gate.reasonLabels.length">
              未達標項目：{{ focusedFamilyRow.gate.reasonLabels.join("、") }}
            </small>
          </div>

          <!-- 4 Primary Decision KPIs -->
          <div class="detail-metrics-grid num">
            <div>
              <span>{{ focusedFamilyRow.direction === "avoid" ? "樣本外避跌效益" : "樣本外淨平均" }}</span>
              <strong :class="metricTone(focusedFamilyRow.metrics.avgReturnPct)">{{ signedPct(focusedFamilyRow.metrics.avgReturnPct) }}</strong>
              <small v-if="focusedFamilyRow.stressed">
                壓力後 <b :class="metricTone(focusedFamilyRow.stressed.avgReturnPct)">{{ signedPct(focusedFamilyRow.stressed.avgReturnPct) }}</b>
                · 中位 {{ signedPct(focusedFamilyRow.metrics.medianReturnPct) }}
              </small>
              <small v-else>中位 {{ signedPct(focusedFamilyRow.metrics.medianReturnPct) }} · 非放空交易</small>
            </div>
            <div>
              <span>勝率 / 獲利因子 PF</span>
              <strong>{{ pct(focusedFamilyRow.metrics.winRatePct) }} · {{ cleanPf(focusedFamilyRow.metrics.profitFactorLabel) }}</strong>
              <small v-if="focusedFamilyRow.metrics.payoffRatio != null">
                賺賠比 {{ number(focusedFamilyRow.metrics.payoffRatio, 2) }}x
                <template v-if="focusedFamilyRow.metrics.stabilityGrade"> · 等級 {{ focusedFamilyRow.metrics.stabilityGrade }}</template>
              </small>
              <small v-else>穩定度等級 {{ focusedFamilyRow.metrics.stabilityGrade || "-" }}</small>
            </div>
            <div>
              <span>年度穩定與覆蓋</span>
              <strong>{{ formatYearRatio(focusedFamilyRow.positiveYears, focusedFamilyRow.testYears) }} 正年</strong>
              <small>最差年 {{ signedPct(focusedFamilyRow.worstTestYearReturnPct) }} · {{ integer(focusedFamilyRow.distinctStocks) }} 檔（n={{ integer(focusedFamilyRow.metrics.sampleCount) }}）</small>
            </div>
            <div :title="focusedFamilyRow.metrics.sleeveMaxDrawdownPct != null ? '每日 1/H 資金分槽最大回落' : '尾端 P10 單筆報酬'">
              <span>{{ focusedFamilyRow.metrics.sleeveMaxDrawdownPct != null ? "分槽最大回落" : "尾端 P10" }}</span>
              <strong class="negative">
                {{ focusedFamilyRow.metrics.sleeveMaxDrawdownPct != null ? pct(focusedFamilyRow.metrics.sleeveMaxDrawdownPct) : pct(focusedFamilyRow.metrics.p10ReturnPct) }}
              </strong>
              <small>尾端 P10 {{ pct(focusedFamilyRow.metrics.p10ReturnPct) }} · 最差單筆 {{ pct(focusedFamilyRow.metrics.worstReturnPct) }}</small>
            </div>
          </div>

          <!-- Side-by-Side Execution Mode Comparison (T+1 Open vs Buy-Stop-Limit +1%..+3%) -->
          <div v-if="focusedFamilyRow.confirmationOrder" class="confirmation-compare-card">
            <div class="co-compare-head">
              <div>
                <strong>進場執行模式樣本外對照：隔日開盤 vs 隔日轉強確認觸價買單（停損限價 +1%～+3%）</strong>
                <small>沿用同家族逐年 Walk-Forward 選出版本，計入 15bps 買方觸價滑價、升降單位取整與盤中當日保守停損</small>
              </div>
              <span :class="['gate-pill', focusedFamilyRow.confirmationOrder.actionable === true ? 'pass' : 'fail']">
                {{ focusedFamilyRow.confirmationOrder.actionable === true ? "觸價門檻通過" : "觸價門檻未過" }}
              </span>
            </div>
            <div class="table-wrap">
              <table class="compact-table num">
                <thead>
                  <tr>
                    <th>進場方式</th>
                    <th>成交率</th>
                    <th>OOS 樣本</th>
                    <th>單筆淨均</th>
                    <th>PF</th>
                    <th>群聚 t 值</th>
                    <th>分槽回落</th>
                    <th>30bps 重滑價</th>
                    <th>每訊號總 EV</th>
                    <th>未成交開盤均報</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td><b>T+1 開盤（現行基線）</b></td>
                    <td>100.0%</td>
                    <td>{{ integer(focusedFamilyRow.metrics.sampleCount) }}</td>
                    <td :class="metricTone(focusedFamilyRow.metrics.avgReturnPct)"><b>{{ signedPct(focusedFamilyRow.metrics.avgReturnPct) }}</b></td>
                    <td>{{ cleanPf(focusedFamilyRow.metrics.profitFactorLabel) }}</td>
                    <td>{{ focusedFamilyRow.metrics.dailyTStat != null ? `${focusedFamilyRow.metrics.dailyTStat > 0 ? "+" : ""}${number(focusedFamilyRow.metrics.dailyTStat, 2)}` : "-" }}</td>
                    <td class="negative">{{ pct(focusedFamilyRow.metrics.sleeveMaxDrawdownPct) }}</td>
                    <td class="muted">-</td>
                    <td :class="metricTone(focusedFamilyRow.metrics.avgReturnPct)">{{ signedPct(focusedFamilyRow.metrics.avgReturnPct) }}</td>
                    <td class="muted">-</td>
                  </tr>
                  <tr class="co-highlight-row">
                    <td><b>觸價停損限價 +1%～+3%</b></td>
                    <td>{{ pct(focusedFamilyRow.confirmationOrder.executionStats.fillRatePct, 1) }}</td>
                    <td>{{ integer(focusedFamilyRow.confirmationOrder.metrics.sampleCount) }}</td>
                    <td :class="metricTone(focusedFamilyRow.confirmationOrder.metrics.avgReturnPct)"><b>{{ signedPct(focusedFamilyRow.confirmationOrder.metrics.avgReturnPct) }}</b></td>
                    <td>{{ cleanPf(focusedFamilyRow.confirmationOrder.metrics.profitFactorLabel) }}</td>
                    <td :class="metricTone(focusedFamilyRow.confirmationOrder.metrics.dailyTStat)">
                      {{ focusedFamilyRow.confirmationOrder.metrics.dailyTStat != null ? `${focusedFamilyRow.confirmationOrder.metrics.dailyTStat > 0 ? "+" : ""}${number(focusedFamilyRow.confirmationOrder.metrics.dailyTStat, 2)}` : "-" }}
                    </td>
                    <td class="negative">{{ pct(focusedFamilyRow.confirmationOrder.metrics.sleeveMaxDrawdownPct) }}</td>
                    <td :class="metricTone(focusedFamilyRow.confirmationOrder.executionStats.slip30AvgReturnPct)">
                      {{ signedPct(focusedFamilyRow.confirmationOrder.executionStats.slip30AvgReturnPct) }}
                    </td>
                    <td :class="metricTone(focusedFamilyRow.confirmationOrder.executionStats.evPerSignalPct)">
                      {{ signedPct(focusedFamilyRow.confirmationOrder.executionStats.evPerSignalPct) }}
                    </td>
                    <td :class="metricTone(focusedFamilyRow.confirmationOrder.executionStats.missedSignalsOpenAvgPct)">
                      {{ signedPct(focusedFamilyRow.confirmationOrder.executionStats.missedSignalsOpenAvgPct) }}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <!-- Deep Quant Diagnostics (Collapsible) -->
          <details class="ui-disclosure detail-fold">
            <summary>
              <span>進階統計與成本壓力明細</span>
              <span v-if="focusedFamilyRow.latestTest?.selectedStrategyId" class="fold-meta num">
                最新選用：{{ focusedFamilyRow.latestTest.selectedStrategyId }}
              </span>
            </summary>
            <div class="ui-disclosure__body">
              <div class="detail-metrics-grid num">
                <div>
                  <span>成本壓力測試 (+0.20%)</span>
                  <strong v-if="focusedFamilyRow.stressed" :class="metricTone(focusedFamilyRow.stressed.avgReturnPct)">
                    {{ signedPct(focusedFamilyRow.stressed.avgReturnPct) }}
                  </strong>
                  <strong v-else class="muted">不適用</strong>
                  <small v-if="focusedFamilyRow.stressed">
                    壓力後 PF {{ focusedFamilyRow.stressed.profitFactorLabel }} · 勝率 {{ pct(focusedFamilyRow.stressed.winRatePct) }}
                  </small>
                  <small v-else>避跌效益非實際多空交易</small>
                </div>
                <div>
                  <span>勝敗結構 / Wilson 95% CI</span>
                  <strong>{{ interval(focusedFamilyRow.metrics.winRateCi95) }}</strong>
                  <small v-if="focusedFamilyRow.metrics.avgWinPct != null && focusedFamilyRow.metrics.avgLossPct != null">
                    勝均 {{ signedPct(focusedFamilyRow.metrics.avgWinPct) }} · 敗均 {{ signedPct(focusedFamilyRow.metrics.avgLossPct) }}
                  </small>
                  <small v-else>勝率 95% 信賴區間</small>
                </div>
                <div>
                  <span>盤中波動與群組回落</span>
                  <strong class="negative">群組 {{ pct(focusedFamilyRow.metrics.maxDrawdownPct) }}</strong>
                  <small v-if="focusedFamilyRow.metrics.avgMaePct != null && focusedFamilyRow.metrics.avgMfePct != null">
                    MAE {{ pct(focusedFamilyRow.metrics.avgMaePct) }} / MFE {{ signedPct(focusedFamilyRow.metrics.avgMfePct) }}
                  </small>
                  <small v-else>等權出場日重疊群組回落</small>
                </div>
                <div :title="focusedFamilyRow.metrics.dailyTStat != null ? '以出場日群聚校正（exit-date cluster-robust）之樣本外平均報酬 t 統計量' : undefined">
                  <span>{{ focusedFamilyRow.metrics.dailyTStat != null ? "群聚穩健 t 值 / 持有期" : "統計與持有期" }}</span>
                  <strong :class="focusedFamilyRow.metrics.dailyTStat != null ? metricTone(focusedFamilyRow.metrics.dailyTStat) : ''">
                    <template v-if="focusedFamilyRow.metrics.dailyTStat != null">
                      t = {{ focusedFamilyRow.metrics.dailyTStat > 0 ? "+" : "" }}{{ number(focusedFamilyRow.metrics.dailyTStat, 2) }}
                    </template>
                    <template v-else>n = {{ integer(focusedFamilyRow.metrics.sampleCount) }}</template>
                  </strong>
                  <small>
                    <template v-if="focusedFamilyRow.metrics.avgHoldingDays != null">平均持有 {{ number(focusedFamilyRow.metrics.avgHoldingDays, 1) }} 日</template>
                    <template v-if="focusedFamilyRow.metrics.exitDayCount != null"> · {{ integer(focusedFamilyRow.metrics.exitDayCount) }} 出場日</template>
                  </small>
                </div>
              </div>
            </div>
          </details>

          <!-- Walk-Forward Year-by-Year Selection Audit -->
          <details v-if="focusedFamilyRow.selections.length" class="ui-disclosure detail-fold" open>
            <summary>
              <span>Walk-Forward 逐年選模軌跡（{{ focusedFamilyRow.selections.length }} 年）</span>
              <span class="fold-meta">對照訓練期 (IS) 與次年測試 (OOS)</span>
            </summary>
            <div class="ui-disclosure__body">
              <div class="table-wrap">
                <table class="compact-table num">
                  <thead>
                    <tr>
                      <th>測試年</th>
                      <th>訓練選出版本</th>
                      <th>訓練期 IS（樣本 / 淨均）</th>
                      <th>測試 n</th>
                      <th>測試年 OOS {{ focusedFamilyRow.direction === "avoid" ? "避跌效益" : "淨平均" }}</th>
                      <th>勝率</th>
                      <th>PF</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="fold in focusedFamilyRow.selections" :key="fold.year" :class="{ muted: !fold.selectedStrategyId }">
                      <td><b>{{ fold.year }}</b></td>
                      <td>
                        <span v-if="fold.selectedStrategyId" class="code-tag">{{ fold.selectedStrategyId }}</span>
                        <span v-else class="muted">{{ foldReasonLabel(fold.reason) }}</span>
                      </td>
                      <td>
                        <template v-if="fold.training && fold.selectedStrategyId">
                          {{ integer(fold.training.sampleCount) }} 筆 ·
                          <span :class="metricTone(fold.training.avgReturnPct)">{{ signedPct(fold.training.avgReturnPct) }}</span>
                        </template>
                        <span v-else class="muted">-</span>
                      </td>
                      <td>{{ fold.selectedStrategyId ? integer(fold.test?.sampleCount) : "-" }}</td>
                      <td>
                        <div v-if="fold.selectedStrategyId && fold.test?.avgReturnPct != null" class="bar-cell">
                          <b :class="metricTone(fold.test.avgReturnPct)">{{ signedPct(fold.test.avgReturnPct) }}</b>
                          <span class="mini-bar-track" aria-hidden="true">
                            <i :class="['mini-bar-fill', metricTone(fold.test.avgReturnPct)]" :style="{ width: returnBarWidth(fold.test.avgReturnPct) }"></i>
                          </span>
                        </div>
                        <span v-else class="muted">-</span>
                      </td>
                      <td>{{ fold.selectedStrategyId ? pct(fold.test?.winRatePct) : "-" }}</td>
                      <td>{{ fold.selectedStrategyId ? cleanPf(fold.test?.profitFactorLabel) : "-" }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </details>

          <!-- Optional OOS Regime & Exit Breakdown (Collapsed to avoid duplicating Tab 3) -->
          <details v-if="focusedFamilyRow.byRegime.length || focusedFamilyRow.exitBreakdown.length" class="ui-disclosure detail-fold">
            <summary>
              <span>樣本外盤勢與出場原因分布</span>
              <span class="fold-meta">目前盤勢：{{ regimeLabel(payload.regime?.regime) }}</span>
            </summary>
            <div class="ui-disclosure__body">
              <div class="oos-extras-grid">
                <div v-if="focusedFamilyRow.byRegime.length" class="sub-section">
                  <h4>樣本外盤勢分解</h4>
                  <div class="table-wrap">
                    <table class="compact-table num">
                      <thead>
                        <tr>
                          <th>盤勢</th>
                          <th>樣本</th>
                          <th>{{ focusedFamilyRow.direction === "avoid" ? "避跌效益" : "淨平均" }}</th>
                          <th>勝率</th>
                          <th>PF</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr
                          v-for="row in focusedFamilyRow.byRegime"
                          :key="row.regime"
                          :class="{ 'current-regime-row': row.regime === payload.regime?.regime }"
                        >
                          <td>
                            {{ regimeLabel(row.regime) }}
                            <span v-if="row.regime === payload.regime?.regime" class="now-pill">目前</span>
                          </td>
                          <td>{{ integer(row.sample_count) }}</td>
                          <td :class="metricTone(row.avg_return_pct)"><b>{{ signedPct(row.avg_return_pct) }}</b></td>
                          <td>{{ pct(row.win_rate_pct) }}</td>
                          <td>{{ profitFactor(row) }}</td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </div>

                <div v-if="focusedFamilyRow.exitBreakdown.length" class="sub-section">
                  <h4>樣本外出場原因分布</h4>
                  <div class="exit-breakdown-list num">
                    <div v-for="eb in focusedFamilyRow.exitBreakdown" :key="eb.reason" class="exit-breakdown-item">
                      <div class="eb-top">
                        <strong>{{ eb.label }}</strong>
                        <span>{{ integer(eb.count) }} 筆（{{ pct(eb.sharePct) }}）</span>
                      </div>
                      <div class="eb-bar-wrap">
                        <span class="eb-bar-track"><i class="eb-bar-fill" :style="{ width: `${Math.min(100, Math.max(0, eb.sharePct || 0))}%` }"></i></span>
                        <b :class="metricTone(eb.avgReturnPct)">{{ signedPct(eb.avgReturnPct) }}</b>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </details>
        </article>

        <!-- Whole-history variant comparison table (Collapsed by default so users don't mistake IS+OOS for actionable OOS) -->
        <details class="card ui-disclosure variants-disclosure">
          <summary>
            <span>全期版本診斷對照（{{ (payload.variants || []).length }} 個預先定義版本）</span>
            <span class="fold-meta">含訓練期・僅供規則比較</span>
          </summary>
          <div class="ui-disclosure__body variants-body">
            <div class="table-head">
              <p class="muted">全期結果僅用於基線與條件版本對照；是否可執行請以上方樣本外門檻為準。</p>
              <div class="evidence-controls">
                <label>篩選家族
                  <select v-model="variantFamilyFilter">
                    <option value="">全部家族（{{ (payload.variants || []).length }} 版本）</option>
                    <option v-for="family in availableFamilies" :key="family" :value="family">{{ familyLabel(family) }}</option>
                  </select>
                </label>
              </div>
            </div>
            <div class="table-wrap">
              <table class="variants-table num">
                <thead>
                  <tr>
                    <th>策略版本</th>
                    <th>類型 / 出場規則</th>
                    <th>持有</th>
                    <th>樣本</th>
                    <th>淨平均／避跌</th>
                    <th>勝率（95% CI）</th>
                    <th>PF</th>
                    <th>回落</th>
                    <th>近 12 月</th>
                    <th>穩定度</th>
                    <th>分解</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in filteredVariants" :key="item.id" :class="{ 'active-variant-row': activeSelectedVariantIds.has(item.id) }">
                    <td>
                      <div class="variant-name-cell">
                        <strong>{{ item.label }}</strong>
                        <span v-if="activeSelectedVariantIds.has(item.id)" class="oos-pick-pill">最新 OOS 選用</span>
                      </div>
                      <small>{{ familyLabel(item.family) }} · {{ item.id }}</small>
                    </td>
                    <td>
                      <span :class="['variant-badge', item.optimized && 'optimized']">{{ variantKindLabel(item) }}</span>
                      <small>{{ exitPolicyLabel(item.exit_policy) }}</small>
                    </td>
                    <td>
                      {{ item.primary_horizon_days }} 日
                      <small v-if="item.exit_policy === 'time_or_emergency_stop'">災難停損 {{ pct(item.emergency_stop_pct) }}</small>
                      <small v-else-if="item.exit_policy === 'avoidance_horizon'">固定觀察期，不放空</small>
                      <small v-else-if="finite(item.stop_pct) != null">停損 {{ pct(item.stop_pct) }} / 目標 {{ pct(item.fixed_target_pct) }}</small>
                    </td>
                    <td>{{ integer(item.metrics?.sample_count) }}</td>
                    <td :class="metricTone(item.metrics?.avg_return_pct)"><b>{{ signedPct(item.metrics?.avg_return_pct) }}</b></td>
                    <td>{{ pct(item.metrics?.win_rate_pct) }} <small>{{ interval(item.metrics?.win_rate_ci95) }}</small></td>
                    <td>{{ profitFactor(item.metrics) }}</td>
                    <td class="negative">
                      <template v-if="finite(item.metrics?.sleeve_max_drawdown_pct) != null">
                        {{ pct(item.metrics.sleeve_max_drawdown_pct) }}
                        <small>分槽</small>
                      </template>
                      <template v-else>
                        {{ pct(item.metrics?.p10_return_pct ?? item.metrics?.max_drawdown_pct) }}
                        <small>{{ finite(item.metrics?.p10_return_pct) != null ? "P10" : "群組" }}</small>
                      </template>
                    </td>
                    <td :class="metricTone(item.recent_12m?.avg_return_pct)">
                      {{ signedPct(item.recent_12m?.avg_return_pct) }}
                      <small>n={{ integer(item.recent_12m?.sample_count) }}</small>
                    </td>
                    <td>{{ item.metrics?.stability_grade || "-" }}</td>
                    <td>
                      <button type="button" class="mini-action" @click="inspectVariantBreakdown(item.id)">診斷</button>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </details>
      </section>

      <!-- ===================== TAB 3: 逐年／盤勢 ===================== -->
      <section v-else-if="tab === 'breakdowns'" class="breakdown-panel">
        <div class="card breakdown-picker">
          <div class="mode-switch" role="group" aria-label="分解模式">
            <button
              type="button"
              class="secondary"
              :class="{ active: breakdownMode === 'oos' }"
              @click="breakdownMode = 'oos'"
            >
              家族樣本外 (OOS)
            </button>
            <button
              type="button"
              class="secondary"
              :class="{ active: breakdownMode === 'variant' }"
              @click="breakdownMode = 'variant'"
            >
              單一版本全期診斷
            </button>
          </div>

          <label v-if="breakdownMode === 'oos'">檢視家族
            <select v-model="breakdownFamily">
              <option v-for="row in allEvidenceRows" :key="row.family" :value="row.family">
                {{ row.label }}（{{ gateBadgeLabel(row) }}）
              </option>
            </select>
          </label>
          <label v-else>檢視版本
            <select v-model="selectedVariantId">
              <optgroup v-for="group in variantsByFamily" :key="group.family" :label="group.label">
                <option v-for="item in group.items" :key="item.id" :value="item.id">
                  {{ item.label }}（{{ variantKindLabel(item) }}）
                </option>
              </optgroup>
            </select>
          </label>

          <span class="regime-chip">目前盤勢：<b>{{ regimeLabel(payload.regime?.regime) }}</b></span>
        </div>

        <!-- Mode A: Family OOS Breakdown -->
        <template v-if="breakdownMode === 'oos' && breakdownFamilyRow">
          <div class="breakdown-grid">
            <div class="card table-card">
              <h3>{{ breakdownFamilyRow.label }} · 樣本外逐年選模</h3>
              <div class="table-wrap">
                <table class="compact-table num">
                  <thead>
                    <tr>
                      <th>測試年</th>
                      <th>選出版本</th>
                      <th>訓練 IS</th>
                      <th>OOS 樣本</th>
                      <th>{{ breakdownFamilyRow.direction === "avoid" ? "避跌效益" : "OOS 淨平均" }}</th>
                      <th>勝率</th>
                      <th>PF</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="fold in breakdownFamilyRow.selections" :key="fold.year" :class="{ muted: !fold.selectedStrategyId }">
                      <td><b>{{ fold.year }}</b></td>
                      <td>
                        <span v-if="fold.selectedStrategyId" class="code-tag">{{ fold.selectedStrategyId }}</span>
                        <span v-else>{{ foldReasonLabel(fold.reason) }}</span>
                      </td>
                      <td :class="metricTone(fold.training?.avgReturnPct)">
                        {{ fold.selectedStrategyId ? signedPct(fold.training?.avgReturnPct) : "-" }}
                      </td>
                      <td>{{ fold.selectedStrategyId ? integer(fold.test?.sampleCount) : "-" }}</td>
                      <td :class="metricTone(fold.test?.avgReturnPct)">
                        <b>{{ fold.selectedStrategyId ? signedPct(fold.test?.avgReturnPct) : "-" }}</b>
                      </td>
                      <td>{{ fold.selectedStrategyId ? pct(fold.test?.winRatePct) : "-" }}</td>
                      <td>{{ fold.selectedStrategyId ? cleanPf(fold.test?.profitFactorLabel) : "-" }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            <div class="card table-card">
              <h3>{{ breakdownFamilyRow.label }} · 樣本外盤勢分解</h3>
              <div v-if="breakdownFamilyRow.byRegime.length" class="table-wrap">
                <table class="compact-table num">
                  <thead>
                    <tr>
                      <th>盤勢</th>
                      <th>樣本</th>
                      <th>{{ breakdownFamilyRow.direction === "avoid" ? "避跌效益" : "淨平均" }}</th>
                      <th>勝率</th>
                      <th>PF</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="row in breakdownFamilyRow.byRegime"
                      :key="row.regime"
                      :class="{ 'current-regime-row': row.regime === payload.regime?.regime }"
                    >
                      <td>
                        {{ regimeLabel(row.regime) }}
                        <span v-if="row.regime === payload.regime?.regime" class="now-pill">目前</span>
                      </td>
                      <td>{{ integer(row.sample_count) }}</td>
                      <td :class="metricTone(row.avg_return_pct)"><b>{{ signedPct(row.avg_return_pct) }}</b></td>
                      <td>{{ pct(row.win_rate_pct) }}</td>
                      <td>{{ profitFactor(row) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div v-else class="empty-subnote">
                <p class="muted">目前無家族級樣本外盤勢切片，可切換檢視最新選用版本的全期盤勢。</p>
                <button
                  v-if="breakdownFamilyRow.latestTest?.selectedStrategyId"
                  type="button"
                  class="secondary mini-btn"
                  @click="inspectVariantBreakdown(breakdownFamilyRow.latestTest.selectedStrategyId)"
                >
                  檢視 {{ breakdownFamilyRow.latestTest.selectedStrategyId }} 盤勢 →
                </button>
              </div>
            </div>
          </div>

          <div v-if="breakdownFamilyRow.exitBreakdown.length" class="card">
            <h3>{{ breakdownFamilyRow.label }} · 樣本外出場原因分布</h3>
            <div class="exit-breakdown-list num">
              <div v-for="eb in breakdownFamilyRow.exitBreakdown" :key="eb.reason" class="exit-breakdown-item">
                <div class="eb-top">
                  <strong>{{ eb.label }}</strong>
                  <span>{{ integer(eb.count) }} 筆（{{ pct(eb.sharePct) }}）</span>
                </div>
                <div class="eb-bar-wrap">
                  <span class="eb-bar-track"><i class="eb-bar-fill" :style="{ width: `${Math.min(100, Math.max(0, eb.sharePct || 0))}%` }"></i></span>
                  <b :class="metricTone(eb.avgReturnPct)">{{ signedPct(eb.avgReturnPct) }}</b>
                </div>
              </div>
            </div>
          </div>
        </template>

        <!-- Mode B: Variant Whole-History Diagnostic Breakdown -->
        <template v-else-if="selectedVariant">
          <div v-if="selectedVariant.description" class="card variant-desc-card">
            <div class="variant-desc-head">
              <strong>{{ selectedVariant.label }}</strong>
              <span class="code-tag">{{ selectedVariant.id }}</span>
              <span class="variant-badge" :class="{ optimized: selectedVariant.optimized }">{{ variantKindLabel(selectedVariant) }}</span>
              <span class="muted">{{ exitPolicyLabel(selectedVariant.exit_policy) }} · 主要持有 {{ selectedVariant.primary_horizon_days }} 日</span>
            </div>
            <p class="muted">{{ selectedVariant.description }}</p>
          </div>

          <div class="breakdown-grid">
            <div class="card table-card">
              <h3>逐年結果（全期診斷）</h3>
              <div class="table-wrap">
                <table class="compact-table num">
                  <thead>
                    <tr>
                      <th>年度</th>
                      <th>樣本</th>
                      <th>{{ selectedVariant.direction === "avoid" ? "避跌效益" : "淨平均" }}</th>
                      <th>勝率</th>
                      <th>PF</th>
                      <th>回落</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in selectedVariant.by_year || []" :key="row.year">
                      <td><b>{{ row.year }}</b></td>
                      <td>{{ integer(row.sample_count) }}</td>
                      <td :class="metricTone(row.avg_return_pct)"><b>{{ signedPct(row.avg_return_pct) }}</b></td>
                      <td>{{ pct(row.win_rate_pct) }}</td>
                      <td>{{ profitFactor(row) }}</td>
                      <td class="negative">{{ pct(row.sleeve_max_drawdown_pct ?? row.max_drawdown_pct) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
            <div class="card table-card">
              <h3>盤勢分解（全期診斷）</h3>
              <div class="table-wrap">
                <table class="compact-table num">
                  <thead>
                    <tr>
                      <th>盤勢</th>
                      <th>樣本</th>
                      <th>{{ selectedVariant.direction === "avoid" ? "避跌效益" : "淨平均" }}</th>
                      <th>勝率</th>
                      <th>PF</th>
                      <th>回落</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="row in sortedSelectedVariantRegimes"
                      :key="row.regime"
                      :class="{ 'current-regime-row': row.regime === payload.regime?.regime }"
                    >
                      <td>
                        {{ regimeLabel(row.regime) }}
                        <span v-if="row.regime === payload.regime?.regime" class="now-pill">目前</span>
                      </td>
                      <td>{{ integer(row.sample_count) }}</td>
                      <td :class="metricTone(row.avg_return_pct)"><b>{{ signedPct(row.avg_return_pct) }}</b></td>
                      <td>{{ pct(row.win_rate_pct) }}</td>
                      <td>{{ profitFactor(row) }}</td>
                      <td class="negative">{{ pct(row.sleeve_max_drawdown_pct ?? row.max_drawdown_pct) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>

          <div class="card horizon-card">
            <div class="sub-head">
              <h3>持有期敏感度（1d → 20d）</h3>
              <span class="muted">主評估持有期：{{ selectedVariant.primary_horizon_days }} 日</span>
            </div>
            <div class="horizon-grid num">
              <div
                v-for="entry in sortedSelectedVariantHorizons"
                :key="entry.horizon"
                :class="{ 'primary-horizon': entry.days === selectedVariant.primary_horizon_days }"
              >
                <span>
                  {{ entry.horizon }}
                  <em v-if="entry.days === selectedVariant.primary_horizon_days" class="now-pill">主評估</em>
                </span>
                <strong :class="metricTone(entry.metrics.avg_return_pct)">{{ signedPct(entry.metrics.avg_return_pct) }}</strong>
                <small>勝率 {{ pct(entry.metrics.win_rate_pct) }} · PF {{ profitFactor(entry.metrics) }}</small>
                <small>n={{ integer(entry.metrics.sample_count) }}</small>
              </div>
            </div>
          </div>
        </template>
      </section>

      <!-- ===================== TAB 4: 方法與限制 ===================== -->
      <section v-else class="method-panel">
        <div class="card cost-card">
          <h3>回測執行與交易成本</h3>
          <div class="method-grid num">
            <div>
              <span>訊號時間</span>
              <strong>第 t 日收盤後</strong>
              <small>不使用未完成當日資料</small>
            </div>
            <div>
              <span>進場時間</span>
              <strong>次一交易日開盤</strong>
              <small>漲跌停鎖死自動略過</small>
            </div>
            <div>
              <span>完整來回成本</span>
              <strong>{{ costSummary?.totalRoundTripPct != null ? `${number(costSummary.totalRoundTripPct, 3)}%` : pct(payload.methodology?.costs?.round_trip_explicit_cost_pct) }}</strong>
              <small v-if="costSummary">
                手續費＋稅 {{ number(costSummary.explicitPct, 3) }}% ＋ 雙邊滑價 {{ number(costSummary.roundTripSlippagePct, 2) }}%
              </small>
            </div>
            <div>
              <span>樣本外執行門檻</span>
              <strong>n ≥ 30 · 淨均 &gt; 0% · PF &gt; 1.0</strong>
              <small>同根先計停損 · 壓力測試 +0.20%</small>
            </div>
          </div>

          <div v-if="exitPolicyItems.length" class="policy-list">
            <div v-for="pol in exitPolicyItems" :key="pol.id" class="policy-item">
              <strong>{{ pol.label }}</strong>
              <p>{{ pol.description }}</p>
            </div>
          </div>

          <div v-if="payload.methodology?.confirmation_order" class="confirmation-method-box">
            <strong>隔日轉強確認觸價買單（停損限價 +1%～+3%）與為何不提供低接限價單</strong>
            <p>
              經 10 年全市場 Point-in-Time 回測驗證，被動低接限價單（掛平盤、-1%／-2%、MA5 或 3 日拉回）在所有順勢家族皆因逆向選擇（漏掉大漲贏家、100% 承接轉弱股）顯著落後隔日開盤，因此系統不提供低接掛單價。
              反之，針對已驗證具正面過濾效益之家族（年度高點附近、月線回檔、Signed-volume 量價延續），系統並列提供預先宣告之「隔日停損限價單」：以官方升降單位取整，觸價啟動為昨收 +1% 無條件進位、最高限價為昨收 +3% 無條件捨去，限次一交易日有效，回測計入買方 15 bps（另附 30 bps 重滑價壓力測試）與賣方 10 bps 滑價，且盤中成交當日仍保守計停損、不偷看當日高點。
            </p>
          </div>
        </div>

        <div class="card cost-card">
          <h3>資料覆蓋範圍</h3>
          <div class="method-grid coverage-grid num">
            <div>
              <span>回測股票數</span>
              <strong>{{ integer(payload.coverage?.stocks) }} 檔</strong>
              <small>最長 {{ integer(payload.coverage?.evaluation_years) }} 年 · K 線 {{ integer(payload.coverage?.kline_rows) }} 筆</small>
            </div>
            <div>
              <span>五年基線（1,280 根）</span>
              <strong>{{ integer(payload.coverage?.stocks_with_1280_bars ?? payload.coverage?.stocks_with_1200_bars) }} 檔</strong>
              <small>未滿基線 {{ integer(payload.coverage?.underfilled_or_recent_listings) }} · 十年級 {{ integer(payload.coverage?.stocks_with_2400_bars) }}</small>
            </div>
            <div>
              <span>分點 {{ payload.coverage?.branch?.target_trading_days || 60 }} 日達標</span>
              <strong>{{ integer(payload.coverage?.branch?.stocks_with_target_days ?? payload.coverage?.branch?.stocks_with_60_days) }} 檔</strong>
              <small>個股中位 {{ number(payload.coverage?.branch?.median_stock_days, 1) }} 日 · 最新 {{ payload.coverage?.branch?.last_date || "-" }}</small>
            </div>
            <div>
              <span>法人近期覆蓋</span>
              <strong>{{ integer(payload.coverage?.institutional?.trading_days) }} 日</strong>
              <small>{{ integer(payload.coverage?.institutional?.stocks) }} 檔 · {{ payload.coverage?.institutional?.last_date || "-" }}</small>
            </div>
          </div>

          <details v-if="payload.coverage?.skipped_trades || payload.coverage?.research_quality" class="ui-disclosure detail-fold">
            <summary>
              <span>資料品質隔離與自動排除統計</span>
              <span v-if="totalSkippedTrades != null" class="fold-meta num">略過 {{ integer(totalSkippedTrades) }} 筆</span>
            </summary>
            <div class="ui-disclosure__body">
              <div class="quality-telemetry num">
                <div v-if="payload.coverage?.research_quality">
                  <span>研究品質分段隔離</span>
                  <strong>目前隔離 {{ integer(payload.coverage.research_quality.current_quarantined_stocks) }} 檔</strong>
                  <small>
                    價格斷層 {{ integer(payload.coverage.research_quality.discontinuity_rows) }} 筆 · 斷層後不足 20 根 {{ integer(payload.coverage.research_quality.post_discontinuity_current_stocks) }} 檔 · 報價落後 {{ integer(payload.coverage.research_quality.stale_current_stocks) }} 檔
                  </small>
                </div>
                <div v-if="payload.coverage?.skipped_trades">
                  <span>回測自動排除交易</span>
                  <strong>略過 {{ integer(totalSkippedTrades) }} 筆</strong>
                  <small>
                    漲跌停鎖死 {{ integer(payload.coverage.skipped_trades.limit_locked) }} · 品質隔離 {{ integer(payload.coverage.skipped_trades.research_quality_quarantine) }} · 未來 K 線不足 {{ integer(payload.coverage.skipped_trades.insufficient_future) }} · 無效開盤 {{ integer(payload.coverage.skipped_trades.invalid_entry) }}
                  </small>
                </div>
              </div>
            </div>
          </details>
        </div>

        <div class="card">
          <h3>資料邊界與限制</h3>
          <ul class="limitation-list">
            <li v-for="item in payload.limitations || []" :key="item">{{ item }}</li>
          </ul>
          <p v-if="payload.coverage?.branch_note" class="branch-note">{{ payload.coverage.branch_note }}</p>
        </div>

        <details v-if="(payload.sources || []).length" class="card ui-disclosure variants-disclosure">
          <summary>
            <span>公開方法參考來源（{{ payload.sources.length }} 項）</span>
            <span class="fold-meta">獨立實作・本專案資料重算</span>
          </summary>
          <div class="ui-disclosure__body">
            <p class="muted source-caption">僅獨立實作公開概念，未複製付費資料或宣稱作者授權；網站數字均由本專案資料重算。</p>
            <div class="source-list">
              <a
                v-for="(source, index) in payload.sources"
                :key="`${source.url}-${index}`"
                :href="source.url"
                target="_blank"
                rel="noreferrer"
              >
                {{ sourceRole(source.role) }}
              </a>
            </div>
          </div>
        </details>
      </section>
    </template>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, shallowRef, watch } from "vue";
import { useRoute } from "vue-router";
import { cachedFetch, fetchJson, fetchStaticManifest, isStaticApiMode } from "../stores/apiCache";
import FactorStateBadges from "../components/FactorStateBadges.vue";
import {
  assessStrategyDecisionDate,
  normalizeIsoDate,
  resolveManifestKlineDate,
} from "../models/chartModel.js";
import {
  buildStockSignalMap,
  buildStrategyEvidence,
  computeCostSummary,
  describeMarketView,
  effectiveStrategyDecision,
  evidenceNumber,
  filterAndSortSignals,
  formatGateReason,
  formatProfitFactor,
  hasExecutableConfirmationOrder,
  hasExecutableTradePlan,
  isStressFragile,
  isStressThin,
  marketDriverLabel as resolveMarketDriverLabel,
  selectMarketViewDrivers,
  signalDirection,
  sortHorizonEntries,
  sortRegimeRows,
  strategyDecisionLabel,
  strategyExitPolicyDescription,
  strategyExitPolicyLabel,
  strategyFamilyLabel,
  strategyRegimeLabel,
} from "../models/strategyEvidenceModel.js";

const route = useRoute();
const loading = ref(false);
const error = ref("");
const payload = shallowRef(null);
const manifest = shallowRef(null);
const tab = ref("signals");

// Tab 1 (Signals) state
const signalBucket = ref("all");
const signalFamily = ref("");
const signalDecision = ref("");
const signalDirectionFilter = ref("");
const signalSort = ref("priority");
const signalQuery = ref("");
const signalChipOnly = ref(false);
const signalLiquidOnly = ref(false);
const signalLimit = ref(36);

// Tab 2 (Validation) state
const evidenceOnly = ref(false);
const evidenceSort = ref("stress");
const focusedFamily = ref("");
const variantFamilyFilter = ref("");

// Tab 3 (Breakdowns) state
const breakdownMode = ref("oos");
const breakdownFamily = ref("");
const selectedVariantId = ref("");

const ready = computed(() => payload.value?.status === "ready");
const manifestKlineDate = computed(() => resolveManifestKlineDate(manifest.value));
const strategySnapshotDate = computed(() => normalizeIsoDate(payload.value?.as_of));
const isSnapshotHistorical = computed(() => Boolean(
  manifestKlineDate.value && strategySnapshotDate.value && manifestKlineDate.value > strategySnapshotDate.value
));
const signalDateContext = computed(() => ({
  latestKlineDate: manifestKlineDate.value,
  payloadAsOf: payload.value?.as_of || null,
}));
const allSignals = computed(() => Array.isArray(payload.value?.current_signals) ? payload.value.current_signals : []);
const stockSignalMap = computed(() => buildStockSignalMap(allSignals.value));
const uniqueSignalStocksCount = computed(() => stockSignalMap.value.size);
const hasTurnoverData = computed(() =>
  allSignals.value.some((item) => finite(item?.technical?.median_turnover_20d_million) != null)
);

const availableFamilies = computed(() => {
  const fromFamilies = (payload.value?.families || []).map((item) => item.family).filter(Boolean);
  const fromVariants = (payload.value?.variants || []).map((item) => item.family).filter(Boolean);
  return [...new Set([...fromFamilies, ...fromVariants])];
});

const actionableFamilyCount = computed(() => Number(payload.value?.evidence_policy?.actionable_family_count || 0));
const actionableLongCount = computed(() => Number(payload.value?.evidence_policy?.actionable_long_family_count || 0));
const actionableAvoidCount = computed(() => Number(payload.value?.evidence_policy?.actionable_avoid_family_count || 0));

const allEvidence = computed(() => buildStrategyEvidence(payload.value, { evidenceOnly: false, sortBy: evidenceSort.value }));
const researchEvidence = computed(() => buildStrategyEvidence(payload.value, { evidenceOnly: evidenceOnly.value, sortBy: evidenceSort.value }));
const allEvidenceRows = computed(() => [...allEvidence.value.long, ...allEvidence.value.avoid]);
const stressSolidLongCount = computed(() =>
  allEvidence.value.long.filter((row) => row.actionable === true && !isStressFragile(row)).length
);

const tabs = computed(() => [
  { id: "signals", label: isSnapshotHistorical.value ? "歷史訊號" : "今日決策", badge: ready.value ? payload.value.current_count : null },
  { id: "validation", label: "樣本外驗證", badge: ready.value ? `${actionableFamilyCount.value}/${(payload.value?.families || []).length}` : null },
  { id: "breakdowns", label: "逐年／盤勢", badge: null },
  { id: "method", label: "方法與限制", badge: null },
]);

const signalCounts = computed(() => {
  let actionable = 0;
  let tradePlan = 0;
  let confirmationOrder = 0;
  let watchOpen = 0;
  let chipWait = 0;
  let integratedWait = 0;
  let avoid = 0;
  let researchOnly = 0;
  let exitAlert = 0;
  const ctx = signalDateContext.value;
  for (const item of allSignals.value) {
    const isAct = item?.evidence_gate?.actionable === true;
    const effDecision = effectiveDecision(item);
    if (isAct) actionable += 1;
    else researchOnly += 1;
    if (hasExecutableTradePlan(item, ctx)) tradePlan += 1;
    if (hasExecutableConfirmationOrder(item, ctx)) confirmationOrder += 1;
    if (isAct && effDecision === "wait_entry_open") watchOpen += 1;
    if (isAct && effDecision === "wait_chip_confirmation") chipWait += 1;
    if (isAct && effDecision === "wait_integrated_confirmation") integratedWait += 1;
    if (isAct && effDecision === "avoid_or_reduce") avoid += 1;
    if (item?.exit_alert?.triggered) exitAlert += 1;
  }
  let multiFamilyStocks = 0;
  for (const meta of stockSignalMap.value.values()) {
    if (meta.count >= 2) multiFamilyStocks += 1;
  }
  return {
    all: allSignals.value.length,
    actionable,
    tradePlan,
    confirmationOrder,
    watchOpen,
    chipWait,
    integratedWait,
    avoid,
    researchOnly,
    multiFamilyStocks,
    exitAlert,
  };
});

const signalCountsByFamily = computed(() => {
  const counts = Object.create(null);
  for (const item of allSignals.value) {
    if (!item?.family) continue;
    counts[item.family] = (counts[item.family] || 0) + 1;
  }
  return counts;
});

const signalBuckets = computed(() => {
  const c = signalCounts.value;
  const list = [
    { id: "all", label: "全部", count: c.all, tone: "" },
    { id: "trade_plan", label: "可執行計畫", count: c.tradePlan, tone: "tone-pass" },
  ];
  if (c.confirmationOrder > 0 || signalBucket.value === "confirmation_order") {
    list.push({ id: "confirmation_order", label: "可掛觸價買單", count: c.confirmationOrder, tone: "tone-pass" });
  }
  list.push(
    { id: "actionable", label: "門檻通過", count: c.actionable, tone: "tone-pass" },
    { id: "avoid", label: "出貨避開", count: c.avoid, tone: "tone-avoid" },
    { id: "research_only", label: "僅研究觀察", count: c.researchOnly, tone: "tone-muted" },
  );
  if (c.watchOpen > 0 || signalBucket.value === "watch_open") {
    list.push({ id: "watch_open", label: "待隔日開盤", count: c.watchOpen, tone: "tone-accent" });
  }
  if (c.chipWait > 0 || signalBucket.value === "chip_wait") {
    list.push({ id: "chip_wait", label: "待籌碼確認", count: c.chipWait, tone: "tone-warn" });
  }
  if (c.integratedWait > 0 || signalBucket.value === "integrated_wait") {
    list.push({ id: "integrated_wait", label: "待綜合確認", count: c.integratedWait, tone: "tone-warn" });
  }
  if (c.multiFamilyStocks > 0 || signalBucket.value === "multi_family") {
    list.push({ id: "multi_family", label: "多家族重疊", count: c.multiFamilyStocks, tone: "tone-accent" });
  }
  if (c.exitAlert > 0 || signalBucket.value === "exit_alert") {
    list.push({ id: "exit_alert", label: "主力投信同賣", count: c.exitAlert, tone: "tone-avoid" });
  }
  return list;
});

const parsedDirectionFilter = computed(() => {
  const raw = signalDirectionFilter.value;
  if (raw === "long" || raw === "avoid") return { direction: raw, stance: "" };
  if (raw === "stance:bullish") return { direction: "", stance: "bullish" };
  if (raw === "stance:bearish") return { direction: "", stance: "bearish" };
  return { direction: "", stance: "" };
});

const filteredSignals = computed(() =>
  filterAndSortSignals(allSignals.value, {
    bucket: signalBucket.value,
    family: signalFamily.value,
    decision: signalDecision.value,
    direction: parsedDirectionFilter.value.direction,
    stance: parsedDirectionFilter.value.stance,
    chipPassedOnly: signalChipOnly.value,
    minTurnoverMillion: signalLiquidOnly.value ? 20 : null,
    query: signalQuery.value,
    sortBy: signalSort.value,
    dateContext: signalDateContext.value,
  })
);
const filteredUniqueStockCount = computed(
  () => new Set(filteredSignals.value.map((s) => String(s?.stock_id || "").trim()).filter(Boolean)).size
);
const visibleSignals = computed(() => filteredSignals.value.slice(0, signalLimit.value));
const remainingSignalCount = computed(() => Math.max(0, filteredSignals.value.length - visibleSignals.value.length));
const advancedFilterCount = computed(() => (
  Number(Boolean(signalDecision.value))
  + Number(Boolean(signalDirectionFilter.value))
  + Number(signalChipOnly.value)
  + Number(signalLiquidOnly.value)
));
const hasActiveSignalFilter = computed(() => Boolean(
  signalBucket.value !== "all"
  || signalFamily.value
  || signalDecision.value
  || signalDirectionFilter.value
  || signalQuery.value
  || signalChipOnly.value
  || signalLiquidOnly.value
  || signalSort.value !== "priority"
));

watch(
  [signalBucket, signalFamily, signalDecision, signalDirectionFilter, signalQuery, signalChipOnly, signalLiquidOnly, signalSort],
  () => { signalLimit.value = 36; }
);

const focusedFamilyRow = computed(() => {
  const rows = allEvidenceRows.value;
  if (!rows.length) return null;
  return rows.find((row) => row.family === focusedFamily.value) || rows[0];
});

const breakdownFamilyRow = computed(() => {
  const rows = allEvidenceRows.value;
  if (!rows.length) return null;
  return rows.find((row) => row.family === breakdownFamily.value) || rows[0];
});

const activeSelectedVariantIds = computed(() => {
  const ids = new Set();
  for (const row of allEvidenceRows.value) {
    if (row.latestTest?.selectedStrategyId) ids.add(row.latestTest.selectedStrategyId);
  }
  return ids;
});

const filteredVariants = computed(() => {
  const list = payload.value?.variants || [];
  return variantFamilyFilter.value ? list.filter((item) => item.family === variantFamilyFilter.value) : list;
});

const variantsByFamily = computed(() => {
  const map = new Map();
  for (const item of payload.value?.variants || []) {
    if (!map.has(item.family)) map.set(item.family, { family: item.family, label: familyLabel(item.family), items: [] });
    map.get(item.family).items.push(item);
  }
  return [...map.values()];
});

const selectedVariant = computed(() =>
  (payload.value?.variants || []).find((item) => item.id === selectedVariantId.value) || null
);
const sortedSelectedVariantHorizons = computed(() => sortHorizonEntries(selectedVariant.value?.horizons));
const sortedSelectedVariantRegimes = computed(() => sortRegimeRows(selectedVariant.value?.by_regime));

const costSummary = computed(() => computeCostSummary(payload.value?.methodology?.costs));
const exitPolicyItems = computed(() => {
  const policies = payload.value?.methodology?.exit_policies;
  if (!policies || typeof policies !== "object") return [];
  return Object.entries(policies).map(([id, description]) => ({
    id,
    label: exitPolicyLabel(id),
    description: strategyExitPolicyDescription(id, description),
  }));
});
const totalSkippedTrades = computed(() => {
  const st = payload.value?.coverage?.skipped_trades;
  if (!st || typeof st !== "object") return null;
  return ["insufficient_future", "invalid_entry", "limit_locked", "research_quality_quarantine"]
    .reduce((sum, key) => sum + (finite(st[key]) || 0), 0);
});

function finite(value) { return evidenceNumber(value); }
function pct(value, digits = 2) { const n = finite(value); return n == null ? "-" : `${n.toFixed(digits)}%`; }
function signedPct(value, digits = 2) { const n = finite(value); return n == null ? "-" : `${n > 0 ? "+" : ""}${n.toFixed(digits)}%`; }
function ratioPct(value) { const n = finite(value); return n == null ? "-" : `${(n * 100).toFixed(1)}%`; }
function number(value, digits = 2) { const n = finite(value); return n == null ? "-" : n.toFixed(digits); }
function integer(value) { const n = finite(value); return n == null ? "-" : Math.round(n).toLocaleString(); }
function money(value) { const n = finite(value); return n == null ? "-" : n.toLocaleString("zh-TW", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
function range(values) { return Array.isArray(values) && values.length === 2 ? `${money(values[0])}–${money(values[1])}` : "等待條件"; }
function targets(values) { return Array.isArray(values) && values.length ? values.map(money).join(" / ") : "-"; }
function interval(values) { return Array.isArray(values) && values.length === 2 && values.every((v) => finite(v) != null) ? `${finite(values[0]).toFixed(1)}–${finite(values[1]).toFixed(1)}%` : "-"; }
function metricTone(value) { const n = finite(value); return n == null ? "muted" : n > 0 ? "positive" : n < 0 ? "negative" : ""; }
function twPriceTone(value) { const n = finite(value); return n == null ? "" : n > 0 ? "tw-up" : n < 0 ? "tw-down" : ""; }
function familyLabel(value) { return strategyFamilyLabel(value); }
function regimeLabel(value) { return strategyRegimeLabel(value); }
function exitPolicyLabel(value) { return strategyExitPolicyLabel(value); }
function cleanPf(label) { return !label || label === "未知" ? "-" : label; }
function formatYearRatio(pos, tot) { return pos == null || tot == null ? "-" : `${pos}/${tot}`; }
function formatTurnover(millions) {
  const n = finite(millions);
  if (n == null) return "-";
  if (n >= 100) return `${(n / 100).toFixed(2)} 億`;
  return `${n.toFixed(0)} 百萬`;
}
function ownLookup(table, key, fallback = "") {
  return typeof key === "string" && Object.hasOwn(table, key) ? table[key] : fallback;
}
function effectiveDecision(item) {
  return effectiveStrategyDecision(item);
}
function decisionLabel(value) {
  return strategyDecisionLabel(value, value || "觀察");
}
function chaseLabel(value) {
  return ownLookup({
    chase_allowed: "突破初段可分批評估",
    pullback_only: "以回檔條件為主",
    do_not_chase: "等待更合適的觸發條件",
  }, value, "等待確認");
}
function itemDateStatus(item) {
  return assessStrategyDecisionDate(item, signalDateContext.value);
}
function hasStrategyTradePlan(item) {
  return hasExecutableTradePlan(item, signalDateContext.value);
}
function hasConfirmationOrder(item) {
  return hasExecutableConfirmationOrder(item, signalDateContext.value);
}
function confirmationStopLabel(co) {
  const low = finite(co?.stop_price_at_trigger);
  const high = finite(co?.stop_price_at_cap);
  if (low != null && high != null) {
    return low === high ? money(low) : `${money(low)}–${money(high)}`;
  }
  if (low != null) return money(low);
  if (high != null) return money(high);
  return "-";
}
function marketViewMeta(view) {
  return describeMarketView(view);
}
function marketConfidenceLabel(value) { return ownLookup({ high: "高信心", medium: "中等信心", low: "低信心" }, value, "信心待補"); }
function marketViewDrivers(view) {
  return selectMarketViewDrivers(view, 3);
}
function marketDriverLabel(value) {
  return resolveMarketDriverLabel(value) || "方向因子";
}
function marketDriverSummary(driver) {
  const score = finite(driver?.score) ?? 0;
  return `${marketDriverLabel(driver?.id)} ${score > 0 ? "+" : ""}${score.toFixed(0)}`;
}
function marketDriverTooltip(driver) {
  const score = finite(driver?.score) ?? 0;
  const direction = score > 0 ? "偏多" : score < 0 ? "偏空" : "中性";
  return `${marketDriverLabel(driver?.id)}：${direction} ${score > 0 ? "+" : ""}${score.toFixed(0)}`;
}
function marketDriverClass(driver) {
  const score = finite(driver?.score) ?? 0;
  return score > 0 ? "bullish" : score < 0 ? "bearish" : "neutral";
}
function marketThemeOpportunity(view) {
  const driver = (view?.drivers || []).find((item) => item?.id === "theme_opportunity");
  if (!driver || (finite(driver.weight) ?? 0) <= 0 || String(driver.note || "").includes("suppressed")) return null;
  const themes = Array.isArray(driver?.themes) ? [...driver.themes] : [];
  return themes.sort((left, right) => (finite(right?.score) ?? 0) - (finite(left?.score) ?? 0))[0] || null;
}
function usesTimeExit(item) { return item?.exit?.policy === "time_or_emergency_stop"; }
function variantKindLabel(item) {
  if (item?.exit_policy === "time_or_emergency_stop") return "出場研究";
  if (item?.exit_policy === "avoidance_horizon") return item?.optimized ? "條件優化" : "避跌基線";
  return item?.optimized ? "條件優化" : "基線";
}
function marketThemeStatusLabel(value) {
  return ownLookup({
    confirmed_product_exposure: "已確認產品曝險",
    company_disclosed: "公司已揭露",
    qualification_and_ramp_watch: "驗證／放量觀察",
    market_narrative_watch: "市場題材觀察",
  }, value, "題材觀察");
}
function strategyWatchCondition(item) {
  const trigger = String(item?.entry?.trigger || "").trim();
  if (trigger) return trigger;
  return ownLookup({
    wait_chip_confirmation: "等待近期分點買超與集保集中條件同時確認。",
    wait_integrated_confirmation: "等待價格、估值與籌碼的綜合條件改善。",
    wait_backtest_evidence: "等待同策略的樣本外淨期望與獲利因子通過執行門檻。",
    wait_entry_open: "收盤後訊號已成立，等待隔日實際開盤價，再評估風險；今日沒有可執行價位。",
    avoid_or_reduce: "等待出貨警示解除，再重新檢查趨勢與籌碼。",
    wait_for_signal: "等待所選策略的價格與成交量條件成立。",
  }, effectiveDecision(item), "等待下一個可驗證的策略條件成立。");
}
function decisionTone(value) {
  return ownLookup({
    buy_on_confirmation: "decision-buy",
    wait_pullback: "decision-wait",
    wait_chip_confirmation: "decision-wait",
    wait_integrated_confirmation: "decision-wait",
    wait_backtest_evidence: "decision-wait",
    wait_entry_open: "decision-wait",
    avoid_or_reduce: "decision-avoid",
  }, value, "");
}
function profitFactor(metrics) {
  const label = formatProfitFactor(metrics);
  return label === "未知" ? "-" : label;
}
function gateReasonSummary(gate) {
  const codes = Array.isArray(gate?.reason_codes) ? gate.reason_codes : [];
  return codes.length ? codes.map(formatGateReason).join("、") : "未通過樣本外門檻";
}
function gateBadgeLabel(row) {
  if (row?.actionable === true) return row.direction === "avoid" ? "避跌有效" : "樣本外通過";
  if (row?.actionable === false) return "門檻未過";
  return "門檻未知";
}
function gateBadgeClass(row) {
  if (row?.actionable === true) return row.direction === "avoid" ? "avoid-pass" : "pass";
  if (row?.actionable === false) return "fail";
  return "warn-pill";
}
function yearDots(row) {
  return (row?.selections || [])
    .filter((fold) => fold.selectedStrategyId && fold.test?.avgReturnPct != null)
    .map((fold) => ({
      year: fold.year,
      avgReturnPct: fold.test.avgReturnPct,
      sampleCount: fold.test.sampleCount,
      tone: fold.test.avgReturnPct > 0 ? "dot-pos" : fold.test.avgReturnPct < 0 ? "dot-neg" : "dot-flat",
    }));
}
function foldReasonLabel(reason) {
  return ownLookup({
    training_sample_insufficient: "首年訓練樣本不足（不選模）",
    no_candidate_ready: "無可用候選版本",
  }, reason, reason || "未選模");
}
function returnBarWidth(value) {
  const n = finite(value);
  if (n == null) return "0%";
  return `${Math.min(100, Math.max(4, Math.abs(n) * 20))}%`;
}
function stockSignalMeta(stockId) {
  return stockSignalMap.value.get(String(stockId || "").trim()) || null;
}
function filterByStock(stockId) {
  signalBucket.value = "all";
  signalFamily.value = "";
  signalDecision.value = "";
  signalDirectionFilter.value = "";
  signalChipOnly.value = false;
  signalLiquidOnly.value = false;
  signalQuery.value = String(stockId || "");
}
function resetSignalFilters() {
  signalBucket.value = "all";
  signalFamily.value = "";
  signalDecision.value = "";
  signalDirectionFilter.value = "";
  signalSort.value = "priority";
  signalQuery.value = "";
  signalChipOnly.value = false;
  signalLiquidOnly.value = false;
}
function selectFocusedFamily(familyId) {
  focusedFamily.value = familyId;
  breakdownFamily.value = familyId;
}
function inspectFamilyValidation(familyId) {
  const target = allEvidenceRows.value.find((row) => row.family === familyId);
  if (target && target.actionable !== true) evidenceOnly.value = false;
  focusedFamily.value = familyId;
  breakdownFamily.value = familyId;
  tab.value = "validation";
}
function jumpToFamilySignals(familyId) {
  resetSignalFilters();
  signalFamily.value = familyId;
  tab.value = "signals";
}
function jumpToFamilyBreakdown(familyId) {
  breakdownFamily.value = familyId;
  breakdownMode.value = "oos";
  const target = allEvidenceRows.value.find((row) => row.family === familyId);
  if (target?.latestTest?.selectedStrategyId) selectedVariantId.value = target.latestTest.selectedStrategyId;
  tab.value = "breakdowns";
}
function inspectVariantBreakdown(variantId) {
  selectedVariantId.value = variantId;
  breakdownMode.value = "variant";
  tab.value = "breakdowns";
}
function sourceRole(value) {
  return ownLookup({
    pocket: "基礎籌碼條件",
    main_trust: "主力＋投信",
    branch: "關鍵分點",
    system: "多訊號／進出場",
    bollinger: "布林策略",
    floor: "地板股",
    regime: "盤勢方法",
    persistent_momentum_research: "台股報酬持續性研究",
    signed_volume_research: "台股方向成交量研究",
    finlab_momentum: "FinLab 台股動能公開研究",
    finlab_exit_timing: "FinLab 公開出場研究",
    short_term_reversal_research: "短期反轉原始研究",
    liquidity_reversal_research: "流動性與短期反轉研究",
    annual_high_research: "年度高點錨定研究",
    commission: "官方手續費依據",
    transaction_tax: "官方證交稅依據",
    backtest_overfitting: "回測過度擬合研究",
    anomaly_trading_costs: "交易成本與異象研究",
  }, value, value || "方法來源");
}

function applyRequestedFamily(requested) {
  const fam = String(requested || "").trim();
  if (!fam || !availableFamilies.value.includes(fam)) return;
  const target = allEvidenceRows.value.find((row) => row.family === fam);
  if (target && target.actionable !== true) evidenceOnly.value = false;
  focusedFamily.value = fam;
  breakdownFamily.value = fam;
  const variantMatch = target?.latestTest?.selectedStrategyId
    || (payload.value?.variants || []).find((item) => item.family === fam && item.optimized)?.id
    || (payload.value?.variants || []).find((item) => item.family === fam)?.id;
  if (variantMatch) selectedVariantId.value = variantMatch;
  tab.value = "validation";
}

function applyRequestedStock(requested) {
  const sid = String(requested || "").trim();
  if (!sid) return;
  filterByStock(sid);
  tab.value = "signals";
}

watch(() => [route.query.stock_id, route.query.family], ([nextStock, nextFamily]) => {
  if (!ready.value) return;
  if (nextStock) {
    applyRequestedStock(nextStock);
  } else if (nextFamily) {
    applyRequestedFamily(nextFamily);
  }
});

async function load(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const url = !isStaticApiMode && force ? "/api/market/strategy-lab?force=true" : "/api/market/strategy-lab";
    const [labData, manifestData] = await Promise.all([
      cachedFetch("/api/market/strategy-lab", () => fetchJson(url, { force }), { force }),
      isStaticApiMode ? fetchStaticManifest({ force }) : Promise.resolve(null),
    ]);
    payload.value = labData;
    if (manifestData) manifest.value = manifestData;
    if (allEvidenceRows.value.length) {
      if (!focusedFamily.value) focusedFamily.value = allEvidenceRows.value[0].family;
      if (!breakdownFamily.value) breakdownFamily.value = allEvidenceRows.value[0].family;
    }
    if (!selectedVariantId.value && payload.value?.variants?.length) {
      const topPick = allEvidenceRows.value[0]?.latestTest?.selectedStrategyId;
      selectedVariantId.value = topPick
        || (payload.value.variants.find((item) => item.optimized) || payload.value.variants[0]).id;
    }
    if (route.query.stock_id) applyRequestedStock(route.query.stock_id);
    else if (route.query.family) applyRequestedFamily(route.query.family);
  } catch (e) {
    error.value = e?.message || "策略實驗室載入失敗";
    payload.value = null;
  } finally {
    loading.value = false;
  }
}

onMounted(() => load(false));
</script>

<style scoped>
.strategy-lab {
  --tw-up: #d92d20;
  --tw-down: #15803d;
  --lab-teal: #175c73;
  --lab-teal-weak: rgba(23, 92, 115, 0.11);
  display: flex;
  flex-direction: column;
  gap: 1rem;
}
.strategy-lab .card { margin-bottom: 0; }
.num { font-variant-numeric: tabular-nums; }
.tw-up { color: var(--tw-up); }
.tw-down { color: var(--tw-down); }
.warn-text { color: var(--warn); }

/* Hero */
.hero-card { background: linear-gradient(145deg, #fff, #f2f7f8); border-top: 4px solid var(--lab-teal); }
.hero-head { display: flex; justify-content: space-between; gap: 1rem; align-items: flex-start; }
.hero-title-wrap { min-width: 0; }
.hero-head h2 { margin: 0 0 0.28rem; font-size: 1.38rem; }
.hero-sub { margin: 0; color: var(--muted); font-size: 0.84rem; line-height: 1.5; }
.asof-inline { color: var(--text-2); font-weight: 600; }
.hero-error { margin: 0.6rem 0 0; font-size: 0.84rem; }
.hero-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: 0.9rem; border: 1px solid var(--border); border-radius: 12px; overflow: hidden; background: rgba(255, 255, 255, .86); }
.hero-kpis > div { padding: .8rem .85rem; min-width: 0; border-right: 1px solid var(--border); }
.hero-kpis > div:last-child { border-right: 0; }
.hero-kpis span, .hero-kpis small { display: block; color: var(--muted); font-size: .75rem; line-height: 1.45; }
.hero-kpis strong { display: block; margin: .18rem 0; font-size: 1.05rem; overflow-wrap: anywhere; }
.kpi-sub { font-style: normal; font-size: .78rem; font-weight: 600; color: var(--muted); }

.status-warning { padding: .58rem .75rem; border-radius: 8px; background: var(--warn-weak); color: var(--warn); font-size: .8rem; line-height: 1.5; margin: .65rem 0 0; }
.evidence-veto { display: grid; gap: .2rem; padding: .6rem .78rem; border-radius: 8px; background: var(--negative-weak); color: var(--negative); font-size: .8rem; line-height: 1.48; }
.evidence-veto.compact { margin: .7rem 0 0; }
.evidence-veto small { font-size: .76rem; }

/* Tabs */
.lab-tabs { display: flex; flex-wrap: wrap; gap: .45rem; padding-bottom: .1rem; }
.lab-tabs button { display: inline-flex; align-items: center; gap: .4rem; white-space: nowrap; font-size: .84rem; }
.lab-tabs button.active { background: var(--lab-teal); color: #fff; }
.tab-badge { padding: .08rem .42rem; border-radius: 999px; background: rgba(0, 0, 0, .08); font-size: .74rem; font-weight: 700; }
.lab-tabs button.active .tab-badge { background: rgba(255, 255, 255, .22); color: #fff; }

/* Signal filters & quick bucket pills */
.filter-card { padding: .9rem 1rem; display: flex; flex-direction: column; gap: .7rem; }
.bucket-strip { display: flex; flex-wrap: wrap; gap: .4rem; }
.bucket-pill { display: inline-flex; align-items: center; gap: .38rem; padding: .34rem .7rem; border-radius: 999px; border: 1px solid var(--border); background: var(--panel); color: var(--text-2); font-size: .78rem; font-weight: 600; cursor: pointer; }
.bucket-pill:hover { background: var(--panel-2); }
.bucket-pill b { font-size: .75rem; opacity: .85; }
.bucket-pill.active { background: var(--lab-teal); border-color: var(--lab-teal); color: #fff; }
.bucket-pill.tone-pass.active { background: var(--positive); border-color: var(--positive); }
.bucket-pill.tone-avoid.active { background: var(--negative); border-color: var(--negative); }
.bucket-pill.tone-warn.active { background: var(--warn); border-color: var(--warn); }
.bucket-pill.tone-accent.active { background: var(--accent); border-color: var(--accent); }

.filters { display: flex; gap: .65rem; align-items: end; flex-wrap: wrap; }
.filters label, .breakdown-picker label { display: flex; flex-direction: column; gap: .25rem; color: var(--muted); font-size: .76rem; }
.filters input { min-width: 190px; }
.filter-advanced { margin-bottom: 0; background: var(--panel); }
.filter-advanced > summary { padding: .48rem .75rem; font-size: .78rem; }
.adv-badge { margin-left: auto; padding: .1rem .48rem; border-radius: 999px; background: var(--accent-weak); color: var(--accent); font-size: .74rem; font-weight: 700; }
.advanced-body { display: flex; flex-direction: column; gap: .65rem; padding: .68rem .8rem; }
.filter-footer { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: .5rem 1rem; padding-top: .5rem; border-top: 1px solid var(--border); }
.filter-toggles { display: flex; flex-wrap: wrap; align-items: center; gap: .55rem 1.1rem; }
.inline-check { display: inline-flex; align-items: center; gap: .38rem; color: var(--text-2); font-size: .78rem; cursor: pointer; }
.inline-check input { width: auto; min-width: 0; margin: 0; }
.link-btn { background: transparent; color: var(--accent); padding: .22rem .5rem; font-size: .78rem; font-weight: 600; border-radius: 6px; }
.link-btn:hover { background: var(--accent-weak); }
.result-count { margin: 0; font-size: .78rem; }
.empty-card { display: flex; align-items: center; justify-content: space-between; gap: .75rem; flex-wrap: wrap; }
.empty-card p { margin: 0; font-size: .84rem; }

/* Signal cards */
.signal-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .95rem; margin-top: 1rem; }
.signal-card { border-top: 4px solid var(--border-strong); display: flex; flex-direction: column; gap: .6rem; min-width: 0; padding: 1rem 1.1rem; }
.signal-card.decision-buy { border-top-color: var(--positive); }
.signal-card.decision-wait { border-top-color: var(--warn); }
.signal-card.decision-avoid { border-top-color: var(--negative); }
.signal-card.decision-historical { border-top-color: var(--warn); background: color-mix(in srgb, var(--card) 95%, var(--warn-weak)); }
.signal-card.signal-blocked { border-top-color: var(--muted); }
.signal-card.decision-historical.signal-blocked { border-top-color: var(--warn); }

.signal-head, .table-head { display: flex; justify-content: space-between; gap: .75rem; align-items: flex-start; }
.signal-identity { min-width: 0; }
.signal-title-row { display: flex; align-items: center; flex-wrap: wrap; gap: .45rem; }
.stock-title { color: var(--accent); font-size: 1.02rem; font-weight: 800; text-decoration: none; }
.stock-title:hover { text-decoration: underline; }
.quick-links { display: inline-flex; gap: .28rem; }
.mini-link { padding: .12rem .45rem; border-radius: 6px; background: var(--panel); color: var(--text-2); font-size: .74rem; font-weight: 600; text-decoration: none; }
.mini-link:hover { background: var(--accent-weak); color: var(--accent); }
.signal-meta { margin: .22rem 0 0; color: var(--muted); font-size: .76rem; line-height: 1.4; overflow-wrap: anywhere; }
.code-tag { display: inline-block; padding: .06rem .38rem; border-radius: 5px; background: var(--panel); color: var(--text-2); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .74rem; font-weight: 600; }

.signal-badges { display: flex; flex-direction: column; align-items: flex-end; gap: .26rem; flex-shrink: 0; }
.historical-badge { display: inline-flex; align-items: center; padding: .16rem .5rem; border-radius: 999px; background: var(--warn-weak); color: var(--warn); border: 1px solid color-mix(in srgb, var(--warn) 35%, transparent); font-size: .74rem; font-weight: 800; white-space: nowrap; }
.decision-badge, .variant-badge, .gate-pill { display: inline-flex; align-items: center; padding: .18rem .52rem; border-radius: 999px; background: var(--panel-2); color: var(--text-2); font-size: .75rem; font-weight: 700; white-space: nowrap; }
.decision-buy .decision-badge { background: var(--positive-weak); color: var(--positive); }
.decision-wait .decision-badge { background: var(--warn-weak); color: var(--warn); }
.decision-avoid .decision-badge { background: var(--negative-weak); color: var(--negative); }
.decision-historical .decision-badge { background: var(--panel-2); color: var(--muted); }
.variant-badge.optimized { background: var(--accent-weak); color: var(--accent); }
.gate-pill.pass { background: var(--positive-weak); color: var(--positive); }
.gate-pill.avoid-pass { background: var(--lab-teal-weak); color: var(--lab-teal); }
.gate-pill.fail { background: var(--negative-weak); color: var(--negative); }
.gate-pill.warn-pill { background: var(--warn-weak); color: var(--warn); }
.conflict-badge, .multi-badge { padding: .16rem .48rem; border-radius: 999px; font-size: .74rem; font-weight: 700; white-space: nowrap; border: none; cursor: pointer; }
.conflict-badge { background: var(--negative-weak); color: var(--negative); }
.conflict-badge:hover { background: rgba(224, 39, 28, .22); }
.multi-badge { background: var(--accent-weak); color: var(--accent); }
.multi-badge:hover { background: rgba(0, 113, 227, .2); }

/* Tech snapshot strip */
.tech-strip { display: flex; flex-wrap: wrap; gap: .3rem .8rem; padding: .45rem .62rem; border-radius: 8px; background: var(--panel); color: var(--muted); font-size: .76rem; }
.tech-strip b { color: var(--text); font-weight: 700; }
.tech-strip b.tw-up { color: var(--tw-up); }
.tech-strip b.tw-down { color: var(--tw-down); }
.tech-strip b.warn-text { color: var(--warn); }

/* Market view summary */
.market-view-summary { display: grid; gap: .38rem; padding: .55rem .68rem; border-radius: 0 8px 8px 0; border-left: 3px solid var(--border-strong); background: var(--panel); }
.market-view-title { display: flex; justify-content: space-between; gap: .4rem .75rem; align-items: baseline; flex-wrap: wrap; }
.market-view-heading { display: flex; align-items: center; gap: .4rem; flex-wrap: wrap; }
.market-view-title strong { font-size: .88rem; }
.market-view-scope { padding: .08rem .42rem; border-radius: 999px; background: var(--card); border: 1px solid var(--border); color: var(--muted); font-size: .7rem; font-weight: 600; }
.market-view-title span { color: var(--muted); font-size: .75rem; }
.market-view-summary.bullish { border-left-color: var(--positive); }
.market-view-summary.bullish .market-view-title strong { color: var(--positive); }
.market-view-summary.bearish { border-left-color: var(--negative); }
.market-view-summary.bearish .market-view-title strong { color: var(--negative); }
.market-view-summary.neutral .market-view-title strong { color: var(--text-2); }
.market-view-summary.quarantined { border-left-color: var(--warn); background: var(--warn-weak); }
.market-view-summary.quarantined .market-view-title strong { color: var(--warn); }
.market-view-drivers { display: flex; flex-wrap: wrap; gap: .3rem; }
.market-view-drivers span { display: inline-flex; padding: .16rem .48rem; border-radius: 999px; background: var(--card); color: var(--muted); font-size: .74rem; font-weight: 700; }
.market-view-drivers span.bullish { background: var(--positive-weak); color: var(--positive); }
.market-view-drivers span.bearish { background: var(--negative-weak); color: var(--negative); }
.market-view-summary p.market-theme-opportunity { margin: 0; padding-top: .32rem; border-top: 1px dashed var(--border); color: var(--muted); font-size: .75rem; line-height: 1.4; }
.market-theme-opportunity strong { color: var(--text-2); font-size: inherit; }

/* Unified Plan / Status block */
.plan-block { display: flex; flex-direction: column; gap: .35rem; }
.plan-chase { font-size: .8rem; font-weight: 700; color: var(--text-2); }
.trade-plan { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.trade-plan > div { padding: .55rem .62rem; border-right: 1px solid var(--border); min-width: 0; }
.trade-plan > div:last-child { border-right: 0; }
.trade-plan span, .trade-plan small { display: block; color: var(--muted); font-size: .74rem; line-height: 1.4; }
.trade-plan strong { display: block; margin: .16rem 0; font-size: .88rem; overflow-wrap: anywhere; }

.card-status { display: grid; gap: .2rem; padding: .55rem .68rem; border-radius: 0 8px 8px 0; border-left: 3px solid var(--border-strong); background: var(--panel); }
.card-status strong { font-size: .8rem; line-height: 1.45; color: var(--text-2); }
.card-status small { font-size: .75rem; line-height: 1.45; color: var(--muted); }
.card-status.status-watch { border-left-color: var(--accent); background: var(--accent-weak); }
.card-status.status-watch strong { color: var(--text); }
.card-status.status-historical { border-left-color: var(--warn); background: var(--warn-weak); }
.card-status.status-historical strong, .card-status.status-historical small { color: var(--warn); }
.card-status.status-blocked { border-left-color: var(--negative); background: var(--negative-weak); }
.card-status.status-blocked strong { color: var(--negative); }
.card-status.status-blocked small { color: var(--text-2); }
.card-status.status-avoid { border-left-color: var(--negative); background: var(--negative-weak); }
.card-status.status-avoid strong { color: var(--negative); }
.card-status.status-avoid small { color: var(--text-2); }

.exit-alert { padding: .52rem .68rem; border-radius: 8px; background: var(--negative-weak); color: var(--negative); }
.exit-alert strong { display: block; margin-bottom: .35rem; font-size: .78rem; }
.chip-confirmation { display: flex; flex-direction: column; gap: .3rem; }
.chip-label { color: var(--muted); font-size: .75rem; font-weight: 600; }

.validation-strip { display: flex; flex-wrap: wrap; align-items: center; gap: .3rem .72rem; margin-top: auto; padding-top: .6rem; border-top: 1px solid var(--border); color: var(--muted); font-size: .76rem; }
.validation-strip b { color: var(--text-2); }
.validation-strip b.positive { color: var(--positive); }
.validation-strip b.negative { color: var(--negative); }
.inline-jump { margin-left: auto; background: transparent; color: var(--lab-teal); padding: .16rem .45rem; font-size: .76rem; font-weight: 700; border-radius: 6px; }
.inline-jump:hover { background: var(--lab-teal-weak); }
.load-more-bar { display: flex; justify-content: center; align-items: center; gap: .75rem; margin-top: 1rem; flex-wrap: wrap; }

/* Validation Matrix */
.validation-panel { display: flex; flex-direction: column; gap: 1rem; min-width: 0; }
.matrix-card, .family-detail-card { min-width: 0; overflow: hidden; }
.matrix-card h3, .table-card h3, .horizon-card h3, .cost-card h3, .method-panel h3, .family-detail-card h3 { margin: 0 0 .35rem; font-size: 1.02rem; }
.evidence-controls { display: flex; flex-wrap: wrap; align-items: center; gap: .6rem 1rem; }
.evidence-controls label { display: flex; align-items: center; gap: .38rem; color: var(--muted); font-size: .76rem; }
.evidence-controls select { max-width: 210px; font-size: .82rem; }
.table-wrap { overflow-x: auto; max-width: 100%; -webkit-overflow-scrolling: touch; }
.matrix-table { min-width: 780px; font-size: .82rem; }
.matrix-table th, .matrix-table td { padding: .5rem .42rem; }
.matrix-table th, .variants-table th, .compact-table th { white-space: nowrap; }
.matrix-table td small, .variants-table td small { display: block; margin-top: .12rem; color: var(--muted); font-size: .75rem; }
.matrix-row { cursor: pointer; transition: background .12s; }
.matrix-row.selected { background: rgba(23, 92, 115, .07); }
.matrix-row.blocked td:first-child strong { color: var(--text-2); }
.family-cell { display: flex; align-items: center; gap: .4rem; flex-wrap: wrap; }
.family-cell strong { font-size: .86rem; }
.selected-cue { padding: .08rem .4rem; border-radius: 999px; background: var(--lab-teal); color: #fff; font-size: .72rem; font-weight: 700; white-space: nowrap; }
.gate-cell-pills { display: flex; flex-wrap: wrap; align-items: center; gap: .25rem; }
.year-dots { display: flex; gap: 3px; margin-top: .25rem; }
.year-dot { width: 7px; height: 7px; border-radius: 2px; background: var(--panel-3); }
.year-dot.dot-pos { background: var(--positive); }
.year-dot.dot-neg { background: var(--negative); opacity: .75; }
.mini-action { padding: .24rem .62rem; border-radius: 999px; background: var(--panel-2); color: var(--text-2); font-size: .76rem; font-weight: 600; white-space: nowrap; }
.mini-action:hover { background: var(--panel-3); }

.avoid-matrix-block { margin-top: .9rem; padding-top: .8rem; border-top: 1px dashed var(--border-strong); }
.avoid-matrix-head { font-size: .78rem; color: var(--muted); margin-bottom: .45rem; }
.avoid-matrix-row { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: .6rem 1rem; padding: .65rem .78rem; border: 1px solid var(--border); border-radius: 10px; cursor: pointer; background: var(--panel); min-width: 0; }
.avoid-matrix-row.selected { border-color: var(--lab-teal); background: rgba(23, 92, 115, .06); }
.avoid-row-id { display: flex; align-items: center; flex-wrap: wrap; gap: .4rem; }
.avoid-row-metrics { display: flex; flex-wrap: wrap; gap: .35rem .9rem; font-size: .8rem; color: var(--text-2); }

/* Family Deep-Dive */
.family-switcher { display: flex; flex-wrap: wrap; gap: .35rem; margin-bottom: .85rem; }
.switcher-chip { display: inline-flex; align-items: center; gap: .35rem; padding: .28rem .64rem; border-radius: 999px; border: 1px solid var(--border); background: var(--panel); color: var(--text-2); font-size: .76rem; font-weight: 600; }
.switcher-chip:hover { background: var(--panel-2); }
.switcher-chip.active { background: var(--lab-teal); border-color: var(--lab-teal); color: #fff; }
.status-dot { width: 7px; height: 7px; border-radius: 999px; flex-shrink: 0; }
.dot-pass { background: var(--positive); }
.dot-avoid { background: #2b8aa8; }
.dot-fail { background: var(--negative); }
.switcher-chip.active .status-dot { box-shadow: 0 0 0 2px rgba(255, 255, 255, .45); }

.detail-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 1rem; flex-wrap: wrap; }
.detail-title-row { display: flex; align-items: center; flex-wrap: wrap; gap: .45rem; }
.detail-hypothesis { margin: .35rem 0 0; font-size: .8rem; line-height: 1.5; max-width: 760px; }
.detail-actions { display: flex; flex-wrap: wrap; gap: .45rem; }
.mini-btn { padding: .36rem .75rem; font-size: .78rem; white-space: nowrap; }

.detail-metrics-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: .65rem; margin-top: .85rem; }
.detail-metrics-grid > div { padding: .72rem .78rem; border: 1px solid var(--border); border-radius: 10px; background: var(--panel); min-width: 0; }
.detail-metrics-grid span, .detail-metrics-grid small { display: block; color: var(--muted); font-size: .75rem; line-height: 1.45; }
.detail-metrics-grid strong { display: block; margin: .18rem 0; font-size: 1rem; overflow-wrap: anywhere; }

/* Disclosures */
.detail-fold { margin: .85rem 0 0; background: var(--card); }
.detail-fold .detail-metrics-grid { margin-top: 0; }
.fold-meta { margin-left: auto; color: var(--muted); font-size: .75rem; font-weight: 500; }
.variants-disclosure { padding: 0; overflow: hidden; }
.variants-disclosure > summary { padding: .82rem 1.1rem; font-size: .92rem; font-weight: 700; color: var(--text); }
.variants-body { padding: .85rem 1.1rem 1.1rem; }
.source-caption { margin: 0 0 .65rem; font-size: .8rem; }

.sub-section { min-width: 0; }
.sub-section h4 { margin: 0 0 .5rem; font-size: .9rem; }
.sub-head { display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: .4rem 1rem; margin-bottom: .5rem; }
.sub-head h4, .sub-head h3 { margin: 0; font-size: .94rem; }
.sub-head span { font-size: .76rem; }

.compact-table { min-width: 460px; font-size: .82rem; }
.variants-table { min-width: 920px; font-size: .82rem; }
.variant-name-cell { display: flex; align-items: center; flex-wrap: wrap; gap: .35rem; }
.oos-pick-pill, .now-pill { display: inline-flex; align-items: center; padding: .08rem .42rem; border-radius: 999px; background: var(--lab-teal-weak); color: var(--lab-teal); font-size: .74rem; font-weight: 700; white-space: nowrap; }
.active-variant-row { background: rgba(23, 92, 115, .04); }
.current-regime-row { background: rgba(0, 113, 227, .07); }
.current-regime-row td:first-child { font-weight: 700; }

.bar-cell { display: flex; align-items: center; gap: .45rem; }
.bar-cell b { min-width: 56px; }
.mini-bar-track { flex: 1; min-width: 44px; max-width: 96px; height: 6px; border-radius: 999px; background: var(--panel-2); overflow: hidden; }
.mini-bar-fill { display: block; height: 100%; border-radius: 999px; background: var(--muted); }
.mini-bar-fill.positive { background: var(--positive); }
.mini-bar-fill.negative { background: var(--negative); }

.oos-extras-grid { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr); gap: 1rem; min-width: 0; }
.oos-extras-grid > * { min-width: 0; }
.exit-breakdown-list { display: flex; flex-direction: column; gap: .55rem; }
.exit-breakdown-item { padding: .55rem .72rem; border: 1px solid var(--border); border-radius: 8px; background: var(--panel); }
.eb-top { display: flex; justify-content: space-between; gap: .5rem; font-size: .8rem; margin-bottom: .35rem; }
.eb-bar-wrap { display: flex; align-items: center; gap: .6rem; font-size: .8rem; }
.eb-bar-track { flex: 1; height: 7px; border-radius: 999px; background: var(--panel-2); overflow: hidden; }
.eb-bar-fill { display: block; height: 100%; border-radius: 999px; background: var(--lab-teal); }

/* Breakdowns tab */
.breakdown-panel { display: flex; flex-direction: column; gap: 1rem; }
.breakdown-picker { display: flex; align-items: end; gap: .85rem 1.2rem; flex-wrap: wrap; }
.mode-switch { display: flex; flex-wrap: wrap; gap: .4rem; }
.mode-switch button.active { background: var(--lab-teal); color: #fff; }
.breakdown-picker select { min-width: 250px; }
.regime-chip { margin-left: auto; padding: .34rem .72rem; border-radius: 999px; background: var(--panel); color: var(--text-2); font-size: .78rem; white-space: nowrap; }
.regime-chip b { color: var(--text); }
.variant-desc-card { padding: .85rem 1.1rem; }
.variant-desc-head { display: flex; align-items: center; flex-wrap: wrap; gap: .45rem; margin-bottom: .35rem; }
.variant-desc-card p { margin: 0; font-size: .82rem; line-height: 1.5; }
.breakdown-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1rem; }
.table-card { overflow: hidden; min-width: 0; }
.table-head p { margin: .15rem 0 .6rem; font-size: .8rem; }
.empty-subnote { padding: .75rem 0; display: flex; flex-direction: column; align-items: flex-start; gap: .6rem; }
.empty-subnote p { margin: 0; font-size: .82rem; }

.horizon-grid, .method-grid { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
.horizon-grid > div, .method-grid > div { padding: .75rem; border-right: 1px solid var(--border); min-width: 0; }
.horizon-grid > div:last-child, .method-grid > div:last-child { border-right: 0; }
.horizon-grid > div.primary-horizon { background: rgba(23, 92, 115, .06); }
.horizon-grid span, .horizon-grid small, .method-grid span, .method-grid small { display: block; color: var(--muted); font-size: .75rem; line-height: 1.45; }
.horizon-grid strong, .method-grid strong { display: block; margin: .2rem 0; font-size: .98rem; }

/* Method tab */
.method-panel { display: flex; flex-direction: column; gap: 1rem; }
.method-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.policy-list { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: .65rem; margin-top: .85rem; }
.policy-item { padding: .68rem .78rem; border: 1px solid var(--border); border-radius: 10px; background: var(--panel); }
.policy-item strong { display: block; font-size: .84rem; margin-bottom: .25rem; color: var(--lab-teal); }
.policy-item p { margin: 0; font-size: .78rem; color: var(--text-2); line-height: 1.5; }
.quality-telemetry { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .65rem; }
.quality-telemetry > div { padding: .7rem .78rem; border: 1px solid var(--border); border-radius: 10px; background: var(--panel); }
.quality-telemetry span, .quality-telemetry small { display: block; color: var(--muted); font-size: .75rem; line-height: 1.48; }
.quality-telemetry strong { display: block; margin: .18rem 0; font-size: .94rem; }
.limitation-list { margin: 0; padding-left: 1.2rem; color: var(--text-2); font-size: .84rem; line-height: 1.65; }
.branch-note { margin: .8rem 0 0; padding: .58rem .75rem; border-radius: 8px; background: var(--panel); color: var(--text-2); font-size: .8rem; line-height: 1.55; }
.source-list { display: flex; flex-wrap: wrap; gap: .45rem; }
.source-list a { padding: .36rem .7rem; border-radius: 999px; background: var(--accent-weak); color: var(--accent); text-decoration: none; font-size: .78rem; font-weight: 700; }
.source-list a:hover { text-decoration: underline; }

/* Confirmation Conditional Order (Buy-Stop-Limit +1%..+3%) */
.confirmation-order-block {
  margin-top: .55rem;
  padding: .62rem .75rem;
  border: 1px solid rgba(23, 92, 115, .32);
  border-left: 3px solid var(--lab-teal);
  border-radius: 10px;
  background: rgba(23, 92, 115, .04);
  display: flex;
  flex-direction: column;
  gap: .45rem;
}
.co-head { display: flex; align-items: center; justify-content: space-between; gap: .5rem; flex-wrap: wrap; }
.co-head strong { font-size: .8rem; color: var(--lab-teal); }
.co-pill {
  padding: .12rem .48rem;
  border-radius: 999px;
  background: rgba(23, 92, 115, .12);
  color: var(--lab-teal);
  font-size: .72rem;
  font-weight: 700;
  white-space: nowrap;
}
.co-grid { background: var(--card, #fff); }
.co-footnote { margin: 0; font-size: .73rem; color: var(--muted); line-height: 1.48; }
.confirmation-compare-card {
  margin-top: .85rem;
  padding: .78rem .88rem;
  border: 1px solid rgba(23, 92, 115, .26);
  border-radius: 10px;
  background: rgba(23, 92, 115, .03);
  display: flex;
  flex-direction: column;
  gap: .6rem;
}
.co-compare-head { display: flex; align-items: flex-start; justify-content: space-between; gap: .75rem; flex-wrap: wrap; }
.co-compare-head strong { display: block; font-size: .86rem; color: var(--lab-teal); }
.co-compare-head small { display: block; margin-top: .16rem; font-size: .76rem; color: var(--muted); }
.co-highlight-row { background: rgba(23, 92, 115, .06); }
.confirmation-method-box {
  margin-top: .85rem;
  padding: .72rem .85rem;
  border: 1px solid rgba(23, 92, 115, .26);
  border-left: 3px solid var(--lab-teal);
  border-radius: 10px;
  background: rgba(23, 92, 115, .035);
}
.confirmation-method-box strong { display: block; font-size: .84rem; color: var(--lab-teal); margin-bottom: .3rem; }
.confirmation-method-box p { margin: 0; font-size: .79rem; color: var(--text-2); line-height: 1.58; }

@media (max-width: 1020px) {
  .detail-metrics-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .oos-extras-grid, .breakdown-grid { grid-template-columns: 1fr; }
  .policy-list, .quality-telemetry { grid-template-columns: 1fr; }
  .regime-chip { margin-left: 0; }
}
@media (max-width: 900px) {
  .hero-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hero-kpis > div:nth-child(2) { border-right: 0; }
  .hero-kpis > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
  .signal-grid { grid-template-columns: 1fr; }
  .method-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .method-grid > div:nth-child(2) { border-right: 0; }
  .method-grid > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
}
@media (max-width: 560px) {
  .hero-head { display: block; }
  .hero-head button { margin-top: .75rem; }
  .hero-kpis { grid-template-columns: 1fr; }
  .hero-kpis > div { border-right: 0; border-bottom: 1px solid var(--border); }
  .hero-kpis > div:last-child { border-bottom: 0; }
  .trade-plan, .horizon-grid, .method-grid, .detail-metrics-grid { grid-template-columns: 1fr; }
  .trade-plan > div, .horizon-grid > div, .method-grid > div { border-right: 0; border-bottom: 1px solid var(--border); }
  .trade-plan > div:last-child, .horizon-grid > div:last-child, .method-grid > div:last-child { border-bottom: 0; }
  .signal-head { flex-direction: column; }
  .signal-badges { flex-direction: row; flex-wrap: wrap; align-items: center; }
  .market-view-title { flex-direction: column; gap: .18rem; }
  .filters > label, .filters input, .filters select { width: 100%; min-width: 0; }
  .breakdown-picker select { min-width: 0; width: 100%; }
  .table-head { flex-direction: column; }
}
</style>
