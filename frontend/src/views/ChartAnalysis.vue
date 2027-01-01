<template>
  <div class="chart-page">
    <div class="card controls analysis-header">
      <div class="title-row">
        <div class="title-main">
          <h2>{{ name || "個股完整分析" }}<span v-if="stockId">（{{ stockId }}）</span></h2>
          <div v-if="themeInfo" class="header-tags">
            <span class="ui-pill accent" :title="themeInfo.industry ? `原產業：${themeInfo.industry}` : ''">
              {{ themeInfo.precise_group || themeInfo.industry || "未分類" }}
            </span>
            <span v-for="tag in (themeInfo.hot_tags || []).slice(0, 4)" :key="tag" class="header-tag">{{ tag }}</span>
          </div>
        </div>
        <div class="title-actions">
          <span v-if="isGlobal" class="ui-pill accent">{{ globalMarket || "海外" }} · {{ globalCurrency }}</span>
          <router-link
            v-if="!isGlobal && /^\d{4}$/.test(stockId)"
            :to="`/intraday?stock_id=${encodeURIComponent(stockId)}`"
            class="intraday-pill"
            title="報價與下方盤後分析分開顯示"
          >盤中看盤 ↗</router-link>
          <span v-if="!isGlobal && !isStaticApiMode" class="ai-lamp" :class="aiLampClass">
            <i class="dot"></i>{{ aiLampText }}
          </span>
        </div>
      </div>

      <div class="row search-row">
        <label class="sr-only" for="chart-stock-id">股票代號</label>
        <StockSearch ref="chartSearch" v-model="stockId" input-id="chart-stock-id" placeholder="輸入台股或海外代號，例如 2330、NVDA" @submit="loadKline(false)" />
        <div class="tf-group" role="group" aria-label="時間週期">
          <button type="button" v-for="t in ['D','W','M']" :key="t" :class="['tf', tf===t && 'active']" @click="switchTf(t)">{{ tfLabel(t) }}</button>
        </div>
        <button type="button" :disabled="loading" @click="submitChartStock">載入分析</button>
        <button v-if="!isStaticApiMode" type="button" class="secondary" :disabled="loading" @click="loadKline(true)">強制重抓</button>
        <button v-if="!isStaticApiMode && !isGlobal" type="button" class="secondary" :disabled="loading || !bars.length" @click="runAi(false)">AI / 規則分析</button>
        <button v-if="!isGlobal" type="button" class="secondary" :disabled="loading || !bars.length || (isStaticApiMode && tf !== 'D')" @click="detectPatterns(true)">{{ isStaticApiMode ? "重載型態" : "偵測型態" }}</button>
      </div>

      <p v-if="error" class="error feedback">{{ error }}</p>
      <p v-else-if="loading" class="loading feedback">載入中…</p>
      <p v-if="isGlobal && bars.length" class="ui-note feedback">海外指標僅提供每日價格與成交量 K 線，不含台股籌碼與本地估值。</p>
      <p v-if="!isGlobal && analysisError" class="data-note error">{{ analysisError }}；K 線仍可正常查看，其他分析等待下次資料更新。</p>
    </div>

    <section v-if="bars.length" class="analysis-strip">
      <div>
        <span>盤後收盤價</span>
        <strong class="num">{{ fmtNumber(latestBar?.close, 2) }}</strong>
        <em class="num" :class="twPriceTone(priceChangePct)">{{ fmtPct(priceChangePct) }}</em>
      </div>
      <div>
        <span>技術結構</span>
        <strong>{{ technicalSummary.label }}</strong>
        <em>{{ technicalSummary.reason }}</em>
      </div>
      <div v-if="!isGlobal">
        <span>籌碼判定（近5–20日）</span>
        <strong :class="'tone-' + chipSummary.level">{{ chipSummary.label }}</strong>
        <em>{{ chipSummary.reason }}</em>
      </div>
      <div v-else>
        <span>交易市場</span>
        <strong>{{ globalMarket || "海外" }}</strong>
        <em>產業地圖領先股</em>
      </div>
      <div v-if="!isGlobal">
        <span>目前估值</span>
        <strong :class="valuationTierClass">{{ valuationSnapshot?.tier || "資料不足" }}</strong>
        <em v-if="valuationIsPs" class="num">{{ valuationMultipleDisplay }}</em>
        <em v-else-if="valuationCurrentPe != null" class="num">
          PE {{ formatPe(valuationCurrentPe, 1) }}<template v-if="valuationUpsidePct != null"> · {{ formatSignedPercent(valuationUpsidePct, 1) }}</template>
        </em>
        <em v-else-if="valuationUpsidePct != null" class="num">合理空間 {{ formatSignedPercent(valuationUpsidePct, 1) }}</em>
      </div>
      <div v-else>
        <span>報價幣別</span>
        <strong>{{ globalCurrency || "—" }}</strong>
        <em>未進行匯率換算</em>
      </div>
      <div v-if="!isGlobal">
        <span>近期型態</span>
        <strong>{{ bestPattern?.name_zh || "無明確型態" }}</strong>
        <em v-if="bestPattern" class="num">信心 {{ Math.round((bestPattern.confidence || 0) * 100) }}%</em>
      </div>
    </section>

    <div class="card chart-wrap analysis-chart-card">
      <div class="chart-card-head">
        <div>
          <h3>{{ isGlobal ? "價格與成交量" : "K 線與指標走勢" }}</h3>
          <p class="muted small num">
            {{ tfLabel(tf) }}線 · {{ bars.length }} 根
            <template v-if="latestBar?.date"> · 最新 {{ latestBar.date }}</template>
            <template v-if="!isGlobal && latestBar?.date && (analysis?.as_of || chip?.as_of) && latestBar.date !== (analysis?.as_of || chip?.as_of)">
              · <span class="warn">盤後分析 {{ analysis?.as_of || chip?.as_of }}</span>
            </template>
          </p>
          <p v-if="!isGlobal && showValuation && valuationOverlayPlan.available" class="valuation-mode-caption">
            估值疊層：<strong>{{ valuationOverlayPlan.label }}</strong>
          </p>
        </div>
        <div v-if="!isGlobal && showValuation && valuationOverlayPlan.available" class="valuation-legend num">
          <span class="valuation-mode-tag">{{ valuationOverlayPlan.label }}</span>
          <span
            v-for="(value, i) in valuationOverlayPlan.legendBounds"
            :key="i"
            :title="valuationOverlayPlan.peMultiples[i] != null ? `${tierBoundaryNames[i]} ${formatPe(valuationOverlayPlan.peMultiples[i], 1)}` : undefined"
          ><i :class="['vline-' + i, { 'is-dashed': !valuationOverlayPlan.isTimeVarying }]"></i>{{ tierBoundaryNames[i] }} {{ formatDynamicPrice(value) }}</span>
        </div>
      </div>

      <div class="chart-toolbar">
        <div class="overlay-checks">
          <label class="chk"><input type="checkbox" v-model="showMA20" @change="redrawOverlays" />MA20</label>
          <label class="chk"><input type="checkbox" v-model="showBoll" @change="redrawOverlays" />布林軌</label>
          <label class="chk"><input type="checkbox" v-model="showSR" @change="redrawOverlays" />壓力/支撐</label>
          <label v-if="showSR" class="sr-lookback">
            區間 <input v-model.number="srLookback" type="number" min="10" max="120" class="numin num" @change="redrawOverlays" /> 日
          </label>
          <label class="chk"><input type="checkbox" v-model="showTrend" @change="redrawOverlays" />趨勢線</label>
          <label v-if="!isGlobal" class="chk"><input type="checkbox" v-model="showValuation" @change="redrawOverlays" />估值線</label>
        </div>
        <div v-if="kbResult?.branches?.length" class="branch-picker">
          <label class="branch-select-label">
            分點疊圖
            <select v-model="selectedBranchId">
              <option value="">不顯示</option>
              <option v-for="row in availableBranches" :key="row.securities_trader_id" :value="row.securities_trader_id">
                {{ row.securities_trader || row.securities_trader_id }}｜5日{{ Number(row.recent_5d_net || 0) > 0 ? "買" : Number(row.recent_5d_net || 0) < 0 ? "賣" : "平" }} {{ signedInteger(row.recent_5d_net) }}｜強 {{ fmtNumber(row.strength_score, 0) }}
              </option>
            </select>
          </label>
          <label v-if="selectedBranch && tf === 'D'" class="chk"><input v-model="showBranchTrades" type="checkbox" />日別標記</label>
          <span v-else-if="selectedBranch && tf !== 'D'" class="muted small">僅日線顯示標記</span>
        </div>
      </div>

      <div v-if="showTrend && bars.length" class="trendline-strip num" aria-label="標準趨勢線判讀">
        <template v-if="trendlineAnalysis.lines.length">
          <div
            v-for="line in trendlineAnalysis.lines"
            :key="line.type"
            :class="['trendline-chip', line.type, line.status, { 'is-far': line.actionability === 'far' }]"
            :title="trendlineTooltip(line)"
          >
            <i
              :class="[
                'tline-swatch',
                line.type,
                {
                  'is-dashed': line.status === 'broken_up' || line.status === 'broken_down',
                  'is-tentative': !line.confirmed,
                },
              ]"
            ></i>
            <strong class="tline-name">{{ line.shortLabel }}</strong>
            <span class="tline-confirm">{{ line.confirmed ? `${line.touches}點確認` : "2點暫定" }}</span>
            <span class="tline-val">現值 <b>{{ formatDynamicPrice(line.currentValue) }}</b> ({{ formatSignedPercent(line.distancePct) }})</span>
            <span
              :class="[
                'tline-status',
                line.status,
                {
                  'is-weak-vol': (line.status === 'broken_up' || line.status === 'broken_down') && line.volumeConfirmed === false,
                  'is-strong-vol': (line.status === 'broken_up' || line.status === 'broken_down') && line.volumeConfirmed === true,
                },
              ]"
            >{{ line.statusLabel }}</span>
            <span v-if="line.confluenceSummary" class="tline-confluence">共振：{{ line.confluenceSummary }}</span>
            <span v-if="line.proximityTag" class="tline-far">{{ line.proximityTag }}</span>
          </div>
        </template>
        <span v-else class="trendline-empty">
          目前區間尚無具實戰參考距離的標準趨勢線（需至少 2 個同向擺動高低點、不切穿實體且符合趨勢結構）
        </span>
      </div>

      <div ref="chartEl" class="chart-el"></div>

      <div v-if="selectedBranch" class="branch-chart-footer">
        <span class="branch-overlay-meta num">
          <strong>{{ selectedBranch.securities_trader || selectedBranch.securities_trader_id }}</strong>
          · {{ branchNatureLabel(selectedBranch.nature_tag) }}
          · 近 5 日 {{ signedInteger(selectedBranch.recent_5d_net) }} 張
          · 量能占比 {{ fmtNumber(selectedBranch.market_volume_pct, 2) }}%
          · 強度 {{ fmtNumber(selectedBranch.strength_score, 1) }}
        </span>
        <div v-if="recentBranchHistory.length" class="branch-history-strip num" aria-label="最近分點進出">
          <span v-for="item in recentBranchHistory" :key="item.date" :class="Number(item.net) >= 0 ? 'buy' : 'sell'">
            {{ item.date.slice(5) }} <b>{{ signedInteger(item.net) }}</b>
          </span>
        </div>
      </div>
    </div>

    <section
      v-if="!isGlobal && analysis?.strategy_decision"
      :class="[
        'card',
        'strategy-decision-card',
        (strategyDateStatus.isHistorical || !strategyDateStatus.isConsistent)
          ? 'decision-historical'
          : strategyDecisionClass(strategyEffectiveDecision),
      ]"
    >
      <div class="strategy-decision-head">
        <div>
          <div class="strategy-title-row">
            <h3 v-if="strategyMarketView" :class="strategyMarketViewClass(strategyViewMeta.tone)">{{ strategyViewMeta.label }}</h3>
            <h3 v-else-if="strategyDateStatus.isHistorical">{{ analysis.strategy_decision.is_active_signal === false ? "歷史策略判定" : "歷史訊號" }}（{{ strategyDecisionLabel(strategyEffectiveDecision) }}）</h3>
            <h3 v-else>{{ strategyDecisionLabel(strategyEffectiveDecision) }}</h3>
            <span v-if="strategyMarketView" class="strategy-scope-pill">{{ strategyViewMeta.scopeLabel }}</span>
            <span v-if="strategyDateStatus.isHistorical" class="strategy-historical-pill">
              {{ analysis.strategy_decision.is_active_signal === false ? "歷史判定（待更新）" : "歷史訊號" }}
            </span>
            <span v-else-if="!strategyDateStatus.isConsistent" class="strategy-historical-pill">
              {{ strategyDateStatus.label || "日期未對齊" }}
            </span>
          </div>
          <p class="strategy-meta num">
            <template v-if="strategyMarketView && !strategyViewMeta.isQuarantined">
              方向分數 <b>{{ fmtNumber(strategyMarketView.score, 0) }}</b> · {{ strategyMarketConfidenceLabel(strategyMarketView.confidence) }}
              <template v-if="strategyMarketView.coverage_ratio != null"> · 覆蓋 {{ Math.round(Number(strategyMarketView.coverage_ratio) * 100) }}%</template>
              ·
            </template>
            {{ strategyFamilyLabel(analysis.strategy_decision.family) }}
            · 策略日 {{ strategyDateStatus.strategyDate || analysis.strategy_decision.as_of || analysis.as_of || "—" }}
            · {{ analysis.strategy_decision.signal_date ? `訊號日 ${analysis.strategy_decision.signal_date}` : "目前未觸發" }}
            · {{ strategyRegimeLabel(analysis.strategy_decision.regime) }}
          </p>
          <div v-if="strategyViewDrivers.length || strategyThemeOpportunity || strategyBlockingPills.length" class="strategy-view-drivers" aria-label="方向主要驅動與閘門">
            <span
              v-for="driver in strategyViewDrivers"
              :key="driver.id"
              :class="strategyDriverClass(driver)"
            >
              {{ strategyDriverSummary(driver) }}
            </span>
            <span v-if="strategyThemeOpportunity" class="theme-chip" title="僅作當前機會加權，不代表已實現營收">
              題材：{{ strategyThemeOpportunity.name }}（{{ strategyThemeStatusLabel(strategyThemeOpportunity.status) }}）
            </span>
            <span
              v-for="pill in strategyBlockingPills"
              :key="pill.key"
              :class="['blocker-chip', `is-${pill.tone}`]"
              :title="pill.title || undefined"
            >
              {{ pill.label }}
            </span>
          </div>
        </div>
        <div class="strategy-decision-action">
          <strong v-if="strategyDateStatus.isHistorical">
            {{ analysis.strategy_decision.is_active_signal === false ? "歷史判定" : "歷史訊號" }}（原：{{ strategyDecisionLabel(strategyEffectiveDecision) }}）
          </strong>
          <strong v-else-if="!strategyDateStatus.isConsistent">
            {{ strategyDateStatus.label || "日期未對齊" }}
          </strong>
          <strong v-else>{{ strategyDecisionLabel(strategyEffectiveDecision) }}</strong>
          <small v-if="strategyExecutionActive">{{ strategyChaseLabel(analysis.strategy_decision.integrated?.chase || analysis.strategy_decision.chase) }}</small>
          <div class="strategy-action-links">
            <router-link v-if="analysis.strategy_decision.is_active_signal !== false && stockId" :to="{ path: '/strategies', query: { stock_id: stockId } }">策略訊號</router-link>
            <router-link :to="{ path: '/strategies', query: { family: analysis.strategy_decision.family } }">完整回測 →</router-link>
          </div>
        </div>
      </div>

      <div
        v-if="strategyAlignment.status === 'diverged' && strategyAlignment.summary"
        :class="['strategy-reconcile-note', `is-${strategyAlignment.severity || 'info'}`]"
        role="status"
      >
        <strong>判讀差異</strong>
        <span>{{ strategyAlignment.summary }}</span>
      </div>

      <div v-if="strategyDateStatus.isHistorical" class="strategy-historical-banner" role="status">
        <strong>{{ strategyDateStatus.detail }}</strong>
        <span>最新 K 線領先盤後策略基準日，舊訊號僅供歷史檢視，暫不提供可執行進場、停損或目標價。</span>
      </div>
      <div v-else-if="!strategyDateStatus.isConsistent" class="strategy-historical-banner" role="status">
        <strong>{{ strategyDateStatus.detail || "策略與 K 線日期未對齊" }}</strong>
        <span>確認日期一致前，暫不提供可執行進場、停損或目標價。</span>
      </div>

      <div v-if="strategyMarketView?.quality_status === 'quarantined'" class="strategy-quality-veto">
        <strong>資料品質隔離：方向僅保留低信心觀察</strong>
        <span>{{ strategyQualitySummary(strategyMarketView) }}</span>
      </div>

      <div v-if="analysis.strategy_decision.exit_alert?.triggered" class="strategy-exit-alert">
        <strong>
          {{ strategyDateStatus.isHistorical ? `歷史出場警戒（策略日 ${strategyDateStatus.strategyDate}）：當時主力與投信同步轉賣，請待最新完整分析更新` : "主力與投信同步轉賣：避開新倉，持股檢查減碼／出場" }}
        </strong>
        <FactorStateBadges :items="analysis.strategy_decision.exit_alert.factors" polarity="risk" />
      </div>

      <div class="strategy-decision-grid">
        <div v-if="!strategyExecutionActive" class="strategy-watch-condition">
          <template v-if="strategyDateStatus.isHistorical || !strategyDateStatus.isConsistent">
            <span>執行狀態</span>
            <strong>目前不提供進場、停損或目標價</strong>
            <small v-if="strategyDateStatus.isHistorical">待完整盤後分析更新至 {{ strategyDateStatus.latestKlineDate }} 後重新評估。</small>
            <small v-else>待策略與 K 線日期確認一致後再行評估。</small>
          </template>
          <template v-else-if="analysis.strategy_decision.evidence_gate?.actionable === false">
            <span>樣本外執行門檻未通過（僅研究觀察）</span>
            <strong class="num">
              淨期望 {{ fmtPct(analysis.strategy_decision.evidence_gate.avg_return_pct) }}
              · PF {{ fmtNumber(analysis.strategy_decision.evidence_gate.profit_factor, 2) }}
              · n={{ formatInteger(analysis.strategy_decision.evidence_gate.sample_count) }}
            </strong>
            <small>門檻未達標前不提供可執行進場、停損或目標價。</small>
          </template>
          <template v-else>
            <span>下一步觀察條件</span>
            <strong>{{ strategyWatchCondition(analysis.strategy_decision) }}</strong>
            <small>尚未觸發可執行條件，不顯示進場、停損或目標價。</small>
          </template>
        </div>
        <div v-if="strategyExecutionActive">
          <span>{{ strategyEffectiveDecision === "buy_on_confirmation" ? "建議進場區" : "條件觀察區" }}</span>
          <strong class="num">{{ strategyRange(analysis.strategy_decision.entry?.range) }}</strong>
          <small class="num">有效 {{ analysis.strategy_decision.entry?.valid_bars ?? "-" }} 根 K</small>
        </div>
        <div v-if="strategyExecutionActive">
          <span>{{ strategyUsesTimeExit(analysis.strategy_decision) ? "災難停損 / 時間出場" : "防守 / 時間出場" }}</span>
          <strong class="num">{{ fmtNumber(analysis.strategy_decision.exit?.stop, 2) }}</strong>
          <small v-if="strategyUsesTimeExit(analysis.strategy_decision)" class="num">{{ analysis.strategy_decision.exit?.time_stop_days ?? "-" }} 日收盤出場（期間僅保留災難停損）</small>
          <small v-else class="num">{{ analysis.strategy_decision.exit?.time_stop_days ?? "-" }} 日 · 移動停利 {{ fmtPct(analysis.strategy_decision.exit?.trailing_stop_pct) }}</small>
        </div>
        <div v-if="strategyExecutionActive">
          <span>{{ strategyUsesTimeExit(analysis.strategy_decision) ? "出場規則" : "目標價" }}</span>
          <strong class="num">{{ strategyUsesTimeExit(analysis.strategy_decision) ? `${analysis.strategy_decision.exit?.time_stop_days ?? "-"} 日時間出場` : strategyTargets(analysis.strategy_decision.exit?.targets) }}</strong>
          <small v-if="strategyUsesTimeExit(analysis.strategy_decision)">不設固定或移動停利</small>
          <small v-else class="num">風險報酬比 {{ fmtNumber(analysis.strategy_decision.risk_reward, 2) }}</small>
        </div>
        <div class="strategy-evidence-metric">
          <span>市場樣本外證據</span>
          <strong class="num" :class="metricTone(analysis.strategy_decision.backtest?.walk_forward_market?.avg_return_pct)">
            {{ analysis.strategy_decision.family === "distribution_warning" ? "避跌效益" : "淨平均" }} {{ fmtPct(analysis.strategy_decision.backtest?.walk_forward_market?.avg_return_pct) }}
          </strong>
          <small class="num">勝率 {{ fmtPct(analysis.strategy_decision.backtest?.walk_forward_market?.win_rate_pct) }} · n={{ formatInteger(analysis.strategy_decision.backtest?.walk_forward_market?.sample_count) }}</small>
        </div>
      </div>

      <div v-if="strategyConfirmationOrderActive" class="strategy-confirmation-order">
        <div class="sco-head">
          <strong>{{ analysis.strategy_decision.confirmation_order.label || "隔日轉強確認觸價買單（停損限價 +1%～+3%）" }}</strong>
          <span class="sco-pill num">{{ analysis.strategy_decision.confirmation_order.valid_sessions || 1 }} 日有效 · 智慧條件單</span>
        </div>
        <div class="sco-grid num">
          <div>
            <span>觸價啟動 → 最高限價</span>
            <strong>{{ fmtNumber(analysis.strategy_decision.confirmation_order.trigger_price, 2) }} → {{ fmtNumber(analysis.strategy_decision.confirmation_order.limit_cap_price, 2) }}</strong>
            <small>突破昨收 +{{ fmtNumber(analysis.strategy_decision.confirmation_order.trigger_pct ?? 1, 0) }}% 啟動，不追逾 +{{ fmtNumber(analysis.strategy_decision.confirmation_order.limit_cap_pct ?? 3, 0) }}%</small>
          </div>
          <div>
            <span>對應災難停損</span>
            <strong>{{ strategyConfirmationStopLabel }}</strong>
            <small>-{{ fmtNumber(analysis.strategy_decision.confirmation_order.stop_pct, 0) }}% · {{ analysis.strategy_decision.confirmation_order.time_stop_days ?? "-" }} 日時間出場</small>
          </div>
          <div>
            <span>樣本外觸價表現</span>
            <strong :class="metricTone(analysis.strategy_decision.confirmation_order.oos_comparison?.avg_return_pct)">
              {{ fmtPct(analysis.strategy_decision.confirmation_order.oos_comparison?.avg_return_pct) }}
            </strong>
            <small>
              成交率 {{ fmtNumber(analysis.strategy_decision.confirmation_order.oos_comparison?.fill_rate_pct, 1) }}%
              · PF {{ fmtNumber(analysis.strategy_decision.confirmation_order.oos_comparison?.profit_factor, 2) }}
            </small>
          </div>
        </div>
        <p class="sco-note num">
          <span v-if="analysis.strategy_decision.confirmation_order.oos_comparison?.slip30_avg_return_pct != null">
            30bps 重滑價壓力 {{ fmtPct(analysis.strategy_decision.confirmation_order.oos_comparison.slip30_avg_return_pct) }} ·
          </span>
          <span v-if="analysis.strategy_decision.confirmation_order.oos_comparison?.missed_signals_open_avg_pct != null">
            濾除未成交弱勢均報 {{ fmtPct(analysis.strategy_decision.confirmation_order.oos_comparison.missed_signals_open_avg_pct) }} ·
          </span>
          須使用券商智慧條件單且具盤中滑價風險；未達觸價或跳空逾上限未回落則自動不成交。
        </p>
      </div>

      <details class="ui-disclosure strategy-more">
        <summary>
          籌碼確認、綜合分數與規則說明
          <span v-if="analysis.strategy_decision.chip_confirmation" class="muted num">
            （籌碼 {{ analysis.strategy_decision.chip_confirmation.pass_count }}/{{ analysis.strategy_decision.chip_confirmation.required_count }}<template v-if="analysis.strategy_decision.integrated?.setup_score != null"> · 綜合 {{ fmtNumber(analysis.strategy_decision.integrated.setup_score, 0) }} 分</template>）
          </span>
        </summary>
        <div class="ui-disclosure__body strategy-more-body">
          <div v-if="analysis.strategy_decision.chip_confirmation" class="strategy-chip-confirmation">
            <FactorStateBadges :items="analysis.strategy_decision.chip_confirmation.factors" />
            <small>近期籌碼通過 {{ analysis.strategy_decision.chip_confirmation.pass_count }}/{{ analysis.strategy_decision.chip_confirmation.required_count }}；缺資料或過期不強行視同失敗或通過，不納入長期技術回測。</small>
          </div>
          <div v-if="analysis.strategy_decision.integrated" class="strategy-integrated-line num">
            <span>綜合分數 <b>{{ fmtNumber(analysis.strategy_decision.integrated.setup_score, 0) }}</b></span>
            <span>估值 <b>{{ analysis.strategy_decision.integrated.valuation_tier || "未知" }}</b></span>
            <span v-if="analysis.strategy_decision.integrated.risk_flags?.length" class="negative">風險：{{ analysis.strategy_decision.integrated.risk_flags.join("、") }}</span>
          </div>
          <p class="strategy-decision-note">訊號收盤後成立、次日開盤計入交易成本進場；分點與集保依實際覆蓋期判讀，未觸發或 K 線領先策略日時不提供可執行價位。</p>
        </div>
      </details>
    </section>

    <div v-if="!isGlobal" class="analysis-grid">
      <div v-if="chip || chipLoading || chipError" class="card chip-block">
        <div class="section-head">
          <div class="head-inline">
            <h3>籌碼與集保</h3>
            <span class="ui-pill muted">近5日＋20日綜合籌碼</span>
            <span v-if="chip?.as_of" class="ui-pill muted num">資料日 {{ chip.as_of }}</span>
            <span v-if="chipAsOfMismatch" class="ui-pill warn">與 K 線最新日不同</span>
          </div>
          <router-link :to="`/key-branch?stock_id=${stockId}`">查看分點角力 →</router-link>
        </div>
        <p v-if="chipLoading" class="muted">籌碼資料讀取中…</p>
        <p v-else-if="chipError" class="error">{{ chipError }}</p>
        <template v-else-if="chip">
          <div class="chip-metrics">
            <div class="chip-item" title="最新交易日法人合計淨額佔成交量；若無法人則改以分點合計淨額。數值越高偏買盤、越低偏賣壓。">
              <p class="k">最新單日主力比</p>
              <p class="v num" :class="metricTone(chip.main_force_ratio_pct, true)">
                {{ fmtPct(chip.main_force_ratio_pct) }}
              </p>
              <p v-if="mainForceSub" class="chip-sub num">{{ mainForceSub }}</p>
            </div>
            <div class="chip-item" title="集保股東戶數週變化；戶數下降常見於籌碼集中。">
              <p class="k">集保週變化</p>
              <p class="v num" :class="chipCustodianStale ? 'tone-na' : metricTone(chip.custodian_change_rate_pct, false)">
                {{ chipCustodianStale ? "資料較舊" : fmtPct(chip.custodian_change_rate_pct) }}
              </p>
              <p v-if="chip.custodian?.current_people != null" class="chip-sub num">
                {{ formatInteger(chip.custodian.current_people) }} 戶（{{ chip.custodian.current_date }}<template v-if="chipCustodianStale">・已過期</template>）
                <template v-if="chip.custodian.previous_people != null">／前期 {{ formatInteger(chip.custodian.previous_people) }} 戶</template>
              </p>
            </div>
            <div class="chip-item" title="股價相對近 20 日全市場量加權均價位置；高於成本代表近期買盤獲利。">
              <p class="k">20日成本位置</p>
              <p class="v num" :class="metricTone(chip.profit_ratio_pct, true)">
                {{ fmtPct(chip.profit_ratio_pct) }}
              </p>
              <p class="chip-sub">相對近 20 日量加權均價</p>
            </div>
          </div>

          <div class="chip-conclusion">
            <span class="tag-chip" :class="chipSummary.level">{{ chipSummary.label }}</span>
            <span class="chip-reason">{{ chipSummary.reason }}</span>
            <span v-if="analysis?.chip_conclusion?.method" class="muted small">（口徑：{{ analysis.chip_conclusion.method }}）</span>
            <span v-if="chip.custodian?.snapshot_count < 2" class="muted small">（集保目前 {{ chip.custodian?.snapshot_count || 0 }} 期，待累積第二期計算週變化）</span>
          </div>

          <div v-if="institutional?.institutions?.length" class="institution-panel">
            <div v-for="row in institutional.institutions" :key="row.id" class="institution-row">
              <div><strong>{{ row.label }}</strong><span>{{ row.streak_days ? `${row.streak_side === 'buy' ? '連買' : '連賣'} ${row.streak_days} 日` : '近期無連續方向' }}</span></div>
              <div><span>近 5 日</span><strong class="num" :class="metricTone(row.net_5d_lots, true)">{{ signedInteger(row.net_5d_lots) }} 張</strong></div>
              <div><span>近 20 日</span><strong class="num" :class="metricTone(row.net_20d_lots, true)">{{ signedInteger(row.net_20d_lots) }} 張</strong></div>
              <div><span>推估成本</span><strong class="num">{{ fmtNumber(row.estimated_buy_cost, 2) }}</strong></div>
            </div>
            <div v-if="institutional.signals?.length" class="behavior-signals">
              <div v-for="signal in institutional.signals" :key="signal.title" :class="['behavior-signal', signal.tone]">
                <strong>{{ signal.title }}</strong><span>{{ signal.detail }}</span>
              </div>
            </div>
          </div>

          <div v-if="tf === 'D' && (chipSeries?.items?.length || chipSeriesLoading)" class="chip-series-block">
            <h4>近 {{ chipSeries?.items?.length || 20 }} 交易日籌碼走勢</h4>
            <p v-if="chipSeriesLoading" class="muted">走勢圖載入中…</p>
            <div v-else class="chip-mini-grid">
              <div class="chip-mini">
                <p class="chip-mini-t">主力佔比 %（法人或分點）</p>
                <div ref="chipChartMainEl" class="chip-mini-el"></div>
              </div>
              <div class="chip-mini">
                <p class="chip-mini-t">集保戶數變化 %</p>
                <div ref="chipChartCustEl" class="chip-mini-el"></div>
              </div>
              <div class="chip-mini">
                <p class="chip-mini-t">20 日量加權成本位置 %</p>
                <div ref="chipChartProfitEl" class="chip-mini-el"></div>
              </div>
            </div>
          </div>

          <details class="ui-disclosure card-disclosure">
            <summary>籌碼指標與計算說明</summary>
            <div class="ui-disclosure__body chip-help">
              <p><strong>最新單日主力比：</strong>最新一日法人合計淨額佔成交量；無法人資料時改採分點淨額，數值越高偏買盤。</p>
              <p><strong>集保週變化：</strong>股東戶數週變動率；戶數下降常見於籌碼集中（超過 21 日未更新不納入投票）。</p>
              <p><strong>20日成本位置：</strong>股價相對近 20 日全市場量加權均價位置；高於成本顯示近期買盤處於獲利區。</p>
              <p v-if="analysis?.chip_conclusion?.method"><strong>綜合籌碼判定：</strong>{{ analysis.chip_conclusion.method }}。</p>
              <p v-if="institutional?.method_note">{{ institutional.method_note }}</p>
            </div>
          </details>
        </template>
      </div>

      <div v-if="valuation" class="card fundamental-block">
        <div class="section-head">
          <div class="head-inline">
            <h3>基本面與估值</h3>
            <span class="ui-pill muted">{{ forecastMethodText }}</span>
          </div>
          <router-link :to="{ path: '/valuation', query: { stock_id: stockId } }">完整估值卡 →</router-link>
        </div>
        <div class="valuation-provenance num">
          <span>基準日 {{ valuationAsOf || EM_DASH }}</span>
          <span>財報 {{ valuationLatestEpsQuarter || EM_DASH }}</span>
          <span>深度 {{ valuationMonthsCovered != null ? `${valuationMonthsCovered} 月` : EM_DASH }} / {{ valuationEpsQuartersCount != null ? `${valuationEpsQuartersCount} 季` : EM_DASH }}</span>
          <span>依據 {{ valuationBandSourceText }}</span>
        </div>
        <p v-if="valuationFreshness.hasKlineLag" class="valuation-lag-note" role="status">
          {{ valuationFreshness.lagNotice }}
        </p>
        <div v-if="valuationQualityFlags.length" class="valuation-flag-list">
          <span
            v-for="flag in valuationQualityFlags"
            :key="flag.key"
            class="val-flag-pill"
            :class="`is-${flag.tone}`"
            :title="flag.detail || flag.label"
          >{{ flag.shortLabel || flag.label }}</span>
        </div>
        <div class="fundamental-metrics">
          <div>
            <span>估值水位</span>
            <strong :class="valuationTierClass">{{ valuationSnapshot?.tier || EM_DASH }}</strong>
          </div>
          <div>
            <span>{{ valuationIsPs ? "目前 P/S" : "目前 PE" }}</span>
            <strong class="num">{{ valuationMultipleDisplay }}</strong>
            <small v-if="valuationPercentileMeta" class="metric-sub num">{{ valuationPercentileMeta.label }} {{ valuationPercentileMeta.value }}</small>
          </div>
          <div>
            <span>合理價 / 空間</span>
            <strong class="num">{{ formatDynamicPrice(valuationFairPrice) }}</strong>
            <small v-if="valuationUpsidePct != null" class="metric-sub num" :class="metricTone(valuationUpsidePct, true)">{{ formatSignedPercent(valuationUpsidePct, 1) }}</small>
          </div>
          <div>
            <span>{{ valuationIsPs ? "TTM EPS" : "前瞻 EPS" }}</span>
            <strong class="num">{{ formatFixed(valuationIsPs ? valuationTtmEps : valuationSnapshot?.forecast_eps, 2) }}</strong>
            <small v-if="!valuationIsPs" class="metric-sub num">TTM {{ formatFixed(valuationTtmEps, 2) }}</small>
          </div>
          <div>
            <span>月營收 YoY</span>
            <strong class="num" :class="metricTone(valuationRevenueAvgYoy, true)">{{ formatSignedPercent(valuationRevenueAvgYoy, 1) }}</strong>
          </div>
          <div>
            <span>P/B · 殖利率</span>
            <strong class="num">{{ formatPb(valuationPbRatio) }} / {{ formatPercent(valuationDividendYield, 2) }}</strong>
          </div>
        </div>
        <div class="valuation-mini-band" v-if="valuationBounds.length === 5">
          <span v-for="(tier, i) in tierNames" :key="tier" :class="['mini-tier-' + i, { active: valuationSnapshot?.tier === tier }]">{{ tier }}</span>
        </div>
        <div v-if="valuationOverlayPlan.available" class="card-footer-action">
          <button type="button" class="secondary mini-btn" @click="toggleValuationOverlay">
            {{ valuationToggleButtonText }}
          </button>
        </div>
      </div>

      <div class="card etf-block">
        <div class="section-head">
          <h3>ETF 持倉與進出</h3>
          <router-link :to="etfLookupLink">ETF 反查 →</router-link>
        </div>
        <template v-if="hasEtfActivity">
          <div class="etf-summary num">
            <div><span>持有 ETF</span><strong>{{ etfHolderCount }} 檔</strong></div>
            <div><span>合計權重</span><strong>{{ valuationFinite(etfExposure?.total_weight_pct) !== null ? formatPercent(etfExposure.total_weight_pct, 2) : (etfHolderCount === 0 ? "0.00%" : EM_DASH) }}</strong></div>
            <div>
              <span>最新淨增減</span>
              <strong :class="etfNetChangeTone" :title="etfNetChangeTooltip || undefined">{{ etfNetChangeText }}</strong>
            </div>
          </div>
          <div class="etf-meta-pills">
            <span :class="['ui-pill', etfBuyingCount > 0 ? 'pos' : 'muted', 'num']">{{ etfBuyingCount }} 買</span>
            <span :class="['ui-pill', etfSellingCount > 0 ? 'neg' : 'muted', 'num']" :title="etfExitedCount > 0 ? '賣出家數已含近期清倉退場' : undefined">{{ etfSellingCount }} 賣</span>
            <span v-if="etfExitedCount > 0" class="ui-pill warn num">近期清倉 {{ etfExitedCount }} 檔</span>
            <span v-if="etfLatestAsOf" class="ui-pill muted num">揭露 {{ etfLatestAsOf }}</span>
          </div>
        </template>
        <div v-if="visibleEtfHolders.length" class="etf-list">
          <div v-for="row in visibleEtfHolders" :key="row.etf_id">
            <div class="etf-holder-meta">
              <router-link :to="{ path: '/etf-flow', query: { etf: row.etf_id } }" class="etf-row-link">
                <strong class="num">{{ row.etf_id }}</strong>
                <span class="etf-kind-badge" :class="row.is_active ? 'is-active' : 'is-passive'">{{ row.is_active ? "主動" : "被動" }}</span>
                <span class="etf-name-text">{{ row.etf_name }}</span>
              </router-link>
              <span v-if="row.as_of" class="etf-asof num">{{ row.as_of }}</span>
            </div>
            <span class="num etf-weight-col">{{ formatPercent(row.weight_pct, 2) }}</span>
            <strong
              class="num etf-change-col"
              :class="metricTone(row.change_shares, true)"
              :title="formatExactSharesTooltip(row.change_shares, { signed: true }) || undefined"
            >{{ formatEtfRowChange(row.change_shares) }}</strong>
          </div>
        </div>
        <button
          v-if="etfHolders.length > 6"
          type="button"
          class="secondary mini-btn etf-expand-btn"
          @click="etfExpanded = !etfExpanded"
        >
          {{ etfExpanded ? "收合" : `展開全部 ${etfHolders.length} 檔` }}
        </button>
        <p v-else-if="!visibleEtfHolders.length && etfRecentExits.length" class="muted empty-state">
          目前無追蹤 ETF 持有，但最新一期有清倉退場紀錄。
        </p>
        <div v-if="etfRecentExits.length" class="etf-exits-box">
          <div class="etf-exits-head">近期清倉退場（{{ etfRecentExits.length }} 檔）</div>
          <div v-for="exit in etfRecentExits" :key="`${exit.etf_id}-${exit.cur_date || ''}`" class="etf-exit-row">
            <div class="etf-exit-top">
              <router-link :to="{ path: '/etf-flow', query: { etf: exit.etf_id } }" class="etf-row-link">
                <strong class="num">{{ exit.etf_id }}</strong>
                <span class="etf-kind-badge" :class="exit.is_active ? 'is-active' : 'is-passive'">{{ exit.is_active ? "主動" : "被動" }}</span>
                <span class="etf-name-text">{{ exit.etf_name }}</span>
              </router-link>
              <strong
                class="num etf-change-col"
                :class="metricTone(etfExitChangeShares(exit), true)"
                :title="formatExactSharesTooltip(etfExitChangeShares(exit), { signed: true }) || undefined"
              >{{ formatEtfRowChange(etfExitChangeShares(exit)) }}</strong>
            </div>
            <div class="etf-exit-sub num">
              <span>{{ exit.prev_date || EM_DASH }} → {{ exit.cur_date || EM_DASH }}</span>
              <span>{{ valuationFinite(exit.prev_weight_pct) !== null ? `原 ${formatPercent(exit.prev_weight_pct, 2)} → 0%` : "原權重 — → 0%" }}</span>
            </div>
          </div>
        </div>
        <p v-if="!hasEtfActivity" class="muted empty-state">目前追蹤 ETF 未持有此股，或持股快照尚未完成。</p>
        <p v-if="etfExposure?.signal" class="ui-note card-note">{{ etfSignalLabel(etfExposure.signal) }}</p>
      </div>

      <div class="card derivatives-block">
        <div class="section-head">
          <h3>可轉債、期貨與權證</h3>
          <span class="ui-pill pos">官方日資料</span>
        </div>
        <template v-if="derivatives?.convertible_bonds?.length">
          <div v-for="cb in derivatives.convertible_bonds" :key="cb.bond_code" class="derivative-row">
            <div><strong>{{ cb.short_name || cb.bond_code }}</strong><span class="num">{{ cb.bond_code }} · 到期 {{ cb.maturity_date }}</span></div>
            <div><span>發行轉換價</span><strong class="num">{{ fmtNumber(cb.conversion_price, 2) }}</strong></div>
            <div><span>未償比例</span><strong class="num">{{ fmtNumber(cb.outstanding_pct, 1) }}%</strong></div>
            <em :class="'derivative-signal ' + cb.signal">{{ cbSignalLabel(cb.signal) }}</em>
          </div>
        </template>
        <template v-if="derivatives?.stock_futures?.length">
          <div v-for="future in derivatives.stock_futures.slice(0, 2)" :key="future.contract + future.contract_month" class="derivative-row future-row">
            <div><strong class="num">{{ future.contract }} {{ future.contract_month }}</strong><span>股票期貨</span></div>
            <div><span>結算價</span><strong class="num">{{ fmtNumber(future.settlement_price, 2) }}</strong></div>
            <div><span>期現價差</span><strong class="num" :class="metricTone(future.basis_pct, true)">{{ fmtPct(future.basis_pct) }}</strong></div>
            <div><span>未平倉</span><strong class="num">{{ formatInteger(future.open_interest) }}</strong></div>
          </div>
        </template>
        <p v-if="!derivatives?.convertible_bonds?.length && !derivatives?.stock_futures?.length" class="muted empty-state">
          目前無掛牌可轉債或股票期貨契約。
        </p>
        <div v-if="warrants?.as_of" class="warrant-box">
          <div class="warrant-head"><strong>權證大額活動代理</strong><span class="num">{{ warrants.as_of }}</span></div>
          <div class="warrant-metrics num">
            <div><span>認購占比</span><strong>{{ fmtNumber(warrants.call_share_pct, 1) }}%</strong></div>
            <div><span>認售占比</span><strong>{{ fmtNumber(warrants.put_share_pct, 1) }}%</strong></div>
            <div><span>近期倍數</span><strong>{{ warrants.turnover_multiple == null ? '基準建立中' : `${fmtNumber(warrants.turnover_multiple, 2)}x` }}</strong></div>
          </div>
          <p :class="['warrant-signal', warrants.impact]">{{ warrantSignalLabel(warrants.signal) }}</p>
        </div>
        <details v-if="derivatives?.interpretation?.basis || warrants?.proxy_note" class="ui-disclosure card-disclosure">
          <summary>名詞與代理口徑說明</summary>
          <div class="ui-disclosure__body chip-help">
            <p v-if="derivatives?.interpretation?.basis">{{ derivatives.interpretation.basis.meaning }} {{ derivatives.interpretation.basis.thresholds }}</p>
            <p v-if="warrants?.proxy_note">{{ warrants.proxy_note }}</p>
          </div>
        </details>
      </div>

      <div v-if="supplyChain" class="card supply-chain-block">
        <div class="section-head">
          <h3>產業定位與價格傳導</h3>
          <router-link :to="supplyChain.map_link || `/industry-map?segment=${selectedSegmentId}&stock_id=${stockId}`">開啟產業地圖 →</router-link>
        </div>

        <div class="supply-tags">
          <button
            v-for="seg in supplyChain.segments || []"
            :key="seg.id"
            type="button"
            :class="[
              'segment-tag',
              selectedSegmentId === seg.id ? 'active' : '',
              seg.source === 'aistockmap_reference' || seg.review_status === 'external_unverified'
                ? 'reference'
                : (seg.is_primary ? 'primary' : 'secondary'),
            ]"
            @click="selectedSegmentId = seg.id"
          >
            {{ seg.name }}<em v-if="seg.source === 'aistockmap_reference' || seg.review_status === 'external_unverified'">候選</em><em v-else-if="seg.is_primary">主</em>
          </button>
          <span v-for="tag in (supplyChain.tags || []).slice(0, 6)" :key="tag" class="topic-tag">{{ tag }}</span>
        </div>

        <p v-if="activeSupplyView.reference_only" class="external-segment-note">
          此為外部未覆核候選分類，僅顯示產業位置；正式價格傳導、咽喉分數與事件不套用於此公司。
        </p>

        <div class="position-line">
          <div><span>產業環節</span><strong>{{ activeSupplyView.stage }} · {{ activeSupplyView.position }}</strong></div>
          <div><span>議價能力</span><strong>{{ activeSupplyView.pricing_power }}</strong></div>
        </div>

        <div v-if="supplyChain.active_path?.length" class="active-path">
          <template v-for="(node, index) in supplyChain.active_path" :key="node.id">
            <span>{{ node.name }}</span><b v-if="index < supplyChain.active_path.length - 1">→</b>
          </template>
        </div>

        <div class="chain-flow">
          <div class="chain-node">
            <span>上游環節</span>
            <strong>{{ (activeSupplyView.upstream?.segments || []).map(s => s.name).join(' / ') || '—' }}</strong>
          </div>
          <div class="chain-arrow">→</div>
          <div class="chain-node current">
            <span>目前環節 · 台股同業</span>
            <strong>{{ activeSupplyView.position || supplyChain.precise_group || supplyChain.industry }}</strong>
            <div class="chain-links">
              <router-link
                v-for="row in activeSupplyView.peers?.stocks || []"
                :key="row.stock_id"
                :to="`/chart?stock_id=${row.stock_id}`"
              >{{ row.name }} <span class="num">{{ row.stock_id }}</span></router-link>
              <span v-if="!(activeSupplyView.peers?.stocks || []).length" class="muted small">尚無其他同業映射</span>
            </div>
          </div>
          <div class="chain-arrow">→</div>
          <div class="chain-node">
            <span>下游環節</span>
            <strong>{{ (activeSupplyView.downstream?.segments || []).map(s => s.name).join(' / ') || '—' }}</strong>
          </div>
        </div>

        <section v-if="supplyChain.company_profile || supplyChain.themes?.length" class="company-profile-card">
          <header>
            <div>
              <span :class="['profile-source-badge', profileSourceClass(supplyChain.profile_source_status)]">{{ profileSourceLabel(supplyChain.profile_source_status) }}</span>
              <strong>{{ supplyChain.company_profile?.positioning || supplyChain.position || "業務定位待補" }}</strong>
            </div>
            <small v-if="supplyChain.company_profile?.reviewed_at" class="num">{{ profileDateLabel(supplyChain.profile_source_status) }} {{ supplyChain.company_profile.reviewed_at }}</small>
          </header>
          <p>{{ supplyChain.company_profile?.summary || "目前僅完成產業環節映射，公司業務概述仍待補充。" }}</p>
          <div v-if="supplyChain.themes?.length" class="company-theme-list">
            <article v-for="theme in supplyChain.themes" :key="`${theme.name}-${theme.status}`" :class="themeStatusClass(theme.status)">
              <div>
                <span>{{ themeStatusLabel(theme.status) }}</span>
                <strong>{{ theme.name }}</strong>
                <em v-if="theme.confidence != null" class="num">信心 {{ Math.round(Number(theme.confidence) * 100) }}%</em>
              </div>
              <p>{{ theme.note || themeStatusNote(theme.status) }}</p>
            </article>
          </div>
          <details
            v-if="supplyChain.company_profile?.products?.length || supplyChain.company_profile?.external_reference_summary || supplyChain.company_profile?.reference_classifications?.length || supplyChain.company_profile?.tpex_reference_classifications?.length || supplyChain.company_profile?.sources?.length || hasSpeculativeThemes"
            class="ui-disclosure profile-disclosure"
          >
            <summary>產品項目、外部參考分類與資料來源</summary>
            <div class="ui-disclosure__body">
              <div v-if="supplyChain.company_profile?.products?.length" class="company-product-tags">
                <small>{{ profileProductsLabel(supplyChain.profile_source_status) }}</small>
                <span v-for="product in supplyChain.company_profile.products" :key="product">{{ product }}</span>
              </div>
              <aside v-if="supplyChain.company_profile?.external_reference_summary" class="external-reference-profile">
                <strong>AI 產業地圖外部參考（未逐檔覆核）</strong>
                <small v-if="supplyChain.company_profile?.external_reference_snapshot" class="num">快照 {{ supplyChain.company_profile.external_reference_snapshot }}</small>
                <p>{{ supplyChain.company_profile.external_reference_summary }}</p>
                <div v-if="supplyChain.company_profile?.external_reference_classifications?.length" class="external-classification-tags">
                  <span v-for="item in supplyChain.company_profile.external_reference_classifications" :key="`${item.name}-${item.exposure}`">{{ item.name }}<em v-if="item.exposure">／{{ item.exposure }}曝險</em></span>
                </div>
              </aside>
              <div v-if="supplyChain.company_profile?.reference_classifications?.length && !supplyChain.company_profile?.external_reference_classifications?.length" class="external-classification-block">
                <small>AI 產業地圖候選分類（未逐檔覆核）</small>
                <div class="external-classification-tags"><span v-for="item in supplyChain.company_profile.reference_classifications" :key="`${item.name}-${item.exposure}`">{{ item.name }}<em v-if="item.exposure">／{{ item.exposure }}曝險</em></span></div>
              </div>
              <div v-if="supplyChain.company_profile?.tpex_reference_classifications?.length" class="external-classification-block">
                <small>TPEx 產業階層參考（未納入正式訊號）</small>
                <div class="external-classification-tags"><span v-for="item in supplyChain.company_profile.tpex_reference_classifications" :key="item.code">{{ item.path_label }}</span></div>
                <em v-if="supplyChain.company_profile?.tpex_reference_more_count">另有 {{ supplyChain.company_profile.tpex_reference_more_count }} 項未展開</em>
              </div>
              <p v-if="hasSpeculativeThemes" class="theme-opportunity-note">
                驗證、放量與市場敘事題材僅供機會觀察，不等同已量產或已形成營收。
              </p>
              <div v-if="supplyChain.company_profile?.sources?.length" class="company-profile-sources">
                <a v-for="source in supplyChain.company_profile.sources" :key="source.url" :href="source.url" target="_blank" rel="noopener noreferrer">{{ source.title || "公司資料來源" }}</a>
              </div>
            </div>
          </details>
        </section>

        <div v-if="!activeSupplyView.reference_only && supplyChain.transmission?.length" class="transmission-cards">
          <div v-for="(item, idx) in supplyChain.transmission" :key="idx" :class="['transmission-card', item.type]">
            <div class="transmission-head">
              <span>{{ transmissionTypeLabel(item.type) }}</span>
              <em class="num">{{ transmissionDirectionLabel(item.direction) }} · 信心 {{ Math.round(Number(item.confidence || 0) * 100) }}%</em>
            </div>
            <p>{{ item.impact }}</p>
            <p v-if="item.path_label" class="transmission-path">{{ item.path_label }}<span v-if="item.as_of" class="num"> · {{ String(item.as_of).slice(0, 10) }}</span></p>
            <ul v-if="item.evidence?.length"><li v-for="(ev, eidx) in item.evidence" :key="eidx">{{ ev }}</li></ul>
            <div v-if="item.sources?.length" class="transmission-sources">
              <a v-for="(source, sourceIdx) in item.sources" :key="sourceIdx" :href="source.url" target="_blank" rel="noopener noreferrer">來源 {{ sourceIdx + 1 }}</a>
            </div>
          </div>
        </div>
        <p v-else-if="activeSupplyView.pricing_logic" class="pricing-logic">{{ activeSupplyView.pricing_logic }}</p>

        <div v-if="!activeSupplyView.reference_only && supplyChain.chokepoint" class="chokepoint-card">
          <div class="chokepoint-head">
            <strong>咽喉／漲價壓力</strong>
            <span class="num" :class="chokepointTone(supplyChain.chokepoint.score)">{{ supplyChain.chokepoint.score }}/100</span>
          </div>
          <ul v-if="supplyChain.chokepoint.evidence?.length">
            <li v-for="(ev, idx) in supplyChain.chokepoint.evidence" :key="idx">{{ ev }}</li>
          </ul>
          <p v-else class="muted small">尚無足夠證據計算咽喉分數。</p>
        </div>

        <details
          v-if="(activeSupplyView.global_leaders || []).length || activeSupplyView.events?.length || supplyChain.method_note"
          class="ui-disclosure card-disclosure"
        >
          <summary>
            海外龍頭指標與近期環節事件
            <span class="muted num">（{{ (activeSupplyView.global_leaders || []).length }} 指標 · {{ (activeSupplyView.events || []).length }} 事件）</span>
          </summary>
          <div class="ui-disclosure__body">
            <div v-if="activeSupplyView.events?.length" class="supply-events">
              <strong>近期環節事件</strong>
              <a v-for="event in activeSupplyView.events" :key="event.event_id" :href="event.source_url" target="_blank" rel="noopener noreferrer">
                <span>{{ supplyEventLabel(event.event_type) }}</span>{{ event.title }}
                <em class="num">{{ event.effective_date || String(event.published_at || '').slice(0, 10) }}<template v-if="event.is_stale"> · 已過期</template></em>
              </a>
            </div>
            <div v-if="(activeSupplyView.global_leaders || []).length" class="global-leaders">
              <div v-for="leader in activeSupplyView.global_leaders" :key="leader.symbol" class="leader-row">
                <div>
                  <router-link v-if="globalLeaderChartLink(leader)" :to="globalLeaderChartLink(leader)"><strong>{{ leader.name }}</strong></router-link>
                  <strong v-else>{{ leader.name }}</strong>
                  <span class="num">{{ leader.symbol }} · {{ leader.date || '等待更新' }}</span>
                  <em v-if="leader.role" class="role-badge">{{ leader.role }}</em>
                  <em v-if="leader.trend" :class="['trend-badge', leader.trend]">{{ trendLabel(leader.trend) }}</em>
                  <em v-else-if="leader.status === 'pending_refresh'" class="trend-badge pending">待更新</em>
                </div>
                <strong class="num">{{ leader.price == null ? '—' : `${leader.currency || ''} ${fmtNumber(leader.price, 2)}` }}</strong>
                <div class="leader-changes num">
                  <em :class="metricTone(leader.change_pct, true)">{{ fmtPct(leader.change_pct) }}</em>
                  <small v-if="leader.ret_20d != null">20日 {{ fmtPct(leader.ret_20d) }}</small>
                  <small v-if="leader.ret_60d != null">60日 {{ fmtPct(leader.ret_60d) }}</small>
                </div>
                <a v-if="leader.headlines?.[0]?.url" :href="leader.headlines[0].url" target="_blank" rel="noopener">{{ leader.headlines[0].title }}</a>
                <span v-else-if="leader.status === 'pending_refresh'" class="muted small">海外指標待排程更新</span>
              </div>
            </div>
            <p v-if="supplyChain.method_note" class="muted small supply-note">{{ supplyChain.method_note }}</p>
          </div>
        </details>
      </div>
    </div>

    <div v-if="bars.length && !isGlobal" class="card kb-block">
      <div class="kb-head">
        <div class="head-inline">
          <h3>關鍵分點回測（近 {{ kbResult?.lookback_days || 180 }} 日）</h3>
          <span v-if="kbResult && !kbLoading" class="ui-pill muted num">
            {{ kbResult.as_of }} · 核心 {{ kbResult.key_branch_count }} / {{ kbResult.branches_total }} · 覆蓋 {{ kbResult.coverage?.days || 0 }} 天
          </span>
          <span v-if="kbResult && !kbLoading && kbNeedBackfill" class="ui-pill warn">
            {{ isStaticApiMode ? "分點樣本偏少" : "樣本偏少，可至分點頁補抓" }}
          </span>
        </div>
        <div class="kb-actions">
          <button v-if="!isStaticApiMode && !kbResult && !kbLoading" class="secondary" @click="loadKeyBranches(false)">分析分點</button>
          <button v-if="!isStaticApiMode && kbResult && !kbLoading" class="secondary" @click="loadKeyBranches(true)">重新分析</button>
          <router-link :to="`/key-branch?stock_id=${stockId}`" class="kb-link" v-if="stockId">
            深度頁面 →
          </router-link>
        </div>
      </div>

      <p v-if="kbLoading" class="loading">分點回測中…</p>
      <p v-if="kbError" class="error">{{ kbError }}</p>
      <template v-if="kbResult && !kbLoading">
        <div v-if="kbResult.recent_battle" class="branch-battle">
          <div class="battle-head">
            <strong>近 5 日分點攻防</strong>
            <span :class="['ui-pill', kbResult.recent_battle.winner === 'buyers' ? 'pos' : kbResult.recent_battle.winner === 'sellers' ? 'neg' : 'muted']">{{ battleWinnerLabel(kbResult.recent_battle.winner) }}</span>
          </div>
          <div class="battle-sides">
            <div class="battle-side buy">
              <span>買方強度</span><strong class="num">{{ fmtNumber(kbResult.recent_battle.buyers?.score, 1) }}</strong>
              <i><b :style="{ width: `${kbResult.recent_battle.buyers?.score || 0}%` }"></b></i>
              <small class="num">{{ formatInteger(kbResult.recent_battle.buyers?.total_lots) }} 張 · 量能 {{ fmtNumber(kbResult.recent_battle.buyers?.market_volume_pct, 2) }}%</small>
            </div>
            <div class="battle-side sell">
              <span>賣方強度</span><strong class="num">{{ fmtNumber(kbResult.recent_battle.sellers?.score, 1) }}</strong>
              <i><b :style="{ width: `${kbResult.recent_battle.sellers?.score || 0}%` }"></b></i>
              <small class="num">{{ formatInteger(kbResult.recent_battle.sellers?.total_lots) }} 張 · 量能 {{ fmtNumber(kbResult.recent_battle.sellers?.market_volume_pct, 2) }}%</small>
            </div>
          </div>
          <p v-if="kbResult.recent_battle.conclusion">{{ kbResult.recent_battle.conclusion }}</p>
        </div>

        <div v-if="kbResult.recent_buying?.length || kbResult.recent_selling?.length" class="recent-branch-flow">
          <div>
            <span>近 5 日主要買方（點擊疊圖）</span>
            <p>
              <button v-for="row in kbResult.recent_buying || []" :key="row.securities_trader_id" type="button" class="num" @click="selectBranch(row.securities_trader_id)">
                {{ row.securities_trader }} {{ signedInteger(row.recent_5d_net) }} · 強 {{ fmtNumber(row.strength_score, 0) }}
              </button>
            </p>
          </div>
          <div>
            <span>近 5 日主要賣方（點擊疊圖）</span>
            <p>
              <button v-for="row in kbResult.recent_selling || []" :key="row.securities_trader_id" type="button" class="num" @click="selectBranch(row.securities_trader_id)">
                {{ row.securities_trader }} {{ signedInteger(row.recent_5d_net) }} · 強 {{ fmtNumber(row.strength_score, 0) }}
              </button>
            </p>
          </div>
        </div>

        <details v-if="kbResult.branches?.length" class="ui-disclosure card-disclosure">
          <summary>展開前 {{ Math.min(10, kbResult.branches.length) }} 大分點回測明細</summary>
          <div class="ui-disclosure__body">
            <div class="table-wrap">
              <table class="kb-table">
                <thead>
                  <tr>
                    <th>關鍵度</th>
                    <th>分點 / 屬性</th>
                    <th>事件 / 信心</th>
                    <th>T+5 報酬 / 勝率</th>
                    <th>T+10 報酬 / 勝率</th>
                    <th>隔日沖</th>
                    <th>近 5 / 20 日</th>
                    <th>最後動作</th>
                    <th>評分依據</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="b in kbResult.branches.slice(0, 10)"
                      :key="b.securities_trader_id"
                      :class="{ keyRow: b.is_key, flipRow: (b.overnight_flip_rate || 0) >= 0.7 }">
                    <td class="num">
                      <span class="kb-score">{{ b.key_score?.toFixed(0) }}</span>
                      <span v-if="b.is_key" class="kb-badge ok">關鍵</span>
                      <span v-else-if="(b.overnight_flip_rate || 0) >= 0.7" class="kb-badge bad">隔日沖</span>
                    </td>
                    <td class="kb-name">
                      <button type="button" class="kb-branch-link" @click="selectBranch(b.securities_trader_id)">{{ b.securities_trader || "-" }}</button>
                      <small class="kb-sub">{{ branchNatureLabel(b.nature_tag) }}</small>
                    </td>
                    <td class="kb-stack num">
                      <strong>{{ b.events }} 次</strong>
                      <small>信心 {{ fmtNumber(b.confidence_score, 0) }}%</small>
                    </td>
                    <td class="kb-stack num">
                      <strong :class="kbClassRet(b.edge_t5)">{{ kbFmtPct(b.edge_t5) }}</strong>
                      <small>勝率 {{ kbFmtRate(b.win_rate_t5) }}</small>
                    </td>
                    <td class="kb-stack num">
                      <strong :class="kbClassRet(b.edge_t10)">{{ kbFmtPct(b.edge_t10) }}</strong>
                      <small>勝率 {{ kbFmtRate(b.win_rate_t10) }}</small>
                    </td>
                    <td class="num" :class="kbClassFlip(b.overnight_flip_rate)">{{ kbFmtRate(b.overnight_flip_rate == null ? null : b.overnight_flip_rate * 100) }}</td>
                    <td class="kb-stack num">
                      <strong :class="metricTone(b.recent_5d_net, true)">5日 {{ signedInteger(b.recent_5d_net) }}</strong>
                      <small :class="metricTone(b.recent_20d_net, true)">20日 {{ signedInteger(b.recent_20d_net) }}</small>
                    </td>
                    <td class="num">{{ branchActionLabel(b) }}</td>
                    <td class="kb-reason">{{ (b.reasons || []).join("；") || "-" }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="muted small kb-footnote">
              券商分點屬交易通道，不等同單一帳戶。<template v-if="kbResult.recent_battle?.method"> {{ kbResult.recent_battle.method }}</template>
            </p>
          </div>
        </details>
        <p v-else class="muted empty-state">
          {{ isStaticApiMode ? "目前尚無足夠分點歷史，排程會依成交活躍度陸續補齊。" : "目前尚無足夠分點資料，可到「關鍵分點」頁面按「補抓歷史」。" }}
        </p>
      </template>
    </div>

    <div v-if="aiError" class="card"><p class="error">{{ aiError }}</p></div>

    <div v-if="patternsTried || patterns.length || patternsLoading || patternsError" class="card">
      <div class="section-head">
        <div class="head-inline">
          <h3>技術型態偵測（{{ tfLabel(tf) }}線）</h3>
          <span v-if="!isGlobal && analysis?.strategy_decision && !strategyExecutionActive" class="ui-pill muted">型態理論價位（非策略執行價）</span>
        </div>
        <span v-if="patterns.length" class="muted small">點擊卡片可疊加型態線至上方 K 線</span>
      </div>
      <p v-if="patternsLoading" class="muted">型態分析中…</p>
      <p v-if="patternsError" class="error">{{ patternsError }}</p>
      <div v-if="patterns.length" class="pattern-list">
        <div
          v-for="(p, idx) in patterns"
          :key="idx"
          :class="['pattern-item', activeIdx === idx && 'active', 'dir-' + (p.direction || 'both'), p.empirical_tier === 'low_edge' && 'is-low-edge']"
          @click="selectPattern(idx)"
        >
          <div class="ph">
            <span class="tag" :class="'dir-' + p.direction">{{ dirLabel(p.direction) }}</span>
            <span class="tag" :class="'cat-' + p.category">{{ catLabel(p.category) }}</span>
            <strong class="pname">{{ p.name_zh || p.pattern_id }}</strong>
            <span v-if="p.empirical_tier" class="lvl-mini" :class="patternTierClass(p.empirical_tier)">
              {{ patternTierLabel(p.empirical_tier) }}
            </span>
            <span v-if="p.confirmed != null || p.signal_status" class="lvl-mini" :class="patternStatusClass(p)">
              {{ patternStatusLabel(p) }}
            </span>
            <span v-if="p.trend_aligned != null" class="lvl-mini" :class="p.trend_aligned ? 'lvl-ok' : 'lvl-warn'">
              {{ p.trend_aligned ? '順勢' : '逆勢' }}
            </span>
            <span v-if="p.age_bars != null" class="lvl-mini lvl-pending num">
              {{ p.age_bars === 0 ? '當日' : `${p.age_bars}根前` }}
            </span>
            <span class="conf num" title="信賴度">{{ Math.round((p.confidence || 0) * 100) }}%</span>
          </div>
          <p class="desc" v-if="p.description">{{ p.description }}</p>
          <div class="levels num" v-if="p.entry_price != null || p.target_price != null || p.stop_loss != null">
            <span v-if="p.entry_price != null" class="lvl lvl-entry"><b>進場</b>{{ p.entry_price }}</span>
            <span v-if="p.target_price != null" class="lvl lvl-target" :class="{ up: p.direction==='bullish', dn: p.direction==='bearish' }">
              <b>滿足點</b>{{ p.target_price }}
              <em v-if="p.entry_price">({{ pct(p.target_price, p.entry_price) }})</em>
            </span>
            <span v-if="p.stop_loss != null" class="lvl lvl-stop"><b>停損</b>{{ p.stop_loss }}</span>
            <span v-if="p.volume_ratio != null || p.volume_confirmed != null" class="lvl" :class="p.volume_confirmed ? 'lvl-ok' : 'lvl-warn'">
              <b>量能</b>
              <span v-if="p.volume_ratio != null">{{ p.volume_ratio }}x</span>
              <em>{{ p.volume_confirmed ? '✓' : '未確認' }}</em>
            </span>
          </div>
          <details
            v-if="p.taiwan_stats || p.confirmation || p.typical_move || p.target_rule || p.success_rate || p.rationale || p.volume_note"
            class="ui-disclosure pattern-details"
            @click.stop
          >
            <summary>確認條件與台股實測統計</summary>
            <div class="ui-disclosure__body">
              <p class="meta tw-emp-meta" v-if="p.taiwan_stats">
                <b>台股 9 年實測（2018–2026）：</b>{{ formatTaiwanPatternStats(p.taiwan_stats) }}
              </p>
              <p class="meta" v-if="p.taiwan_stats?.taiwan_note"><b>實戰解讀：</b>{{ p.taiwan_stats.taiwan_note }}</p>
              <p class="meta" v-if="p.volume_note"><b>量能說明：</b>{{ p.volume_note }}</p>
              <p class="meta" v-if="p.confirmation"><b>確認條件：</b>{{ p.confirmation }}</p>
              <p class="meta" v-if="p.typical_move"><b>典型後續：</b>{{ p.typical_move }}</p>
              <p class="meta" v-if="p.target_rule"><b>目標估算：</b>{{ p.target_rule }}</p>
              <p class="meta" v-if="p.success_rate"><b>教科書參考（美股 Bulkowski）：</b>{{ p.success_rate }}</p>
              <p class="meta ai-rat" v-if="p.rationale"><b>AI 判讀：</b>{{ p.rationale }}</p>
            </div>
          </details>
        </div>
      </div>
      <p v-else-if="isStaticApiMode && tf !== 'D'" class="muted">目前僅預計算日線技術型態；切回「日」線即可檢視與疊加型態線。</p>
      <p v-else-if="!patternsLoading && !patternsError" class="muted">尚無明確型態，可切換週期檢視。</p>
    </div>

    <div v-if="aiResult" class="card ai-block">
      <div class="section-head">
        <h3>型態與結論</h3>
        <span class="ui-pill muted">
          {{ aiResult.engine === "gemini" ? "Gemini" : (aiResult.engine === "openai" ? "OpenAI" : "規則引擎") }}
          <template v-if="aiResult.model"> · {{ aiResult.model }}</template>
        </span>
      </div>
      <ul class="patterns">
        <li v-for="(p, i) in aiResult.patterns_observed" :key="'p' + i">{{ p }}</li>
      </ul>
      <p class="summary">{{ aiResult.pattern_summary }}</p>
      <h4>風險因子</h4>
      <ul class="risks">
        <li v-for="(r, i) in aiResult.risk_factors" :key="'r' + i">{{ r }}</li>
      </ul>
      <div class="horizons">
        <div class="hz">
          <h4>短線（數日～數週）</h4>
          <p class="stance" :class="stanceClass(aiResult.short_term?.stance)">{{ stanceLabel(aiResult.short_term?.stance) }}</p>
          <p class="conf num">信心度 {{ fmtConf(aiResult.short_term?.confidence) }}</p>
          <p class="rat">{{ aiResult.short_term?.rationale }}</p>
        </div>
        <div class="hz">
          <h4>中線（數週～數月）</h4>
          <p class="stance" :class="stanceClass(aiResult.medium_term?.stance)">{{ stanceLabel(aiResult.medium_term?.stance) }}</p>
          <p class="conf num">信心度 {{ fmtConf(aiResult.medium_term?.confidence) }}</p>
          <p class="rat">{{ aiResult.medium_term?.rationale }}</p>
        </div>
        <div class="hz">
          <h4>長線（數月以上）</h4>
          <p class="stance" :class="stanceClass(aiResult.long_term?.stance)">{{ stanceLabel(aiResult.long_term?.stance) }}</p>
          <p class="conf num">信心度 {{ fmtConf(aiResult.long_term?.confidence) }}</p>
          <p class="rat">{{ aiResult.long_term?.rationale }}</p>
        </div>
      </div>
      <details v-if="aiResult.engine === 'rules' && aiResult.ai_trace" class="ui-disclosure card-disclosure">
        <summary>引擎回退診斷</summary>
        <div class="ui-disclosure__body engine">
          Gemini：{{ aiResult.ai_trace.gemini_error || '未啟用/成功' }}；
          OpenAI：{{ aiResult.ai_trace.openai_error || '未啟用/成功' }}
        </div>
      </details>
      <p class="disc">{{ aiResult.disclaimer }}</p>
    </div>
  </div>
</template>

<script setup>
import { ref, shallowRef, onMounted, onUnmounted, nextTick, watch, computed } from "vue";
import { useRoute, useRouter } from "vue-router";
import { createChart, ColorType, LineStyle } from "lightweight-charts";
import { cachedFetch, fetchJson, fetchStaticManifest, isStaticApiMode } from "../stores/apiCache";
import {
  assessStrategyDecisionDate,
  detectStandardTrendlines,
  isStrategyDecisionExecutable,
  mergeChartMarkers,
  normalizeChartBars,
  resolveLatestKlineBarDate,
  resolveManifestKlineDate,
  selectAnalysisPatternsForTimeframe,
} from "../models/chartModel.js";
import {
  buildSignalAlignment,
  describeMarketView,
  effectiveStrategyDecision,
  hasExecutableConfirmationOrder,
  marketDriverLabel,
  selectMarketViewDrivers,
} from "../models/strategyEvidenceModel.js";
import {
  buildStockEtfExitRows,
  formatExactSharesTooltip,
  formatLots,
} from "../components/etf/etfToolModel.js";
import {
  EM_DASH,
  bandSourceLabel,
  buildValuationFreshness,
  computeFairPrice,
  computeRowPe,
  computeUpsidePct,
  describeQualityFlags,
  extractValidPriceBounds,
  formatDynamicPrice,
  formatFixed,
  formatPb,
  formatPe,
  formatPercent,
  formatRowMultiple,
  formatSignedPercent,
  isPbValuation,
  isPsValuation,
  parseMetricAnchors,
  parseNumberList,
  valuationFinite,
} from "../models/valuationModel.js";
import StockSearch from "../components/StockSearch.vue";
import FactorStateBadges from "../components/FactorStateBadges.vue";

const route = useRoute();
const router = useRouter();
const chartSearch = ref(null);
const stockId = ref("2330");
const tf = ref("D");
const chartEl = ref(null);
const loading = ref(false);
const error = ref("");
const bars = shallowRef([]);
const stockLatestKlineDate = ref(null);
const manifest = shallowRef(null);
const name = ref("");
const metaLine = ref("");
const themeInfo = ref(null);
const isGlobal = ref(false);
const globalMarket = ref("");
const globalCurrency = ref("");
const aiResult = shallowRef(null);
const aiError = ref("");
const aiAvail = ref(null);
const aiAvailLoading = ref(false);
const chip = ref(null);
const chipLoading = ref(false);
const chipError = ref("");
const chipSeries = shallowRef(null);
const chipSeriesLoading = ref(false);
const chipChartMainEl = ref(null);
const chipChartCustEl = ref(null);
const chipChartProfitEl = ref(null);
let chipMiniCharts = [];
const analysis = shallowRef(null);
const analysisError = ref("");
const valuation = shallowRef(null);
const derivatives = shallowRef(null);
const institutional = shallowRef(null);
const etfExposure = shallowRef(null);
const etfExpanded = ref(false);
const warrants = shallowRef(null);
const supplyChain = shallowRef(null);
const selectedSegmentId = ref("");
const strategyMarketView = computed(() => analysis.value?.strategy_decision?.market_view || null);
const strategyEffectiveDecision = computed(() => effectiveStrategyDecision(analysis.value?.strategy_decision));
const strategyViewMeta = computed(() => describeMarketView(strategyMarketView.value));
const strategyAlignment = computed(() => buildSignalAlignment(analysis.value));
const strategyViewDrivers = computed(() => topStrategyViewDrivers(strategyMarketView.value));
const strategyThemeOpportunity = computed(() => strategyThemeFromView(strategyMarketView.value));
const manifestKlineDate = computed(() => resolveManifestKlineDate(manifest.value));
const latestBarDate = computed(() => resolveLatestKlineBarDate(bars.value) || stockLatestKlineDate.value);
const strategyDateContext = computed(() => ({
  latestKlineDate: latestBarDate.value,
  marketKlineDate: manifestKlineDate.value,
  analysisAsOf: analysis.value?.as_of,
}));
const strategyDateStatus = computed(() =>
  assessStrategyDecisionDate(analysis.value?.strategy_decision, strategyDateContext.value)
);
const strategyExecutionActive = computed(() =>
  isStrategyDecisionExecutable(analysis.value?.strategy_decision, strategyDateContext.value)
);
const strategyConfirmationOrderActive = computed(() =>
  hasExecutableConfirmationOrder(analysis.value?.strategy_decision, strategyDateContext.value)
);
const strategyConfirmationStopLabel = computed(() => {
  const co = analysis.value?.strategy_decision?.confirmation_order;
  const low = valuationFinite(co?.stop_price_at_trigger);
  const high = valuationFinite(co?.stop_price_at_cap);
  if (low != null && high != null) {
    return low === high ? fmtNumber(low, 2) : `${fmtNumber(low, 2)}–${fmtNumber(high, 2)}`;
  }
  if (low != null) return fmtNumber(low, 2);
  if (high != null) return fmtNumber(high, 2);
  return "-";
});
const strategyBlockingPills = computed(() => {
  const sd = analysis.value?.strategy_decision;
  if (!sd || strategyExecutionActive.value || strategyDateStatus.value.isHistorical || !strategyDateStatus.value.isConsistent) {
    return [];
  }
  const pills = [];
  const eff = strategyEffectiveDecision.value;
  if (eff === "wait_chip_confirmation" && sd.chip_confirmation) {
    const pass = sd.chip_confirmation.pass_count ?? 0;
    const req = sd.chip_confirmation.required_count ?? 0;
    pills.push({
      key: "chip-gate",
      label: `籌碼待確認 ${pass}/${req}`,
      tone: "warn",
      title: sd.chip_confirmation.coverage_note || "近期籌碼條件尚未全數通過",
    });
  }
  if (eff === "wait_integrated_confirmation" && sd.integrated) {
    const flags = Array.isArray(sd.integrated.risk_flags) ? sd.integrated.risk_flags.slice(0, 2) : [];
    for (let i = 0; i < flags.length; i += 1) {
      pills.push({ key: `int-flag-${i}`, label: flags[i], tone: "warn", title: "綜合條件攔截原因" });
    }
    if (!flags.length && sd.integrated.valuation_tier) {
      pills.push({ key: "int-val", label: `估值 ${sd.integrated.valuation_tier}`, tone: "warn", title: "綜合條件攔截" });
    }
  }
  if (sd.exit_alert?.triggered) {
    pills.push({ key: "exit-alert", label: "出場警戒", tone: "neg", title: "近 5 日分點主力與近 2 日投信同步轉賣" });
  }
  return pills;
});
const hasSpeculativeThemes = computed(() => (supplyChain.value?.themes || []).some((theme) =>
  ["qualification_and_ramp_watch", "market_narrative_watch"].includes(theme?.status)
));
const activeSupplyView = computed(() => {
  const sc = supplyChain.value;
  if (!sc) {
    return {
      stage: "",
      position: "",
      pricing_power: "",
      pricing_logic: "",
      upstream: { segments: [], stocks: [] },
      peers: { segments: [], stocks: [] },
      downstream: { segments: [], stocks: [] },
      global_leaders: [],
      events: [],
      metrics: {},
    };
  }
  const sid = selectedSegmentId.value || sc.active_segment_id || sc.primary_segment?.id;
  const view = (sc.views && typeof sc.views === "object" && typeof sid === "string" && Object.hasOwn(sc.views, sid) ? sc.views[sid] : null) || null;
  if (view) return view;
  return {
    stage: sc.stage || "",
    position: sc.position || sc.primary_segment?.name || "",
    pricing_power: sc.pricing_power || "",
    pricing_logic: sc.pricing_logic || "",
    upstream: sc.upstream || { segments: [], stocks: [] },
    peers: sc.peers || { segments: [], stocks: [] },
    downstream: sc.downstream || { segments: [], stocks: [] },
    global_leaders: sc.global_leaders || [],
    events: sc.events || [],
    metrics: sc.metrics || {},
  };
});
const tierNames = ["特價", "便宜", "合理", "偏高", "昂貴", "瘋狂"];
const tierBoundaryNames = ["特價≤", "便宜≤", "合理≤", "偏高≤", "昂貴≤"];

// 型態偵測狀態
const patterns = ref([]);
const patternsLoading = ref(false);
const patternsError = ref("");
const patternsTried = ref(false);
const activeIdx = ref(-1);

// 疊加型態線選項
const showMA20 = ref(true);
const showBoll = ref(false);
const showSR = ref(true);
const showTrend = ref(false);
const showValuation = ref(false);
const srLookback = ref(60);
const srAnalysis = computed(() => {
  const data = bars.value;
  if (data.length < 2) return { supports: [], resistances: [], tolerancePct: 0.008 };
  const win = Math.max(20, Math.min(srLookback.value || 60, data.length));
  return detectSRZones(data, win);
});
const trendlineAnalysis = computed(() => detectStandardTrendlines(bars.value, {
  tf: tf.value,
  srLevels: {
    supports: srAnalysis.value.supports.map((z) => z.level),
    resistances: srAnalysis.value.resistances.map((z) => z.level),
  },
}));

function trendlineTooltip(line) {
  const parts = [
    `錨點 ${line.anchorA.date} (${formatDynamicPrice(line.anchorA.price)}) → ${line.anchorB.date} (${formatDynamicPrice(line.anchorB.price)})`,
    `跨越 ${line.spanBars} 根 · 共 ${line.touches} 次有效觸及`,
  ];
  if (line.breakDate) {
    const volText = line.breakVolumeRatio != null ? `（量比 ${line.breakVolumeRatio.toFixed(1)}x）` : "";
    parts.push(`轉折日 ${line.breakDate}${volText}`);
  }
  if (line.confluences?.length) {
    const confDetail = line.confluences
      .map((c) => `${c.label} ${formatDynamicPrice(c.price)}`)
      .join("、");
    parts.push(`共振位：${confDetail}`);
  }
  if (line.proximityTag) {
    parts.push("距現價較遠，僅作大格局趨勢參考");
  }
  return parts.join(" · ");
}

let chart = null;
let series = null;
let volumeSeries = null;
let ro = null;
// overlay series list (便於切換時移除)
let overlays = [];
// 型態專用 overlay（可單獨清除）
let patternOverlays = [];
let patternMarkers = [];
let branchMarkers = [];

function ownLookup(table, key, fallback = "") {
  return typeof key === "string" && Object.hasOwn(table, key) ? table[key] : fallback;
}
function tfLabel(t) { return t === "D" ? "日" : t === "W" ? "週" : "月"; }
function catLabel(c) {
  return ownLookup({ reversal: "反轉", continuation: "整理", bilateral: "雙向", candlestick: "K線組合" }, c, c);
}
function dirLabel(d) { return d === "bullish" ? "看多" : d === "bearish" ? "看空" : "雙向"; }
function patternTierLabel(tier) {
  if (tier === "proven") return "台股實證有效";
  if (tier === "low_edge") return "實測偏弱・僅參考";
  return "需順勢確認";
}
function patternTierClass(tier) {
  if (tier === "proven") return "lvl-ok";
  if (tier === "low_edge") return "lvl-pending";
  return "lvl-warn";
}
function patternStatusLabel(p) {
  if (p?.signal_status === "confirmed_momentum") return "動能確認";
  if (p?.signal_status === "reference_candle") return "K線參考";
  if (p?.confirmed === true || p?.signal_status === "confirmed_breakout") return "已突破確認";
  return "醞釀中";
}
function patternStatusClass(p) {
  if (p?.confirmed === true || p?.signal_status === "confirmed_breakout" || p?.signal_status === "confirmed_momentum") {
    return "lvl-ok";
  }
  return "lvl-pending";
}
function formatTaiwanPatternStats(st) {
  if (!st) return "";
  const fmtSigned = (v) => {
    const n = Number(v);
    return Number.isFinite(n) ? `${n > 0 ? "+" : ""}${n.toFixed(2)}%` : "-";
  };
  const fmtPct100 = (v) => {
    const n = Number(v);
    return Number.isFinite(n) ? `${n.toFixed(1)}%` : "-";
  };
  const parts = [];
  if (st.ct_ex20_pct != null) {
    parts.push(`確認+順勢 20D超額 ${fmtSigned(st.ct_ex20_pct)}（樣本 ${Number(st.ct_n || 0).toLocaleString()}）`);
    if (st.ct_t20_hit_pct != null && st.ct_s20_hit_pct != null) {
      parts.push(`先達標 ${fmtPct100(st.ct_t20_hit_pct)} / 先停損 ${fmtPct100(st.ct_s20_hit_pct)}`);
    }
  }
  if (st.ex20_pct != null) {
    parts.push(`全樣本 20D超額 ${fmtSigned(st.ex20_pct)}（樣本 ${Number(st.sample_n || 0).toLocaleString()}）`);
  }
  return parts.join("；");
}

function stanceLabel(s) {
  if (s === "buy") return "偏多／買進訊號";
  if (s === "sell") return "偏空／賣出訊號";
  return "觀望／持有";
}

function stanceClass(s) {
  if (s === "buy") return "positive";
  if (s === "sell") return "negative";
  return "muted";
}

function fmtConf(c) {
  if (c == null || Number.isNaN(Number(c))) return "—";
  return `${Math.round(Number(c) * 100)}%`;
}

const aiLampClass = computed(() => {
  if (aiAvailLoading.value) return "loading";
  const eng = aiAvail.value?.selected_engine;
  if (eng === "gemini" || eng === "openai") return "ok";
  const hasAny = aiAvail.value?.gemini?.enabled || aiAvail.value?.openai_compatible?.enabled;
  return hasAny ? "warn" : "bad";
});

const aiLampText = computed(() => {
  if (aiAvailLoading.value) return "AI 檢測中";
  if (!aiAvail.value) return "AI 未檢測";
  const eng = aiAvail.value.selected_engine;
  if (eng === "gemini") return `AI可用：Gemini（${aiAvail.value.gemini?.model || ""}）`;
  if (eng === "openai") return `AI可用：OpenRouter/OpenAI（${aiAvail.value.openai_compatible?.model || ""}）`;
  const freeCnt = aiAvail.value.openrouter?.free_models?.length || 0;
  if (freeCnt > 0) return `AI不可用（可選免費模型 ${freeCnt} 個）`;
  return "AI不可用（目前回退規則引擎）";
});

async function loadAiAvailability(force = false) {
  aiAvailLoading.value = true;
  try {
    const key = "ai-availability";
    const json = await cachedFetch(key, () => fetchJson("/api/ai/availability", { force }), { force, ttlMs: 30000 });
    aiAvail.value = json || null;
  } catch (_) {
    aiAvail.value = null;
  } finally {
    aiAvailLoading.value = false;
  }
}

function pct(target, entry) {
  if (!entry || !target) return "";
  const d = ((Number(target) - Number(entry)) / Number(entry)) * 100;
  const sign = d >= 0 ? "+" : "";
  return `${sign}${d.toFixed(1)}%`;
}

function fmtPct(v) {
  if (v == null || Number.isNaN(Number(v))) return "—";
  const n = Number(v);
  const sign = n > 0 ? "+" : "";
  return `${sign}${n.toFixed(2)}%`;
}

function fmtNumber(v, digits = 2) {
  if (v == null || Number.isNaN(Number(v))) return "—";
  return Number(v).toLocaleString("zh-TW", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function strategyDecisionLabel(value) {
  return ownLookup({ buy_on_confirmation: "確認後分批買進", wait_entry_open: "等待隔日開盤確認", wait_pullback: "等待回檔條件", wait_chip_confirmation: "等待籌碼確認", wait_backtest_evidence: "等待樣本外證據", wait_integrated_confirmation: "等待綜合條件確認", avoid_or_reduce: "避開／減碼", wait_for_signal: "等待策略觸發" }, value, "策略觀察");
}

function strategyChaseLabel(value) {
  return ownLookup({ chase_allowed: "突破初段可分批評估", pullback_only: "以回檔條件為主", do_not_chase: "等待更合適的觸發條件" }, value, "等待確認");
}

function strategyMarketViewClass(value) {
  return ownLookup({
    bullish: "strategy-view-bullish",
    bearish: "strategy-view-bearish",
    quarantined: "strategy-view-quarantined",
    neutral: "strategy-view-neutral",
  }, value, "");
}

function twPriceTone(v) {
  const n = valuationFinite(v);
  if (n === null || n === 0) return "tone-na";
  return n > 0 ? "tw-up" : "tw-down";
}

function strategyMarketConfidenceLabel(value) {
  return ownLookup({ high: "高信心", medium: "中等信心", low: "低信心" }, value, "信心待補");
}

function topStrategyViewDrivers(view) {
  return selectMarketViewDrivers(view, 3);
}

function strategyDriverLabel(value) {
  return marketDriverLabel(value) || "方向因子";
}

function strategyDriverSummary(driver) {
  const score = Number(driver?.score);
  const direction = score > 0 ? "偏多" : score < 0 ? "偏空" : "中性";
  const signedScore = `${score > 0 ? "+" : ""}${score.toFixed(0)}`;
  return `${strategyDriverLabel(driver?.id)} ${direction} ${signedScore}`;
}

function strategyDriverClass(driver) {
  const score = Number(driver?.score);
  return score > 0 ? "bullish" : score < 0 ? "bearish" : "neutral";
}

function strategyThemeFromView(view) {
  const driver = (view?.drivers || []).find((item) => item?.id === "theme_opportunity");
  if (!driver || Number(driver.weight || 0) <= 0 || String(driver.note || "").includes("suppressed")) return null;
  const themes = Array.isArray(driver?.themes) ? [...driver.themes] : [];
  return themes.sort((left, right) => Number(right?.score || 0) - Number(left?.score || 0))[0] || null;
}

function strategyUsesTimeExit(decision) {
  return decision?.exit?.policy === "time_or_emergency_stop";
}

function strategyThemeStatusLabel(value) {
  return ownLookup({
    confirmed_product_exposure: "已確認產品曝險",
    company_disclosed: "公司已揭露",
    qualification_and_ramp_watch: "驗證／放量觀察",
    market_narrative_watch: "市場題材觀察",
  }, value, "題材觀察");
}

function strategyWatchCondition(decision) {
  const trigger = String(decision?.entry?.trigger || "").trim();
  if (trigger) return trigger;
  const finalDecision = decision?.final_decision || decision?.decision;
  return ownLookup({
    wait_chip_confirmation: "等待近期分點買超與集保集中條件同時確認。",
    wait_backtest_evidence: "等待同策略的樣本外淨期望與獲利因子通過執行門檻。",
    wait_entry_open: "收盤訊號成立；隔日開盤成交價尚未知，先確認籌碼與流動性，不使用未回測的月線掛單。",
    wait_integrated_confirmation: "等待價格、估值與籌碼的綜合條件改善。",
    avoid_or_reduce: "等待出貨警示解除，再重新檢查趨勢與籌碼。",
    wait_for_signal: "等待所選策略的價格與成交量條件成立。",
  }, finalDecision, "等待下一個可驗證的策略條件成立。");
}

function strategyQualitySummary(view) {
  const quality = view?.quality || {};
  const reasons = new Set(quality.reason_codes || []);
  const details = [];
  if (reasons.has("stale_latest_bar")) {
    const lag = quality.latest_bar_lag_days;
    details.push(`最新有效 K 線 ${quality.latest_bar_date || "日期未知"}${lag != null ? `，距分析日 ${lag} 個日曆日` : ""}`);
  }
  const boundary = quality.last_discontinuity || {};
  if (reasons.has("price_or_session_discontinuity") || reasons.has("post_discontinuity_history_insufficient")) {
    const boundaryDetails = [];
    if (boundary.gap_calendar_days != null) boundaryDetails.push(`間隔 ${boundary.gap_calendar_days} 日`);
    if (boundary.raw_return_pct != null) boundaryDetails.push(`原始價差 ${fmtPct(boundary.raw_return_pct)}`);
    details.push(`偵測到價格／交易日斷層${boundaryDetails.length ? `（${boundaryDetails.join("、")}）` : ""}`);
  }
  if (reasons.has("post_discontinuity_history_insufficient")) {
    details.push(`斷層後僅 ${quality.current_segment_bars ?? 0} 根有效 K 線，至少需 ${quality.minimum_post_discontinuity_bars ?? 20} 根`);
  }
  return details.length
    ? `${details.join("；")}。原始 K 線仍供查核；隔離邊界與過期當前狀態不計入跨段報酬、回測標籤、當前訊號或最新市場廣度。`
    : "原始 K 線仍供查核；隔離的當前狀態不計入跨段報酬、回測標籤、當前訊號或最新市場廣度。";
}

function strategyFamilyLabel(value) {
  return ({ breakout: "量價突破", boll_squeeze: "布林收斂突破", ma20_pullback: "月線回檔", floor_reversal: "地板反轉", distribution_warning: "出貨警示", persistent_momentum: "報酬持續性動能", signed_volume_continuation: "Signed-volume 量價延續", trend_filtered_reversion: "上升趨勢短線超跌", annual_high_proximity: "年度高點附近趨勢" })[typeof value === "string" && !(value in Object.prototype) ? value : ""] || value || "策略";
}

function strategyRegimeLabel(value) {
  return ownLookup({ bull_normal_vol: "多頭／常態波動", bull_high_vol: "多頭／高波動", range_normal_vol: "區間／常態波動", range_high_vol: "區間／高波動", bear_normal_vol: "空頭／常態波動", bear_high_vol: "空頭／高波動" }, value, value || "盤勢未知");
}

function strategyRange(values) {
  return Array.isArray(values) && values.length === 2 ? `${fmtNumber(values[0], 2)}–${fmtNumber(values[1], 2)}` : "不提供進場價";
}

function strategyTargets(values) {
  return Array.isArray(values) && values.length ? values.map((value) => fmtNumber(value, 2)).join(" / ") : "不適用";
}

function strategyDecisionClass(value) {
  return ownLookup({ buy_on_confirmation: "decision-buy", wait_entry_open: "decision-wait", wait_pullback: "decision-wait", wait_chip_confirmation: "decision-wait", wait_backtest_evidence: "decision-wait", wait_integrated_confirmation: "decision-wait", avoid_or_reduce: "decision-avoid", wait_for_signal: "decision-wait" }, value, "");
}

function profileSourceLabel(value) {
  return ownLookup({
    curated: "第一方證據已覆核",
    official_website: "公司官網摘要",
    reference: "外部參考（未逐檔覆核）",
    taxonomy_fallback: "產業分類暫補",
  }, value, "來源待覆核");
}

function profileDateLabel(value) {
  return value === "reference" ? "資料快照" : "覆核";
}

function profileSourceClass(value) {
  return value === "curated" ? "confirmed" : value === "official_website" ? "official" : "review";
}

function profileProductsLabel(value) {
  return value === "curated" ? "已覆核產品／服務" : "產業映射項目";
}

function themeStatusLabel(value) {
  return ownLookup({
    company_disclosed: "公司已揭露",
    confirmed_product_exposure: "產品曝險已確認",
    qualification_and_ramp_watch: "驗證／放量觀察",
    market_narrative_watch: "市場題材觀察",
  }, value, "題材待覆核");
}

function themeStatusClass(value) {
  if (["company_disclosed", "confirmed_product_exposure"].includes(value)) return "confirmed";
  if (value === "qualification_and_ramp_watch") return "ramp";
  return "narrative";
}

function themeStatusNote(value) {
  if (["company_disclosed", "confirmed_product_exposure"].includes(value)) return "公司或第一方資料已確認此項產品曝險。";
  if (value === "qualification_and_ramp_watch") return "已進入驗證、送樣或放量觀察階段，尚未視為穩定營收。";
  return "市場敘事可作機會觀察，仍需公司揭露與營運數據驗證。";
}

function formatInteger(v) {
  if (v == null || Number.isNaN(Number(v))) return "—";
  return Math.round(Number(v)).toLocaleString("zh-TW");
}

function signedInteger(v) {
  if (v == null || Number.isNaN(Number(v))) return "—";
  const n = Math.round(Number(v));
  return `${n > 0 ? "+" : ""}${n.toLocaleString("zh-TW")}`;
}

function etfSignalLabel(value) {
  return ownLookup({
    net_inflow: "最新可比快照：持有此股的 ETF 合計加碼。",
    net_outflow: "最新可比快照：持有此股的 ETF 合計減碼。",
    mixed: "ETF 加減碼方向分歧。",
    insufficient_history: "ETF 快照不足兩期，目前只顯示持倉，不判定進出。",
    none: "近期無追蹤 ETF 持有或進出變動。",
  }, value, "ETF 進出資料待更新。");
}

function warrantSignalLabel(value) {
  return ownLookup({
    call_activity_anomaly: "認購權證活動顯著放大，偏多資金代理升溫",
    put_activity_anomaly: "認售權證活動顯著放大，避險或偏空代理升溫",
    two_way_activity_anomaly: "認購與認售雙向活動同時放大",
    activity_watch: "權證成交活動高於近期一般水準",
    normal: "權證活動在近期一般範圍",
    baseline: "正在建立近期權證比較基準",
  }, value, "尚無權證活動判定");
}

function branchNatureLabel(value) {
  return ownLookup({
    foreign: "外資券商通道",
    swing: "波段型分點",
    next_day: "隔日沖型",
    retail: "零售通路型",
    accumulate: "累積型",
  }, value, "一般分點");
}

function branchActionLabel(row) {
  if (!row?.latest_activity_date) return "—";
  const net = Number(row.latest_net || 0);
  const amount = Math.abs(Math.round(net)).toLocaleString("zh-TW");
  const action = net > 0 ? `買超 +${amount}` : net < 0 ? `賣超 ${amount}` : "持平";
  return `${row.latest_activity_date} ${action}`;
}

function cbSignalLabel(value) {
  return ownLookup({ potential_dilution: "轉換壓力偏高", watch: "接近轉換區", low: "轉換壓力低" }, value, "觀察");
}

function metricTone(v, positiveGood = true) {
  const n = valuationFinite(v);
  if (n === null || n === 0) return "tone-na";
  const isPos = n > 0;
  if (positiveGood) return isPos ? "tone-good" : "tone-bad";
  return isPos ? "tone-bad" : "tone-good";
}

function trendLabel(value) {
  return ownLookup({
    strong_up: "強勢多頭",
    up: "多頭",
    neutral: "盤整",
    down: "空頭",
    strong_down: "強勢空頭",
    pending: "待更新",
  }, value, value || "盤整");
}

function transmissionTypeLabel(value) {
  return ownLookup({
    cost_pressure: "成本壓力",
    pass_through: "轉嫁能力",
    momentum_drag: "動能拖累",
    demand_pull: "需求拉動",
    insufficient: "證據不足",
    neutral: "中性觀察",
  }, value, "傳導訊號");
}

function transmissionDirectionLabel(value) {
  return ownLookup({
    upstream_rising: "上游偏強",
    upstream_bearish: "上游偏弱",
    demand_rising: "需求偏強",
    unknown: "方向待確認",
    insufficient_upstream: "上游訊號不足",
  }, value, value || "");
}

function supplyEventLabel(value) {
  return ownLookup({
    price_increase: "漲價",
    price_decrease: "降價",
    shortage: "缺貨",
    capacity_expansion: "擴產",
    inventory_adjustment: "庫存",
    demand_signal: "需求",
  }, value, "事件");
}

function globalLeaderChartLink(leader) {
  const symbol = String(leader?.symbol || "").trim();
  const market = String(leader?.market || "").toUpperCase();
  if (!symbol || market === "TW" || market === "COMEX") return "";
  return `/chart?stock_id=${encodeURIComponent(symbol)}&auto=1`;
}

function chokepointTone(score) {
  const n = Number(score || 0);
  if (n >= 70) return "chokepoint-high";
  if (n >= 40) return "chokepoint-mid";
  return "chokepoint-low";
}

const chipAsOfMismatch = computed(() => {
  const a = chip.value?.as_of;
  const last = bars.value?.[bars.value.length - 1]?.date;
  return !!a && !!last && a !== last;
});

const mainForceSub = computed(() => {
  const c = chip.value;
  if (!c) return "";
  if (c.main_force_ratio_pct == null || Number.isNaN(Number(c.main_force_ratio_pct))) {
    return "尚無法人／分點資料可計算此比例（請先匯入法人或分點日報）";
  }
  const d = c.main_force_ratio_date;
  const src = c.main_force_ratio_source;
  const s = src === "institutional" ? "法人" : src === "branch" ? "分點" : "";
  if (d && s) return `數值基準日 ${d}（${s}淨額佔比）`;
  if (d) return `數值基準日 ${d}`;
  return "";
});

const chipCustodianStale = computed(() =>
  Boolean(chip.value?.custodian_stale || chip.value?.custodian?.tdcc_stale)
);

const chipSummary = computed(() => {
  if (analysis.value?.chip_conclusion?.label) return analysis.value.chip_conclusion;
  const c = chip.value;
  if (!c) return { level: "neutral", label: "中性", reason: "尚無資料" };
  let score = 0;
  const reasons = [];
  const parseOpt = (v) => (v == null || v === "" || typeof v === "boolean" ? Number.NaN : Number(v));
  const main = parseOpt(c.main_force_ratio_pct);
  const cust = (c.custodian_stale || c.custodian?.tdcc_stale) ? Number.NaN : parseOpt(c.custodian_change_rate_pct);
  const prof = parseOpt(c.profit_ratio_pct);
  if (Number.isFinite(main)) {
    if (main >= 1.5) { score += 2; reasons.push("主力買盤偏強"); }
    else if (main >= 0.3) { score += 1; reasons.push("主力略偏多"); }
    else if (main <= -1.5) { score -= 2; reasons.push("主力賣壓偏重"); }
    else if (main <= -0.3) { score -= 1; reasons.push("主力偏空"); }
  }
  if (Number.isFinite(cust)) {
    if (cust <= -0.5) { score += 1; reasons.push("戶數下降偏集中"); }
    else if (cust >= 0.8) { score -= 1; reasons.push("戶數增加偏分散"); }
  }
  if (Number.isFinite(prof)) {
    if (prof >= 3 && prof < 25) { score += 1; reasons.push("股價站穩 20 日均價成本"); }
    else if (prof <= -5) { score -= 1; reasons.push("股價低於 20 日均價成本"); }
  }
  if (score >= 2) return { level: "good", label: "偏多籌碼", reason: reasons.join("、") || "籌碼結構偏正向" };
  if (score <= -2) return { level: "bad", label: "偏空籌碼", reason: reasons.join("、") || "籌碼結構偏弱勢" };
  return { level: "neutral", label: "中性籌碼", reason: reasons.join("、") || "多空訊號尚未一致" };
});

const latestBar = computed(() => bars.value?.[bars.value.length - 1] || null);
const previousBar = computed(() => bars.value?.[bars.value.length - 2] || null);
const priceChangePct = computed(() => {
  const current = Number(latestBar.value?.close);
  const previous = Number(previousBar.value?.close);
  return current > 0 && previous > 0 ? ((current - previous) / previous) * 100 : null;
});
const technicalSummary = computed(() => {
  const row = latestBar.value;
  if (!row) return { label: "資料不足", reason: "尚未載入 K 線" };
  const numericOrNaN = (value) => (value == null || value === "" ? Number.NaN : Number(value));
  const close = numericOrNaN(row.close);
  const ma20 = numericOrNaN(row.ma20);
  const kdK = numericOrNaN(row.kd_k);
  const slope = numericOrNaN(row.ma20_slope_pct);
  let score = 0;
  const reasons = [];
  if (Number.isFinite(ma20)) {
    if (close >= ma20) { score += 1; reasons.push("站上月線"); }
    else { score -= 1; reasons.push("低於月線"); }
  }
  if (Number.isFinite(slope)) {
    if (slope > 0) { score += 1; reasons.push("月線上彎"); }
    else if (slope < 0) { score -= 1; reasons.push("月線下彎"); }
  }
  if (Number.isFinite(kdK) && kdK >= 80) reasons.push("KD 高檔");
  if (Number.isFinite(kdK) && kdK <= 20) reasons.push("KD 低檔");
  return {
    label: score >= 2 ? "偏多" : score <= -2 ? "偏空" : "震盪",
    reason: reasons.slice(0, 2).join("、") || "訊號未一致",
  };
});
const valuationSnapshot = computed(() => {
  const snapshot = valuation.value?.snapshot;
  if (!snapshot) return null;
  const scenarios = Array.isArray(valuation.value?.scenario_valuations)
    ? valuation.value.scenario_valuations
    : [];
  const base = scenarios.find((row) => row && typeof row === "object" && row.id === "base");
  if (!base) return snapshot;
  const bounds = Array.isArray(base.price_bounds) ? base.price_bounds : [];
  return {
    ...snapshot,
    band_metric: base.band_metric || snapshot.band_metric,
    forecast_eps: base.eps,
    forecast_method: base.method || snapshot.forecast_method,
    current_pe: base.current_pe,
    tier: base.tier,
    price_b1: bounds[0],
    price_b2: bounds[1],
    price_b3: bounds[2],
    price_b4: bounds[3],
    price_b5: bounds[4],
  };
});
const valuationIsNonOk = computed(() => {
  const status = String(
    valuationSnapshot.value?.status
    || valuation.value?.primary_valuation?.status
    || valuation.value?.status
    || "",
  ).trim();
  return Boolean(status && !status.startsWith("ok_"));
});
const valuationIsPs = computed(() => {
  if (valuationIsNonOk.value) return false;
  return isPsValuation(valuationSnapshot.value) || isPsValuation(valuation.value?.primary_valuation);
});
const valuationIsPb = computed(() => {
  if (valuationIsNonOk.value || valuationIsPs.value) return false;
  return isPbValuation(valuationSnapshot.value) || isPbValuation(valuation.value?.primary_valuation);
});
const valuationSummaryRow = computed(() => {
  const val = valuation.value;
  const snap = valuationSnapshot.value;
  if (!val && !snap) return null;
  const isPs = valuationIsPs.value;
  const isPb = valuationIsPb.value;
  const isNonPe = isPs || isPb;
  const currentClose = valuationFinite(snap?.current_close)
    ?? valuationFinite(val?.current_close)
    ?? valuationFinite(latestBar.value?.close);
  return {
    ...(snap || {}),
    status: snap?.status ?? val?.primary_valuation?.status ?? null,
    band_metric: isPs ? "ps" : (isPb ? "pb" : (snap?.band_metric || val?.primary_valuation?.band_metric || "pe")),
    valuation_method: snap?.valuation_method || val?.primary_valuation?.method || null,
    current_close: currentClose,
    current_pe: isNonPe ? null : (valuationFinite(snap?.current_pe) ?? valuationFinite(val?.current_pe)),
    current_ps: valuationFinite(val?.current_ps) ?? valuationFinite(snap?.current_ps),
    fair_price: valuationFinite(val?.fair_price) ?? valuationFinite(snap?.fair_price),
    upside_to_fair_pct: valuationFinite(val?.upside_to_fair_pct) ?? valuationFinite(snap?.upside_to_fair_pct),
    pe_percentile: isNonPe ? null : (valuationFinite(val?.pe_percentile) ?? valuationFinite(snap?.pe_percentile)),
    peer_pe_percentile: isNonPe ? null : (valuationFinite(val?.peer_pe_percentile) ?? valuationFinite(snap?.peer_pe_percentile)),
    pb_ratio: valuationFinite(val?.pb_ratio) ?? valuationFinite(snap?.pb_ratio) ?? valuationFinite(val?.pb_reference?.pb_ratio),
    dividend_yield: valuationFinite(val?.dividend_yield) ?? valuationFinite(snap?.dividend_yield),
    official_pe: valuationFinite(val?.official_pe) ?? valuationFinite(snap?.official_pe),
    revenue_avg_yoy: valuationFinite(val?.revenue_avg_yoy) ?? valuationFinite(snap?.revenue_avg_yoy) ?? valuationFinite(val?.estimates?.revenue_avg_yoy),
    band_source: val?.band_source || snap?.band_source || val?.primary_valuation?.band_source || "",
    peer_count: valuationFinite(val?.peer_count) ?? valuationFinite(snap?.peer_count) ?? valuationFinite(val?.primary_valuation?.peer_count),
    as_of: val?.as_of || snap?.as_of || "",
    latest_eps_quarter: val?.latest_eps_quarter || snap?.latest_eps_quarter || "",
    months_covered: valuationFinite(val?.months_covered) ?? valuationFinite(snap?.months_covered) ?? valuationFinite(val?.primary_valuation?.months_covered),
    eps_quarters_count: valuationFinite(val?.eps_quarters_count) ?? valuationFinite(snap?.eps_quarters_count),
    quality_flags: Array.isArray(val?.quality_flags) ? val.quality_flags : (Array.isArray(snap?.quality_flags) ? snap.quality_flags : []),
  };
});
const valuationBounds = computed(() => {
  if (valuationIsNonOk.value) return [];
  const s = valuationSnapshot.value || {};
  const bounds = extractValidPriceBounds([s.price_b1, s.price_b2, s.price_b3, s.price_b4, s.price_b5]);
  return bounds.length === 5 && bounds.every((v, i) => v > 0 && (i === 0 || v > bounds[i - 1])) ? bounds : [];
});
const valuationCurrentPe = computed(() => (
  valuationIsPs.value || valuationIsPb.value || valuationIsNonOk.value ? null : computeRowPe(valuationSummaryRow.value)
));
const valuationMultipleDisplay = computed(() => (
  valuationIsNonOk.value ? EM_DASH : formatRowMultiple(valuationSummaryRow.value)
));
const valuationFairPrice = computed(() => (
  valuationIsNonOk.value ? null : computeFairPrice(valuationSummaryRow.value)
));
const valuationUpsidePct = computed(() => (
  valuationIsNonOk.value ? null : computeUpsidePct(valuationSummaryRow.value)
));
const valuationPercentileMeta = computed(() => {
  if (valuationIsPs.value || valuationIsPb.value || valuationIsNonOk.value) return null;
  const row = valuationSummaryRow.value;
  const ownPct = valuationFinite(row?.pe_percentile);
  if (ownPct !== null) return { label: "歷史分位", value: formatPercent(ownPct, 0) };
  const peerPct = valuationFinite(row?.peer_pe_percentile);
  if (peerPct !== null) return { label: "同業分位", value: formatPercent(peerPct, 0) };
  return null;
});
const valuationTtmEps = computed(() => (
  valuationFinite(valuation.value?.estimates?.ttm) ?? valuationFinite(valuationSnapshot.value?.ttm_eps)
));
const valuationRevenueAvgYoy = computed(() => valuationFinite(valuationSummaryRow.value?.revenue_avg_yoy));
const valuationPbRatio = computed(() => valuationFinite(valuationSummaryRow.value?.pb_ratio));
const valuationDividendYield = computed(() => valuationFinite(valuationSummaryRow.value?.dividend_yield));
const valuationAsOf = computed(() => String(valuationSummaryRow.value?.as_of || "").trim());
const valuationLatestEpsQuarter = computed(() => {
  const direct = String(valuationSummaryRow.value?.latest_eps_quarter || "").trim();
  if (direct) return direct;
  const hist = Array.isArray(valuation.value?.eps_history) ? valuation.value.eps_history : [];
  if (!hist.length) return "";
  const sorted = hist
    .filter((item) => item && valuationFinite(item.year) !== null && valuationFinite(item.quarter) !== null)
    .slice()
    .sort((a, b) => (Number(b.year) - Number(a.year)) || (Number(b.quarter) - Number(a.quarter)));
  return sorted.length ? `${sorted[0].year}Q${sorted[0].quarter}` : "";
});
const valuationMonthsCovered = computed(() => valuationFinite(valuationSummaryRow.value?.months_covered));
const valuationEpsQuartersCount = computed(() => {
  const direct = valuationFinite(valuationSummaryRow.value?.eps_quarters_count);
  if (direct !== null) return direct;
  const hist = valuation.value?.eps_history;
  return Array.isArray(hist) && hist.length ? hist.length : null;
});
const valuationBandSourceText = computed(() => {
  const src = valuationSummaryRow.value?.band_source || "";
  const baseLabel = bandSourceLabel(src);
  const peers = valuationFinite(valuationSummaryRow.value?.peer_count);
  if (peers !== null && peers > 0 && src && src !== "own_history") {
    return `${baseLabel}（同業 ${Math.round(peers)} 檔）`;
  }
  return baseLabel;
});
const valuationFreshness = computed(() => buildValuationFreshness(valuationAsOf.value, manifest.value));
const valuationQualityFlags = computed(() => describeQualityFlags(valuationSummaryRow.value?.quality_flags));

function nextCalendarYm(ym) {
  const match = /^(\d{4})-(0[1-9]|1[0-2])$/.exec(String(ym || ""));
  if (!match) return null;
  let year = Number(match[1]);
  let month = Number(match[2]) + 1;
  if (month > 12) {
    month = 1;
    year += 1;
  }
  return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}`;
}

function extractStrictPeMultiples(val, snap) {
  const scenarios = Array.isArray(val?.scenario_valuations) ? val.scenario_valuations : [];
  const baseScenario = scenarios.find((row) => row && typeof row === "object" && row.id === "base");
  const candidates = [];
  const fromAnchors = parseMetricAnchors(baseScenario?.metric_anchors, val?.primary_valuation?.metric_anchors);
  if (fromAnchors.length === 6) candidates.push(fromAnchors.slice(1, 6));
  const snapAnchors = parseNumberList(snap?.anchor_values_json);
  if (snapAnchors.length === 6) candidates.push(snapAnchors.slice(1, 6));
  if (snap) candidates.push([snap.pe_q1, snap.pe_q2, snap.pe_q3, snap.pe_q4, snap.pe_q5]);
  if (Array.isArray(val?.pe_quantiles) && val.pe_quantiles.length === 5) candidates.push(val.pe_quantiles);
  for (const candidate of candidates) {
    if (!Array.isArray(candidate) || candidate.length !== 5) continue;
    const parsed = candidate.map(valuationFinite);
    if (parsed.some((v) => v === null || v <= 0)) continue;
    let ascending = true;
    for (let i = 1; i < 5; i += 1) {
      if (!(parsed[i] > parsed[i - 1])) {
        ascending = false;
        break;
      }
    }
    if (ascending) return parsed;
  }
  return [];
}

const valuationOverlayPlan = computed(() => {
  const empty = {
    available: false,
    mode: "none",
    isTimeVarying: false,
    label: "",
    series: [],
    legendBounds: [],
    peMultiples: [],
  };
  const val = valuation.value;
  const snap = valuationSnapshot.value;
  const { candles } = normalizeChartBars(bars.value);
  if (isGlobal.value || !val || valuationIsNonOk.value || candles.length < 2) return empty;
  const flatBounds = valuationBounds.value;
  const start = candles[0].time;
  const end = candles[candles.length - 1].time;

  if (valuationIsPs.value) {
    if (flatBounds.length !== 5) return empty;
    return {
      available: true,
      mode: "flat_ps",
      isTimeVarying: false,
      label: "同業前瞻 P/S 估值帶",
      legendBounds: flatBounds,
      peMultiples: [],
      series: flatBounds.map((v) => [{ time: start, value: v }, { time: end, value: v }]),
    };
  }

  if (valuationIsPb.value) {
    if (flatBounds.length !== 5) return empty;
    const isOwnPb = snap?.status === "ok_own_pb" || snap?.valuation_method === "own_pb";
    return {
      available: true,
      mode: "flat_pb",
      isTimeVarying: false,
      label: isOwnPb ? "自身歷史 P/B 估值帶" : "同業 P/B 淨值估值帶",
      legendBounds: flatBounds,
      peMultiples: [],
      series: flatBounds.map((v) => [{ time: start, value: v }, { time: end, value: v }]),
    };
  }

  const peMultiples = extractStrictPeMultiples(val, snap);
  const bandSource = snap?.band_source || val?.band_source || val?.primary_valuation?.band_source || "";
  const isPeerPeFallback = (
    snap?.status === "ok_peer_pe"
    || val?.primary_valuation?.status === "ok_peer_pe"
    || ["precise_group", "industry", "spot_only"].includes(bandSource)
  );

  if (!isPeerPeFallback && peMultiples.length === 5 && Array.isArray(val.pe_history) && val.pe_history.length >= 2) {
    const peByYm = new Map();
    let latestValidYm = "";
    for (const row of val.pe_history) {
      const ym = String(row?.ym || "").trim();
      if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(ym)) continue;
      const ttmEps = valuationFinite(row?.ttm_eps);
      const pe = valuationFinite(row?.pe);
      if (ttmEps === null || ttmEps <= 0 || pe === null || pe <= 0 || pe >= 200) continue;
      if (!peMultiples.every((m) => Number.isFinite(m * ttmEps) && (m * ttmEps) > 0)) continue;
      peByYm.set(ym, ttmEps);
      if (!latestValidYm || ym > latestValidYm) latestValidYm = ym;
    }

    const valAsOfYm = String(val?.as_of || snap?.as_of || "").slice(0, 7);
    const allowNextMonthYm = latestValidYm && latestValidYm === valAsOfYm
      ? nextCalendarYm(latestValidYm)
      : null;

    const bands = [[], [], [], [], []];
    const matchedMonths = new Set();
    let latestPointBounds = null;

    for (const bar of candles) {
      const ym = String(bar.time || "").slice(0, 7);
      let ttmEps = peByYm.has(ym) ? peByYm.get(ym) : null;
      let isCarry = false;
      if (ttmEps === null && allowNextMonthYm && ym === allowNextMonthYm && peByYm.has(latestValidYm)) {
        ttmEps = peByYm.get(latestValidYm);
        isCarry = true;
      }
      if (ttmEps === null) continue;
      const vals = peMultiples.map((m) => m * ttmEps);
      if (!vals.every((v) => Number.isFinite(v) && v > 0)) continue;
      if (!isCarry) matchedMonths.add(ym);
      for (let i = 0; i < 5; i += 1) {
        bands[i].push({ time: bar.time, value: vals[i] });
      }
      latestPointBounds = vals;
    }

    if (matchedMonths.size >= 2 && bands[0].length >= 2 && latestPointBounds) {
      return {
        available: true,
        mode: "river",
        isTimeVarying: true,
        label: "本益比歷史河流",
        legendBounds: latestPointBounds,
        peMultiples,
        series: bands,
      };
    }
  }

  if (flatBounds.length === 5) {
    return {
      available: true,
      mode: "flat_pe",
      isTimeVarying: false,
      label: "現行前瞻估值帶（穩健六錨點）",
      legendBounds: flatBounds,
      peMultiples,
      series: flatBounds.map((v) => [{ time: start, value: v }, { time: end, value: v }]),
    };
  }
  return empty;
});

const valuationToggleButtonText = computed(() => {
  if (showValuation.value) return "隱藏 K 線估值線";
  if (valuationOverlayPlan.value.mode === "river") return "將本益比歷史河流疊到 K 線";
  if (valuationOverlayPlan.value.mode === "flat_ps") return "將同業前瞻 P/S 估值帶疊到 K 線";
  return "將現行前瞻估值帶疊到 K 線";
});

function toggleValuationOverlay() {
  showValuation.value = !showValuation.value;
  redrawOverlays();
}

const etfHolders = computed(() => (Array.isArray(etfExposure.value?.items) ? etfExposure.value.items : []));
const etfRecentExits = computed(() => buildStockEtfExitRows(etfExposure.value));
const etfHolderCount = computed(() => valuationFinite(etfExposure.value?.holder_count) ?? etfHolders.value.length);
const etfBuyingCount = computed(() => Math.max(0, Math.round(valuationFinite(etfExposure.value?.buying_etf_count) ?? 0)));
const etfSellingCount = computed(() => Math.max(0, Math.round(valuationFinite(etfExposure.value?.selling_etf_count) ?? 0)));
const etfExitedCount = computed(() => Math.max(0, Math.round(valuationFinite(etfExposure.value?.exited_etf_count) ?? etfRecentExits.value.length)));
const hasEtfActivity = computed(() => (
  etfHolderCount.value > 0 || etfHolders.value.length > 0 || etfRecentExits.value.length > 0
));
const visibleEtfHolders = computed(() => (
  etfExpanded.value ? etfHolders.value : etfHolders.value.slice(0, 6)
));
const etfLatestAsOf = computed(() => {
  const dates = [];
  for (const item of etfHolders.value) {
    if (typeof item?.as_of === "string" && item.as_of.trim()) dates.push(item.as_of.trim());
  }
  for (const exit of etfRecentExits.value) {
    if (typeof exit?.cur_date === "string" && exit.cur_date.trim()) dates.push(exit.cur_date.trim());
  }
  dates.sort();
  return dates.length ? dates[dates.length - 1] : "";
});
const etfNetChangeText = computed(() => {
  const sig = etfExposure.value?.signal;
  if (sig === "insufficient_history") return "歷史不足";
  const net = valuationFinite(etfExposure.value?.net_change_shares);
  if (net === null || sig === "none") return EM_DASH;
  return formatLots(net, { signed: true, emptyText: EM_DASH });
});
const etfNetChangeTooltip = computed(() => {
  const sig = etfExposure.value?.signal;
  if (sig === "insufficient_history") return "僅有單期持股快照，尚無前期資料可比較";
  const net = valuationFinite(etfExposure.value?.net_change_shares);
  if (net === null || sig === "none") return "";
  return formatExactSharesTooltip(net, { signed: true });
});
const etfNetChangeTone = computed(() => {
  const sig = etfExposure.value?.signal;
  if (sig === "insufficient_history" || sig === "none") return "tone-na";
  return metricTone(etfExposure.value?.net_change_shares, true);
});
const etfLookupLink = computed(() => (
  /^\d{4}$/.test(stockId.value)
    ? { path: "/etf-flow", query: { tab: "stock-lookup", stock_id: stockId.value } }
    : "/etf-flow"
));
function formatEtfRowChange(shares) {
  return formatLots(shares, { signed: true, emptyText: EM_DASH });
}
function etfExitChangeShares(exit) {
  const direct = valuationFinite(exit?.change_shares);
  if (direct !== null) return direct;
  const prev = valuationFinite(exit?.prev_shares);
  return prev !== null ? -Math.abs(prev) : null;
}

const chartSubtitle = computed(() => {
  if (isGlobal.value) return "紅漲綠跌；資料由每日海外指標更新流程建檔。";
  const base = valuationIsPs.value
    ? "紅漲綠跌；估值線依同業前瞻 P/S 估值帶與近 12 月營收替代估算。"
    : "紅漲綠跌；估值線依本益比歷史河流或現行前瞻估值帶（穩健六錨點）計算。";
  const kDate = latestBar.value?.date;
  const aDate = analysis.value?.as_of || chip.value?.as_of;
  if (kDate && aDate && kDate !== aDate) {
    return `${base}（K 線最新 ${kDate}；完整分析基準 ${aDate}）`;
  }
  return base;
});
const valuationTierClass = computed(() => {
  const tier = valuationSnapshot.value?.tier;
  if (tier === "特價" || tier === "便宜") return "tone-good";
  if (tier === "昂貴" || tier === "瘋狂") return "tone-bad";
  return "tone-neutral";
});
const bestPattern = computed(() => patterns.value?.[0] || null);
const forecastMethodText = computed(() => ownLookup({
  ttm: "近四季 TTM",
  ytd_annualized: "公告季度年化",
  reported_run_rate: "公告單季 run-rate",
  revenue_adjusted: "月營收動能校正",
  revenue_run_rate: "營收與 EPS 聯合校正",
  cyclical_revenue_run_rate: "景氣循環營收動能校正",
  downward_revenue_run_rate: "營收轉弱下修",
  deteriorating_run_rate: "獲利轉弱下修",
  cycle_high: "景氣高檔推估",
  analyst_consensus: "經覆核法人共識",
  peer_ps: "同業 P/S 替代估值",
}, valuationSnapshot.value?.forecast_method, "前瞻 EPS 模型"));

function applyStockAnalysisPayload(payload, targetTf) {
  analysis.value = payload || null;
  valuation.value = payload?.valuation || null;
  derivatives.value = payload?.derivatives || null;
  institutional.value = payload?.institutional || null;
  etfExposure.value = payload?.etf || null;
  etfExpanded.value = false;
  warrants.value = payload?.warrants || null;
  supplyChain.value = payload?.supply_chain || null;
  selectedSegmentId.value =
    payload?.supply_chain?.active_segment_id
    || payload?.supply_chain?.primary_segment?.id
    || payload?.supply_chain?.segments?.[0]?.id
    || "";
  chip.value = payload?.chip || null;
  chipSeries.value = payload?.chip_series || null;
  patterns.value = selectAnalysisPatternsForTimeframe(payload?.patterns, targetTf);
  patternsTried.value = true;
  kbResult.value = payload?.key_branches || null;
  chooseDefaultBranch();
}

function clearStockAnalysisState() {
  analysis.value = null;
  valuation.value = null;
  derivatives.value = null;
  institutional.value = null;
  etfExposure.value = null;
  etfExpanded.value = false;
  warrants.value = null;
  supplyChain.value = null;
  selectedSegmentId.value = "";
  kbResult.value = null;
  selectedBranchId.value = "";
  branchMarkers = [];
  applyChartMarkers();
}

async function fetchStockAnalysis(targetId, force = false, signal) {
  const url = `/api/stocks/${encodeURIComponent(targetId)}/analysis`;
  return cachedFetch(url, () => fetchJson(url, { force, signal }), { force });
}

async function loadStockAnalysis(force = false, targetId = stockId.value, expectedSeq = loadSeq, signal) {
  const id = normalizeStockId(targetId);
  if (!id) return;
  analysisError.value = "";
  try {
    const payload = await fetchStockAnalysis(id, force, signal);
    if (expectedSeq !== loadSeq || unmounted) return;
    applyStockAnalysisPayload(payload, tf.value);
  } catch (e) {
    if (e?.name === "AbortError" || expectedSeq !== loadSeq || unmounted) return;
    analysisError.value = isStaticApiMode
      ? "本次個股延伸分析資料更新未完成"
      : (e.message || "個股延伸分析載入失敗");
    clearStockAnalysisState();
    if (!isStaticApiMode) await Promise.all([loadChipStrength(force), loadChipSeries(force)]);
  }
}

function destroyChipMiniCharts() {
  for (const o of chipMiniCharts) {
    try { o.ro?.disconnect(); } catch (_) {}
    try { o.chart?.remove(); } catch (_) {}
  }
  chipMiniCharts = [];
}

function toLineData(items, key) {
  if (!items?.length) return [];
  const out = [];
  for (const row of items) {
    const t = row.date;
    const v = row[key];
    if (t == null || v == null || Number.isNaN(Number(v))) continue;
    out.push({ time: t, value: Number(v) });
  }
  return out;
}

function buildChipMiniCharts() {
  destroyChipMiniCharts();
  if (tf.value !== "D" || !chipSeries.value?.items?.length) return;
  const items = chipSeries.value.items;
  const dMain = toLineData(items, "main_force_ratio_pct");
  const dCust = toLineData(items, "custodian_change_rate_pct");
  const dProf = toLineData(items, "profit_ratio_pct");

  const baseOpts = (el) => ({
    width: el.clientWidth || 300,
    height: 120,
    layout: {
      background: { type: ColorType.Solid, color: "#ffffff" },
      textColor: "#86868b",
    },
    grid: { vertLines: { color: "#f0f0f2" }, horzLines: { color: "#f0f0f2" } },
    rightPriceScale: { borderColor: "#e2e2e6" },
    timeScale: { borderColor: "#e2e2e6" },
  });
  const add = (el, data, color) => {
    if (!el || !data.length) return;
    const c = createChart(el, baseOpts(el));
    const s = c.addLineSeries({
      color,
      lineWidth: 2,
      priceLineVisible: true,
      lastValueVisible: true,
    });
    s.setData(data);
    c.timeScale().fitContent();
    const ro = new ResizeObserver(() => c.applyOptions({ width: el.clientWidth }));
    ro.observe(el);
    chipMiniCharts.push({ chart: c, ro });
  };
  add(chipChartMainEl.value, dMain, "#0071e3");
  add(chipChartCustEl.value, dCust, "#a45fdd");
  add(chipChartProfitEl.value, dProf, "#e08700");
}

async function loadChipStrength(force = false) {
  chipError.value = "";
  chipLoading.value = true;
  const id = stockId.value || "";
  if (!id) {
    chipLoading.value = false;
    return;
  }
  const lastD = bars.value.length ? bars.value[bars.value.length - 1].date : "";
  try {
    const key = `chip:${id}:${lastD || "x"}`;
    const q = lastD ? `?as_of=${encodeURIComponent(lastD)}` : "";
    const url = `/api/chip-strength/${encodeURIComponent(id)}${q}`;
    const json = await cachedFetch(key, () => fetchJson(url, { force }), { force });
    chip.value = json || null;
  } catch (e) {
    chipError.value = e.message || "籌碼資料載入失敗";
    chip.value = null;
  } finally {
    chipLoading.value = false;
  }
}

async function loadChipSeries(force = false) {
  chipSeries.value = null;
  destroyChipMiniCharts();
  if (tf.value !== "D") return;
  const id = stockId.value || "";
  const lastD = bars.value.length ? bars.value[bars.value.length - 1].date : "";
  if (!id || !lastD) return;
  chipSeriesLoading.value = true;
  try {
    const key = `chipSeries:${id}:${lastD}:20`;
    const url = `/api/chip-strength/${encodeURIComponent(id)}/series?days=20&as_of=${encodeURIComponent(lastD)}`;
    const json = await cachedFetch(key, () => fetchJson(url, { force }), { force });
    chipSeries.value = json || null;
  } catch (_) {
    chipSeries.value = null;
  } finally {
    chipSeriesLoading.value = false;
  }
}

// ---------- 關鍵分點（回測）區塊 ----------
const kbResult = shallowRef(null);
const kbLoading = ref(false);
const kbError = ref("");
const kbLookback = ref(180);
const selectedBranchId = ref("");
const showBranchTrades = ref(true);
const availableBranches = computed(() => {
  const unique = new Map();
  for (const row of [
    ...(kbResult.value?.branches || []),
    ...(kbResult.value?.recent_buying || []),
    ...(kbResult.value?.recent_selling || []),
  ]) {
    if (row?.securities_trader_id) unique.set(String(row.securities_trader_id), row);
  }
  return [...unique.values()];
});
const selectedBranch = computed(() => (
  availableBranches.value
).find((row) => String(row.securities_trader_id) === String(selectedBranchId.value)) || null);
const recentBranchHistory = computed(() => (
  selectedBranch.value?.history || []
).slice(-10).reverse());

const kbNeedBackfill = computed(() => {
  const d = kbResult.value?.coverage?.days || 0;
  return d > 0 && d < 40;
});

async function loadKeyBranches(force = false) {
  const id = stockId.value || "";
  if (!id) return;
  kbError.value = "";
  kbLoading.value = true;
  try {
    const qs = new URLSearchParams({
      lookback_days: kbLookback.value,
      fwd_short: 5,
      fwd_long: 10,
      limit: 20,
    }).toString();
    const url = `/api/stocks/${encodeURIComponent(id)}/key-branches?${qs}`;
    const key = `keyBranches:${id}:${kbLookback.value}`;
    const json = await cachedFetch(key, () => fetchJson(url, { force }), { force });
    kbResult.value = json;
    chooseDefaultBranch();
  } catch (e) {
    kbResult.value = null;
    kbError.value = e.message || "分點回測失敗";
  } finally {
    kbLoading.value = false;
  }
}

function chooseDefaultBranch() {
  const rows = availableBranches.value;
  if (!rows.length) {
    selectedBranchId.value = "";
    return;
  }
  const requested = String(route.query.branch_id || "");
  const current = String(selectedBranchId.value || "");
  const wanted = rows.find((row) => String(row.securities_trader_id) === requested)
    || rows.find((row) => String(row.securities_trader_id) === current)
    || [...rows].sort((a, b) => Number(b.strength_score || 0) - Number(a.strength_score || 0))[0];
  selectedBranchId.value = String(wanted?.securities_trader_id || "");
}

function selectBranch(branchId) {
  selectedBranchId.value = String(branchId || "");
  showBranchTrades.value = true;
  nextTick(() => chartEl.value?.scrollIntoView({ behavior: "smooth", block: "center" }));
}

function battleWinnerLabel(winner) {
  if (winner === "buyers") return "買方勝";
  if (winner === "sellers") return "賣方勝";
  if (winner === "insufficient") return "樣本不足";
  return "多空均衡";
}

function battleWinnerClass(winner) {
  return winner === "buyers" ? "positive" : winner === "sellers" ? "negative" : "muted";
}

function kbFmtPct(v) {
  if (v == null) return "-";
  const n = Number(v);
  return `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
}
function kbFmtRate(v) {
  if (v == null) return "-";
  return `${Number(v).toFixed(1)}%`;
}
function kbClassRet(v) {
  if (v == null) return "muted";
  return Number(v) >= 0 ? "positive" : "negative";
}
function kbClassFlip(v) {
  if (v == null) return "muted";
  if (Number(v) >= 0.7) return "negative";
  if (Number(v) >= 0.5) return "chip-warn-text";
  return "positive";
}

function clearOverlays() {
  if (!chart) return;
  for (const s of overlays) {
    try { chart.removeSeries(s); } catch (_) {}
  }
  overlays = [];
}

function addLine(data, color, opts = {}) {
  if (!chart || !data || !data.length) return;
  // 排序 + 去除同一時間點的重複值，避免 lightweight-charts 的 ASC 斷言
  const sorted = data
    .map((p) => {
      if (!p || !p.time) return null;
      const value = valuationFinite(p.value);
      if (value === null) return null;
      return { time: p.time, value };
    })
    .filter(Boolean)
    .sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
  const dedup = [];
  for (const p of sorted) {
    if (!dedup.length || dedup[dedup.length - 1].time !== p.time) dedup.push(p);
  }
  if (!dedup.length) return;
  const s = chart.addLineSeries({
    color,
    lineWidth: opts.width || 2,
    lineStyle: opts.style ?? LineStyle.Solid,
    priceLineVisible: false,
    lastValueVisible: false,
    crosshairMarkerVisible: false,
  });
  s.setData(dedup);
  overlays.push(s);
}

function median(nums) {
  const xs = nums.filter((v) => Number.isFinite(v)).slice().sort((a, b) => a - b);
  if (!xs.length) return 0;
  const mid = Math.floor(xs.length / 2);
  return xs.length % 2 ? xs[mid] : (xs[mid - 1] + xs[mid]) / 2;
}

function avgVolume(data, idx, win = 20) {
  const start = Math.max(0, idx - win);
  const vols = data.slice(start, idx).map((b) => Number(b.volume || 0)).filter((v) => v > 0);
  return vols.length ? vols.reduce((a, b) => a + b, 0) / vols.length : 0;
}

function volumeRatioAt(data, idx) {
  const avg = avgVolume(data, idx, 20);
  const cur = Number(data[idx]?.volume || 0);
  return avg > 0 ? cur / avg : 0;
}

function pivotIndexes(data, side, win = 3) {
  const out = [];
  for (let i = win; i < data.length - win; i++) {
    const v = Number(side === "high" ? data[i].high : data[i].low);
    let ok = true;
    for (let k = 1; k <= win; k++) {
      const left = Number(side === "high" ? data[i - k].high : data[i - k].low);
      const right = Number(side === "high" ? data[i + k].high : data[i + k].low);
      if (side === "high" && (left > v || right > v)) { ok = false; break; }
      if (side === "low" && (left < v || right < v)) { ok = false; break; }
    }
    if (ok) out.push(i);
  }
  return out;
}

function clusterLevels(levels, tolerancePct) {
  const sorted = levels.filter((v) => Number.isFinite(v) && v > 0).slice().sort((a, b) => a - b);
  const groups = [];
  for (const lv of sorted) {
    const last = groups[groups.length - 1];
    if (!last || Math.abs(lv - last.avg) / last.avg > tolerancePct) {
      groups.push({ values: [lv], avg: lv });
    } else {
      last.values.push(lv);
      last.avg = last.values.reduce((a, b) => a + b, 0) / last.values.length;
    }
  }
  return groups.map((g) => g.avg);
}

function scoreSRLevel(data, level, type, tolerancePct) {
  const n = data.length;
  let touches = 0;
  let score = 0;
  let lastTouchIdx = -1;
  let failedBreaks = 0;
  let realBreaks = 0;

  for (let i = 0; i < n; i++) {
    const b = data[i];
    const open = Number(b.open);
    const high = Number(b.high);
    const low = Number(b.low);
    const close = Number(b.close);
    const range = Math.max(high - low, level * 0.001);
    const body = Math.abs(close - open);
    const upper = high - Math.max(open, close);
    const lower = Math.min(open, close) - low;
    const nearHigh = Math.abs(high - level) / level <= tolerancePct || (high >= level && close <= level);
    const nearLow = Math.abs(low - level) / level <= tolerancePct || (low <= level && close >= level);
    const recency = 0.55 + 0.45 * (i + 1) / n;
    const volRatio = volumeRatioAt(data, i);
    const volScore = Math.min(Math.max(volRatio - 0.8, 0), 1.8) * 0.18;

    if (type === "resistance") {
      const rejected = nearHigh && close <= level * (1 + tolerancePct * 0.25);
      const wickReject = upper >= Math.max(body * 0.8, range * 0.25);
      const failedBreak = high > level * (1 + tolerancePct * 0.35) && close < level;
      if (rejected) {
        touches += 1;
        lastTouchIdx = i;
        score += recency * (1 + volScore + (wickReject ? 0.45 : 0) + (failedBreak ? 0.65 : 0));
        if (failedBreak) failedBreaks += 1;
      }
      if (close > level * (1 + tolerancePct * 1.25)) realBreaks += 1;
    } else {
      const bounced = nearLow && close >= level * (1 - tolerancePct * 0.25);
      const wickBounce = lower >= Math.max(body * 0.8, range * 0.25);
      const failedBreak = low < level * (1 - tolerancePct * 0.35) && close > level;
      if (bounced) {
        touches += 1;
        lastTouchIdx = i;
        score += recency * (1 + volScore + (wickBounce ? 0.45 : 0) + (failedBreak ? 0.65 : 0));
        if (failedBreak) failedBreaks += 1;
      }
      if (close < level * (1 - tolerancePct * 1.25)) realBreaks += 1;
    }
  }

  if (touches < 2) return null;
  score += Math.min(touches, 6) * 0.35 + failedBreaks * 0.5;
  score -= realBreaks * 0.7;
  if (lastTouchIdx >= 0) score += ((lastTouchIdx + 1) / n) * 0.6;
  if (score <= 0) return null;
  return { level, type, touches, score, failedBreaks, realBreaks };
}

function detectSRZones(data, lookback) {
  const recent = data.slice(-lookback);
  if (recent.length < 20) return { supports: [], resistances: [], tolerancePct: 0.008 };
  const ranges = recent
    .map((b) => (Number(b.high) - Number(b.low)) / Math.max(Number(b.close), 1))
    .filter((v) => Number.isFinite(v) && v > 0);
  const tolerancePct = Math.min(0.025, Math.max(0.006, median(ranges) * 0.55));
  const highIdx = pivotIndexes(recent, "high", 3);
  const lowIdx = pivotIndexes(recent, "low", 3);
  const resistanceCandidates = [];
  const supportCandidates = [];

  for (const i of highIdx) {
    resistanceCandidates.push(Number(recent[i].high));
    resistanceCandidates.push(Math.max(Number(recent[i].open), Number(recent[i].close)));
  }
  for (const i of lowIdx) {
    supportCandidates.push(Number(recent[i].low));
    supportCandidates.push(Math.min(Number(recent[i].open), Number(recent[i].close)));
  }

  // 收回/反彈本身也是有效價位來源：高過收回看壓力、低過收回看支撐。
  for (let i = 1; i < recent.length; i++) {
    const b = recent[i];
    const high = Number(b.high), low = Number(b.low), close = Number(b.close), open = Number(b.open);
    if (high > Math.max(open, close) * (1 + tolerancePct)) resistanceCandidates.push(high, Math.max(open, close));
    if (low < Math.min(open, close) * (1 - tolerancePct)) supportCandidates.push(low, Math.min(open, close));
  }

  const resistanceLevels = clusterLevels(resistanceCandidates, tolerancePct);
  const supportLevels = clusterLevels(supportCandidates, tolerancePct);
  const resistances = resistanceLevels
    .map((lv) => scoreSRLevel(recent, lv, "resistance", tolerancePct))
    .filter(Boolean)
    .sort((a, b) => b.score - a.score)
    .slice(0, 2);
  const supports = supportLevels
    .map((lv) => scoreSRLevel(recent, lv, "support", tolerancePct))
    .filter(Boolean)
    .sort((a, b) => b.score - a.score)
    .slice(0, 2);
  return { supports, resistances, tolerancePct };
}

function drawSRZone(recent, zone, tolerancePct) {
  const t0 = recent[0].date;
  const t1 = recent[recent.length - 1].date;
  if (t0 === t1) return;
  const color = zone.type === "resistance" ? "#ff3b30" : "#34c759";
  const lv = Number(zone.level);
  const upper = lv * (1 + tolerancePct);
  const lower = lv * (1 - tolerancePct);
  addLine([{ time: t0, value: lv }, { time: t1, value: lv }], color, { style: LineStyle.Dashed, width: 2 });
  addLine([{ time: t0, value: upper }, { time: t1, value: upper }], color, { style: LineStyle.Dotted, width: 1 });
  addLine([{ time: t0, value: lower }, { time: t1, value: lower }], color, { style: LineStyle.Dotted, width: 1 });
}

function redrawOverlays() {
  if (!chart || !bars.value.length) return;
  clearOverlays();
  const data = bars.value;

  if (showMA20.value) {
    const ma = data.map((b) => (b.ma20 != null ? { time: b.date, value: Number(b.ma20) } : null)).filter(Boolean);
    addLine(ma, "#e08700");
  }
  if (showBoll.value) {
    const up = data.map((b) => (b.boll_upper != null ? { time: b.date, value: Number(b.boll_upper) } : null)).filter(Boolean);
    const lo = data.map((b) => (b.boll_lower != null ? { time: b.date, value: Number(b.boll_lower) } : null)).filter(Boolean);
    addLine(up, "#a45fdd", { style: LineStyle.Dashed, width: 1 });
    addLine(lo, "#a45fdd", { style: LineStyle.Dashed, width: 1 });
  }
  if (showSR.value && data.length >= 2) {
    const win = Math.max(20, Math.min(srLookback.value || 60, data.length));
    const recent = data.slice(-win);
    const sr = srAnalysis.value;
    for (const z of sr.resistances) drawSRZone(recent, z, sr.tolerancePct);
    for (const z of sr.supports) drawSRZone(recent, z, sr.tolerancePct);
  }
  if (showTrend.value) {
    // 依標準技術分析定義繪製上升支撐線（低點墊高）與下降壓力線（高點遞減）並延伸至最新 K 棒
    for (const line of trendlineAnalysis.value.lines) {
      const isUp = line.type === "uptrend";
      const isBroken = line.status === "broken_up" || line.status === "broken_down";
      const color = isUp
        ? (line.confirmed ? "#0284c7" : "rgba(2, 132, 199, 0.72)")
        : (line.confirmed ? "#be123c" : "rgba(190, 18, 60, 0.72)");
      addLine(line.points, color, {
        style: isBroken ? LineStyle.Dashed : LineStyle.Solid,
        width: 2,
      });
    }
  }
  if (!isGlobal.value && showValuation.value && valuationOverlayPlan.value.available) {
    const colors = ["#1f8a4c", "#55a95e", "#798b3d", "#b7791f", "#b4535a"];
    const lineStyle = valuationOverlayPlan.value.isTimeVarying ? LineStyle.Solid : LineStyle.Dashed;
    valuationOverlayPlan.value.series.forEach((points, index) => {
      addLine(points, colors[index], { style: lineStyle, width: index === 2 ? 2 : 1 });
    });
  }
}

function destroyChart() {
  if (ro) {
    try { ro.disconnect(); } catch (_) {}
    ro = null;
  }
  if (chart) {
    chart.remove();
    chart = null;
    series = null;
    volumeSeries = null;
    overlays = [];
    patternOverlays = [];
  }
}

function buildChart() {
  destroyChart();
  if (!chartEl.value || !bars.value.length) return;
  const { candles, volumes } = normalizeChartBars(bars.value);
  if (!candles.length) return;

  chart = createChart(chartEl.value, {
    layout: {
      background: { type: ColorType.Solid, color: "#ffffff" },
      textColor: "#48484d",
    },
    grid: {
      vertLines: { color: "#f0f0f2" },
      horzLines: { color: "#f0f0f2" },
    },
    rightPriceScale: { borderColor: "#e2e2e6" },
    timeScale: { borderColor: "#e2e2e6" },
    width: chartEl.value.clientWidth,
    height: 440,
  });

  series = chart.addCandlestickSeries({
    upColor: "#ff3b30",
    downColor: "#34c759",
    borderVisible: false,
    wickUpColor: "#ff3b30",
    wickDownColor: "#34c759",
  });

  series.setData(candles);
  volumeSeries = chart.addHistogramSeries({
    priceFormat: { type: "volume" },
    priceScaleId: "volume",
    color: "rgba(0, 113, 227, 0.28)",
  });
  volumeSeries.priceScale().applyOptions({ scaleMargins: { top: 0.78, bottom: 0 } });
  volumeSeries.setData(volumes);
  chart.timeScale().fitContent();

  redrawOverlays();
  refreshBranchMarkers();
  if (activeIdx.value >= 0 && patterns.value[activeIdx.value]) {
    drawPattern(patterns.value[activeIdx.value]);
  }

  ro = new ResizeObserver(() => {
    if (!chart || !chartEl.value) return;
    chart.applyOptions({ width: chartEl.value.clientWidth });
  });
  ro.observe(chartEl.value);
}

let loadedStockId = "";
let loadedTf = "";
let activeTargetStockId = "";
let activeTargetTf = "";
let loadSeq = 0;
let activeAbort = null;
let unmounted = false;
const LAST_VIEW_KEY = "chartAnalysis:lastView";

function normalizeStockId(value) {
  const raw = String(value || "").trim();
  return /^\d+$/.test(raw) ? raw : raw.toUpperCase();
}

function saveLastView() {
  const sid = normalizeStockId(stockId.value);
  if (!sid) return;
  const payload = { stock_id: sid, tf: tf.value || "D" };
  try {
    localStorage.setItem(LAST_VIEW_KEY, JSON.stringify(payload));
  } catch (_) {}
}

function loadLastView() {
  try {
    const raw = localStorage.getItem(LAST_VIEW_KEY);
    if (!raw) return null;
    const obj = JSON.parse(raw);
    const sid = normalizeStockId(obj?.stock_id);
    const t = String(obj?.tf || "D").toUpperCase();
    if (!sid) return null;
    return { stock_id: sid, tf: ["D", "W", "M"].includes(t) ? t : "D" };
  } catch (_) {
    return null;
  }
}

function submitChartStock() {
  if (normalizeStockId(stockId.value)) {
    loadKline(false);
    return;
  }
  if (chartSearch.value?.submit() === false) {
    error.value = "請輸入完整代號或名稱，或從搜尋結果選擇股票。";
  }
}

async function loadKline(forceOrItem = false, options = {}) {
  const force = forceOrItem === true;
  const { syncRoute = true } = options;
  error.value = "";
  aiError.value = "";
  const explicitId = typeof forceOrItem === "object" && forceOrItem?.stock_id ? forceOrItem.stock_id : stockId.value;
  const id = normalizeStockId(explicitId);
  if (!id) {
    error.value = "請輸入股票代號";
    loading.value = false;
    return;
  }
  if (stockId.value !== id) stockId.value = id;

  activeAbort?.abort();
  activeAbort = new AbortController();
  const signal = activeAbort.signal;
  const seq = ++loadSeq;
  const targetTf = tf.value;
  const isNewStock = id !== loadedStockId;
  const isNewTf = targetTf !== loadedTf;
  activeTargetStockId = id;
  activeTargetTf = targetTf;
  loading.value = true;

  if (isNewStock) {
    name.value = "";
    bars.value = [];
    stockLatestKlineDate.value = null;
    metaLine.value = "";
    themeInfo.value = null;
    isGlobal.value = false;
    globalMarket.value = "";
    globalCurrency.value = "";
    aiResult.value = null;
    chip.value = null;
    chipError.value = "";
    chipSeries.value = null;
    destroyChipMiniCharts();
    patterns.value = [];
    patternsTried.value = false;
    patternsError.value = "";
    clearPatternOverlays();
    activeIdx.value = -1;
    kbResult.value = null;
    kbError.value = "";
    selectedBranchId.value = "";
    branchMarkers = [];
    analysis.value = null;
    analysisError.value = "";
    valuation.value = null;
    derivatives.value = null;
    institutional.value = null;
    etfExposure.value = null;
    etfExpanded.value = false;
    warrants.value = null;
    supplyChain.value = null;
    selectedSegmentId.value = "";
    destroyChart();
  } else if (isNewTf) {
    bars.value = [];
    patterns.value = [];
    patternsTried.value = false;
    patternsError.value = "";
    clearPatternOverlays();
    activeIdx.value = -1;
    destroyChipMiniCharts();
    destroyChart();
  }

  if (syncRoute) {
    const nextQuery = { stock_id: id, tf: targetTf };
    if (!isNewStock && route.query.branch_id) nextQuery.branch_id = String(route.query.branch_id);
    if (String(route.query.stock_id || "") !== id || String(route.query.tf || "D").toUpperCase() !== targetTf || (isNewStock && route.query.branch_id)) {
      router.replace({ path: "/chart", query: nextQuery });
    }
  }

  try {
    // 日線預設 360 根（約 18 個月）；週線 200 根（約 4 年）；月線 120 根（約 10 年）
    const limit = targetTf === "M" ? 120 : (targetTf === "W" ? 200 : 360);
    const url = `/api/stocks/${encodeURIComponent(id)}/kline?limit=${limit}&tf=${targetTf}`;
    const klinePromise = cachedFetch(`kline:${id}:${targetTf}:${limit}`, () => fetchJson(url, { force, signal }), { force });
    const manifestPromise = isStaticApiMode && (force || !manifest.value)
      ? fetchStaticManifest({ force })
      : null;
    const needAnalysisFetch = (isNewStock || force || !analysis.value) && /^\d{4}$/.test(id);
    const parallelAnalysisPromise = needAnalysisFetch
      ? fetchStockAnalysis(id, force, signal).then(
        (payload) => ({ ok: true, payload }),
        (err) => ({ ok: false, err }),
      )
      : null;

    const json = await klinePromise;
    if (seq !== loadSeq || unmounted) return;
    bars.value = json.bars || [];
    const loadedBarDate = resolveLatestKlineBarDate(bars.value);
    if (loadedBarDate) stockLatestKlineDate.value = loadedBarDate;
    name.value = json.name || "";
    isGlobal.value = Boolean(json.is_global);
    globalMarket.value = json.market || "";
    globalCurrency.value = json.currency || "";
    themeInfo.value = json.theme || null;
    metaLine.value = `${json.stock_id} ${name.value ? "／" + name.value : ""}，${tfLabel(targetTf)}線，共 ${json.count} 根`;
    loadedStockId = id;
    loadedTf = targetTf;
    saveLastView();
    if (manifestPromise) {
      const m = await manifestPromise;
      if (seq === loadSeq && !unmounted && m) manifest.value = m;
    }

    if (!isGlobal.value) {
      if (parallelAnalysisPromise) {
        const result = await parallelAnalysisPromise;
        if (seq !== loadSeq || unmounted) return;
        if (result.ok) {
          analysisError.value = "";
          applyStockAnalysisPayload(result.payload, targetTf);
        } else if (result.err?.name !== "AbortError") {
          analysisError.value = isStaticApiMode
            ? "本次個股延伸分析資料更新未完成"
            : (result.err?.message || "個股延伸分析載入失敗");
          clearStockAnalysisState();
          if (!isStaticApiMode) await Promise.all([loadChipStrength(force), loadChipSeries(force)]);
        }
      } else if (isNewStock || force || !analysis.value) {
        await loadStockAnalysis(force, id, seq, signal);
      } else if (isNewTf && analysis.value) {
        patterns.value = selectAnalysisPatternsForTimeframe(analysis.value?.patterns, targetTf);
        patternsTried.value = true;
      }
      if (!isStaticApiMode && seq === loadSeq && !unmounted) {
        await loadAiAvailability(force);
      }
    }
    if (seq !== loadSeq || unmounted) return;
    await nextTick();
    if (seq !== loadSeq || unmounted) return;
    buildChart();
    if (!isGlobal.value && targetTf === "D") buildChipMiniCharts();
  } catch (e) {
    if (e?.name === "AbortError" || seq !== loadSeq || unmounted) return;
    error.value = e.message || "載入失敗";
  } finally {
    if (seq === loadSeq && !unmounted) loading.value = false;
  }
}

async function switchTf(t) {
  if (t === tf.value) return;
  tf.value = t;
  await loadKline(false);
}

async function runAi(force = false) {
  aiError.value = "";
  const id = stockId.value || "";
  if (!id || !bars.value.length) return;
  loading.value = true;
  try {
    const url = `/api/stocks/${encodeURIComponent(id)}/ai-chart-analysis?limit=200&tail_for_prompt=72`;
    const json = await cachedFetch(`ai:${id}:200`, () => fetchJson(url, { force }), { force });
    aiResult.value = json;
    if (json?.theme) themeInfo.value = json.theme;
  } catch (e) {
    aiError.value = e.message || "分析失敗";
  } finally {
    loading.value = false;
  }
}

// ==== 技術型態偵測 ====
function clearPatternOverlays() {
  patternMarkers = [];
  if (!chart) {
    patternOverlays = [];
    return;
  }
  for (const s of patternOverlays) {
    try { chart.removeSeries(s); } catch (_) {}
  }
  patternOverlays = [];
  applyChartMarkers();
}

function applyChartMarkers() {
  const markers = mergeChartMarkers(patternMarkers, branchMarkers);
  try { series?.setMarkers(markers); } catch (_) {}
}

function markerLots(value) {
  const n = Math.abs(Number(value || 0));
  if (n >= 10000) return `${(n / 1000).toFixed(0)}K`;
  if (n >= 1000) return `${(n / 1000).toFixed(1)}K`;
  return Math.round(n).toLocaleString("zh-TW");
}

function refreshBranchMarkers() {
  const row = selectedBranch.value;
  if (!showBranchTrades.value || !row || tf.value !== "D") {
    branchMarkers = [];
    applyChartMarkers();
    return;
  }
  const history = (row.history || []).filter((item) => Number(item.net || 0) !== 0);
  const strongestIndex = (side) => history.reduce((best, item, index) => {
    const net = Number(item.net || 0);
    if ((side === "buy" && net <= 0) || (side === "sell" && net >= 0)) return best;
    return best < 0 || Math.abs(net) > Math.abs(Number(history[best]?.net || 0)) ? index : best;
  }, -1);
  const labeled = new Set([
    strongestIndex("buy"),
    strongestIndex("sell"),
    history.length - 1,
  ].filter((index) => index >= 0));
  branchMarkers = history.map((item, index) => {
      const isBuy = Number(item.net) > 0;
      return {
        time: item.date,
        position: isBuy ? "belowBar" : "aboveBar",
        color: isBuy ? "#e0271c" : "#1d9a44",
        shape: isBuy ? "arrowUp" : "arrowDown",
        text: labeled.has(index) ? `${isBuy ? "買" : "賣"} ${markerLots(item.net)}` : "",
      };
    });
  applyChartMarkers();
}

function addPatternLine(points, color, opts = {}) {
  if (!chart || !points || points.length < 2) return;
  const sorted = points
    .filter((p) => p && p.time && p.value != null && !Number.isNaN(Number(p.value)))
    .slice()
    .sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
  // 依時間去重：同一日期只保留第一筆，避免 "data must be asc ordered" 斷言
  const dedup = [];
  for (const p of sorted) {
    if (!dedup.length || dedup[dedup.length - 1].time !== p.time) dedup.push(p);
  }
  if (dedup.length < 2) return;
  const s = chart.addLineSeries({
    color,
    lineWidth: opts.width || 2,
    lineStyle: opts.style || LineStyle.Solid,
    priceLineVisible: false,
    lastValueVisible: false,
    crosshairMarkerVisible: false,
  });
  s.setData(dedup);
  patternOverlays.push(s);
}

const DIR_COLOR = { bullish: "#34c759", bearish: "#ff3b30", both: "#0071e3" };
function colorOf(p) { return ownLookup(DIR_COLOR, p?.direction, DIR_COLOR.both); }

function drawPattern(p) {
  if (!chart || !p || !p.anchors || !p.anchors.length) return;
  clearPatternOverlays();
  const color = colorOf(p);

  // 若多個錨點落在同一天，依照 role 分配不同的 position，避免 markers 重疊
  const seenDate = new Map();
  patternMarkers = p.anchors.map((a) => {
    const cnt = (seenDate.get(a.date) || 0);
    seenDate.set(a.date, cnt + 1);
    const isDown = a.role && /^(T|Trough|Bot|Flag_Bot|Pole_Start|LS|H|RS)/i.test(a.role);
    return {
      time: a.date,
      position: isDown ? "belowBar" : "aboveBar",
      color,
      shape: "circle",
      text: a.role || "",
    };
  });
  applyChartMarkers();

  const id = p.pattern_id;
  // 依時間遞增排序，並依 (date, role) 去重
  const points = p.anchors
    .slice()
    .sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : 0));
  const first = points[0];
  const last = points[points.length - 1];
  // 取 bars 最後一根日期當延伸終點；若和 last.date 相同就退回用 last.date
  const lastBarDate = bars.value[bars.value.length - 1]?.date || last.date;
  const extendEnd = lastBarDate > last.date ? lastBarDate : last.date;

  const drawNeckline = (value) => {
    if (first.date === last.date) return; // 無法畫線
    addPatternLine(
      [
        { time: first.date, value },
        { time: last.date, value },
      ],
      color,
      { style: LineStyle.Dashed, width: 2 }
    );
  };

  if (
    id === "double_top" ||
    id === "double_bottom" ||
    id === "head_and_shoulders_top" ||
    id === "inverse_head_and_shoulders" ||
    id === "triple_top" ||
    id === "triple_bottom"
  ) {
    if (p.neckline != null) drawNeckline(p.neckline);
    if (p.target != null && extendEnd !== last.date) {
      addPatternLine(
        [
          { time: last.date, value: p.target },
          { time: extendEnd, value: p.target },
        ],
        color,
        { style: LineStyle.Dotted, width: 1 }
      );
    }
  }
  if (
    id === "symmetric_triangle" ||
    id === "ascending_triangle" ||
    id === "descending_triangle" ||
    id === "rising_wedge" ||
    id === "falling_wedge" ||
    id === "rectangle"
  ) {
    const getAnchor = (role) => points.find((x) => x.role === role);
    const P1 = getAnchor("P1"),
      P2 = getAnchor("P2"),
      T1 = getAnchor("T1"),
      T2 = getAnchor("T2");
    if (P1 && P2 && P1.date !== P2.date) {
      addPatternLine(
        [
          { time: P1.date, value: P1.price },
          { time: P2.date, value: P2.price },
        ],
        color,
        { style: LineStyle.Solid }
      );
    }
    if (T1 && T2 && T1.date !== T2.date) {
      addPatternLine(
        [
          { time: T1.date, value: T1.price },
          { time: T2.date, value: T2.price },
        ],
        color,
        { style: LineStyle.Solid }
      );
    }
  }
  if (id === "bull_flag" || id === "bear_flag" || id === "pennant") {
    const PS = points.find((x) => x.role === "Pole_Start");
    const PE = points.find((x) => x.role === "Pole_End");
    if (PS && PE && PS.date !== PE.date) {
      addPatternLine(
        [
          { time: PS.date, value: PS.price },
          { time: PE.date, value: PE.price },
        ],
        color,
        { style: LineStyle.Solid, width: 3 }
      );
    }
    const FT = points.find((x) => x.role === "Flag_Top");
    const FB = points.find((x) => x.role === "Flag_Bot");
    if (FT && extendEnd !== FT.date) {
      addPatternLine(
        [
          { time: FT.date, value: FT.price },
          { time: extendEnd, value: FT.price },
        ],
        color,
        { style: LineStyle.Dashed }
      );
    }
    if (FB && extendEnd !== FB.date) {
      addPatternLine(
        [
          { time: FB.date, value: FB.price },
          { time: extendEnd, value: FB.price },
        ],
        color,
        { style: LineStyle.Dashed }
      );
    }
    if (p.target != null && extendEnd !== last.date) {
      addPatternLine(
        [
          { time: last.date, value: p.target },
          { time: extendEnd, value: p.target },
        ],
        color,
        { style: LineStyle.Dotted }
      );
    }
  }

  // 通用：為所有型態畫出 進場 / 滿足點 / 停損 水平參考線（從最後錨點延伸到圖右）
  const drawLevel = (value, col, style, widthLine = 2) => {
    if (value == null) return;
    if (first.date === last.date) return;
    const startDate = last.date;
    const endDate = extendEnd !== startDate ? extendEnd : last.date;
    if (startDate === endDate) return;
    addPatternLine(
      [
        { time: startDate, value },
        { time: endDate, value },
      ],
      col,
      { style, width: widthLine }
    );
  };
  drawLevel(p.entry_price, "#eac54f", LineStyle.Solid, 2);        // 進場：金黃
  drawLevel(p.target_price, p.direction === "bearish" ? "#ff3b30" : "#34c759", LineStyle.Dashed, 2);
  drawLevel(p.stop_loss, "#86868b", LineStyle.Dotted, 1);         // 停損：灰虛線
}

function selectPattern(idx) {
  activeIdx.value = idx;
  const p = patterns.value[idx];
  drawPattern(p);
}

async function detectPatterns(force = false) {
  patternsError.value = "";
  const id = stockId.value || "";
  if (!id || !bars.value.length) return;
  if (isStaticApiMode && tf.value !== "D") {
    patternsTried.value = true;
    patterns.value = [];
    activeIdx.value = -1;
    clearPatternOverlays();
    return;
  }
  const seq = loadSeq;
  patternsTried.value = true;
  patternsLoading.value = true;
  patterns.value = [];
  activeIdx.value = -1;
  try {
    if (isStaticApiMode) {
      await loadStockAnalysis(force, id, seq);
      if (seq !== loadSeq || unmounted) return;
      if (patterns.value.length > 0) selectPattern(0);
      else clearPatternOverlays();
      return;
    }
    const n = Math.min(bars.value.length, tf.value === "D" ? 240 : 200);
    const url = `/api/stocks/${encodeURIComponent(id)}/patterns?tf=${tf.value}&bars=${n}&use_ai=true`;
    const key = `patterns:${id}:${tf.value}:${n}`;
    const json = await cachedFetch(key, () => fetchJson(url, { method: "POST" }), { force });
    if (seq !== loadSeq || unmounted) return;
    patterns.value = json.patterns || [];
    if (patterns.value.length > 0) {
      // 自動顯示第一個（信賴度最高）
      selectPattern(0);
    } else {
      clearPatternOverlays();
    }
  } catch (e) {
    if (seq === loadSeq && !unmounted) patternsError.value = e.message || "型態分析失敗";
  } finally {
    if (seq === loadSeq && !unmounted) patternsLoading.value = false;
  }
}

async function applyQuery() {
  const qid = route.query.stock_id;
  const auto = route.query.auto;
  if (qid && typeof qid === "string") {
    const normalizedId = normalizeStockId(qid);
    const rawTf = typeof route.query.tf === "string" ? route.query.tf.toUpperCase() : "";
    const targetTf = ["D", "W", "M"].includes(rawTf) ? rawTf : tf.value;
    if (normalizedId === activeTargetStockId && targetTf === activeTargetTf && (loading.value || bars.value.length)) {
      if (route.query.branch_id) chooseDefaultBranch();
      return;
    }
    stockId.value = normalizedId;
    tf.value = targetTf;
    await loadKline(false, { syncRoute: false });
    if (bars.value.length && patterns.value.length) selectPattern(0);
    if (auto && bars.value.length && !isStaticApiMode) {
      await runAi(false);
    }
    return;
  }
  const last = loadLastView();
  if (last) {
    stockId.value = normalizeStockId(last.stock_id);
    tf.value = last.tf;
    await loadKline(false, { syncRoute: false });
  }
}

onMounted(applyQuery);
watch(() => route.query, applyQuery);
watch([selectedBranchId, showBranchTrades], refreshBranchMarkers);
watch(valuation, () => {
  if (chart && bars.value.length && showValuation.value) redrawOverlays();
});
onMounted(() => { if (!isStaticApiMode) loadAiAvailability(false); });

onUnmounted(() => {
  unmounted = true;
  loadSeq += 1;
  activeAbort?.abort();
  destroyChart();
  destroyChipMiniCharts();
});
</script>

<style scoped>
.chart-page {
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
}
.chart-page > .card { margin-bottom: 0; }
.controls .row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.65rem;
  margin-top: 0.7rem;
}
.search-row :deep(.stock-search) { flex: 1 1 240px; max-width: 380px; }
.feedback { margin: 0.55rem 0 0; font-size: 0.84rem; }
.title-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 0.65rem 1rem;
}
.title-main { display: flex; flex-direction: column; gap: 0.35rem; min-width: 0; }
.analysis-header .title-row h2 { margin: 0; font-size: 1.25rem; line-height: 1.25; }
.analysis-header .title-row h2 span { color: var(--muted); font-weight: 600; }
.header-tags { display: flex; flex-wrap: wrap; align-items: center; gap: 0.35rem; }
.header-tag {
  padding: 0.14rem 0.5rem;
  border-radius: 999px;
  background: var(--panel);
  border: 1px solid var(--border);
  color: var(--text-2);
  font-size: 0.76rem;
}
.title-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; }
.intraday-pill {
  display: inline-flex;
  align-items: center;
  padding: 0.3rem 0.75rem;
  border-radius: 999px;
  background: var(--accent-weak);
  color: var(--accent);
  font-size: 0.82rem;
  font-weight: 600;
  text-decoration: none;
  white-space: nowrap;
}
.intraday-pill:hover { background: var(--accent); color: #fff; }
.ai-lamp {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  font-size: 0.78rem;
  color: var(--muted);
  padding: 0.22rem 0.65rem;
  border: 1px solid var(--border);
  border-radius: 999px;
}
.ai-lamp .dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  background: var(--muted);
}
.ai-lamp.ok .dot { background: var(--positive); }
.ai-lamp.warn .dot { background: #e08700; }
.ai-lamp.bad .dot { background: var(--negative); }
.ai-lamp.loading .dot { background: var(--accent); }
.chk { display: inline-flex; align-items: center; gap: 0.35rem; color: var(--text-2); font-size: 0.82rem; cursor: pointer; }
.chk input { min-width: unset; margin: 0; }
.sr-lookback { display: inline-flex; align-items: center; gap: 0.3rem; color: var(--muted); font-size: 0.78rem; }
.numin { min-width: unset !important; width: 3.8rem; padding: 0.18rem 0.35rem !important; font-size: 0.8rem; }
.small { font-size: 0.82rem; }
.chart-wrap { padding: 0; overflow: hidden; }
.chart-card-head { display: flex; justify-content: space-between; gap: 0.75rem 1rem; align-items: flex-start; padding: 0.9rem 1rem 0.55rem; }
.chart-card-head h3 { margin: 0; font-size: 1rem; }
.chart-card-head p { margin: 0.18rem 0 0; }
.chart-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.55rem 1rem;
  padding: 0.5rem 1rem;
  border-top: 1px solid var(--border);
  border-bottom: 1px solid var(--border);
  background: var(--panel);
}
.overlay-checks { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem 0.85rem; }
.branch-picker { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem 0.75rem; }
.branch-select-label { display: inline-flex; align-items: center; gap: 0.4rem; color: var(--muted); font-size: 0.8rem; }
.branch-select-label select { width: min(320px, 55vw); padding: 0.28rem 0.5rem; font-size: 0.8rem; }
.trendline-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem 0.65rem;
  padding: 0.45rem 1rem;
  border-bottom: 1px solid var(--border);
  background: var(--card);
  font-size: 0.78rem;
  line-height: 1.35;
}
.trendline-chip {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.3rem 0.45rem;
  max-width: 100%;
  padding: 0.22rem 0.55rem;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--panel);
  color: var(--text-2);
}
.trendline-chip.uptrend { border-left: 3px solid #0284c7; }
.trendline-chip.downtrend { border-left: 3px solid #be123c; }
.tline-swatch {
  display: inline-block;
  width: 20px;
  height: 2px;
  border-radius: 1px;
  flex: 0 0 auto;
}
.tline-swatch.uptrend { background: #0284c7; }
.tline-swatch.downtrend { background: #be123c; }
.tline-swatch.is-tentative { opacity: 0.72; }
.tline-swatch.uptrend.is-dashed {
  background: repeating-linear-gradient(to right, #0284c7 0 4px, transparent 4px 7px);
}
.tline-swatch.downtrend.is-dashed {
  background: repeating-linear-gradient(to right, #be123c 0 4px, transparent 4px 7px);
}
.tline-name { color: var(--text); font-weight: 700; }
.tline-confirm {
  padding: 0.06rem 0.36rem;
  border-radius: 4px;
  background: var(--panel-2);
  color: var(--muted);
  font-size: 0.72rem;
  font-weight: 600;
}
.tline-val { color: var(--text-2); }
.tline-val b { color: var(--text); font-weight: 700; }
.tline-status {
  padding: 0.08rem 0.42rem;
  border-radius: 999px;
  font-size: 0.72rem;
  font-weight: 700;
  white-space: nowrap;
}
.tline-status.intact { background: var(--accent-weak); color: var(--accent); }
.tline-status.testing { background: var(--warn-weak); color: var(--warn); }
.tline-status.broken_up { background: var(--positive-weak); color: var(--positive); }
.tline-status.broken_down { background: var(--negative-weak); color: var(--negative); }
.tline-status.is-weak-vol { background: var(--warn-weak); color: var(--warn); }
.tline-status.is-strong-vol { box-shadow: inset 0 0 0 1px currentColor; }
.tline-confluence {
  padding: 0.08rem 0.42rem;
  border-radius: 4px;
  background: color-mix(in srgb, #7c3aed 12%, transparent);
  color: #6d28d9;
  font-size: 0.72rem;
  font-weight: 700;
  white-space: nowrap;
}
.tline-far {
  padding: 0.06rem 0.36rem;
  border-radius: 4px;
  border: 1px dashed var(--border-strong);
  color: var(--muted);
  font-size: 0.71rem;
  font-weight: 600;
  white-space: nowrap;
}
.trendline-chip.is-far { opacity: 0.88; }
.trendline-empty { color: var(--muted); font-size: 0.78rem; }
.chart-el {
  width: 100%;
  min-height: 440px;
}
.branch-chart-footer {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  padding: 0.6rem 1rem 0.75rem;
  border-top: 1px solid var(--border);
  background: var(--panel);
}
.branch-overlay-meta { color: var(--text-2); font-size: 0.8rem; }
.branch-history-strip { display: flex; gap: 0.35rem; overflow-x: auto; padding: 0.1rem 0; scrollbar-width: thin; }
.branch-history-strip span { flex: 0 0 auto; padding: 0.22rem 0.45rem; border-radius: 4px; border-left: 2px solid #e0271c; background: rgba(224, 39, 28, 0.1); color: var(--text-2); font-size: 0.76rem; }
.branch-history-strip span.sell { border-color: #1d9a44; background: rgba(29, 154, 68, 0.12); }
.branch-history-strip b { color: #e0271c; }
.branch-history-strip .sell b { color: #1d9a44; }
.tw-up { color: #d92d20 !important; }
.tw-down { color: #15803d !important; }

.ai-block h3 { margin-top: 0; }
.engine { color: var(--muted); font-size: 0.84rem; }
.patterns,
.risks {
  margin: 0.5rem 0 0 1.1rem;
  color: var(--text-2);
  font-size: 0.88rem;
  line-height: 1.5;
}
.summary { margin: 0.75rem 0; line-height: 1.55; }
.horizons {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 0.85rem;
  margin-top: 0.85rem;
}
.hz {
  background: var(--panel);
  border-radius: var(--radius-sm);
  padding: 0.75rem;
}
.hz h4 { margin: 0 0 0.4rem; font-size: 0.9rem; color: var(--muted); }
.stance { font-weight: 700; margin: 0.2rem 0; }
.conf { font-size: 0.82rem; color: var(--muted); margin: 0 0 0.45rem; }
.rat { font-size: 0.88rem; line-height: 1.48; margin: 0; }
.disc { margin-top: 0.85rem; font-size: 0.78rem; color: var(--muted); }

.head-inline { display: flex; flex-wrap: wrap; align-items: center; gap: 0.45rem; }
.chip-block h3 { margin: 0; }
.chip-metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 0.7rem;
}
.chip-item {
  background: var(--panel);
  border-radius: var(--radius-sm);
  padding: 0.7rem 0.8rem;
}
.chip-item .k { margin: 0; color: var(--muted); font-size: 0.8rem; }
.chip-item .v { margin: 0.2rem 0; font-weight: 700; font-size: 1.1rem; }
.chip-sub { margin: 0.15rem 0 0; font-size: 0.78rem; color: var(--muted); line-height: 1.4; }
.tone-good { color: var(--positive); }
.tone-bad { color: var(--negative); }
.tone-na { color: var(--muted); }
.tone-neutral { color: var(--text-2); }
.chip-conclusion {
  margin-top: 0.7rem;
  display: flex;
  align-items: center;
  gap: 0.55rem;
  flex-wrap: wrap;
}
.tag-chip {
  display: inline-block;
  padding: 0.18rem 0.65rem;
  border-radius: 999px;
  font-size: 0.8rem;
  font-weight: 700;
}
.tag-chip.good { background: var(--positive-weak); color: var(--positive); }
.tag-chip.bad { background: var(--negative-weak); color: var(--negative); }
.tag-chip.neutral { background: var(--accent-weak); color: var(--accent); }
.chip-reason { color: var(--text-2); font-size: 0.86rem; }
.institution-panel { margin-top: 0.8rem; border-top: 1px solid var(--border); }
.institution-row { display: grid; grid-template-columns: minmax(130px, 1.25fr) repeat(3, minmax(90px, 0.75fr)); gap: 0.65rem; align-items: center; padding: 0.55rem 0; border-bottom: 1px solid var(--border); }
.institution-row > div > span { display: block; color: var(--muted); font-size: 0.76rem; }
.institution-row > div > strong { display: block; margin-top: 0.12rem; font-size: 0.88rem; }
.behavior-signals { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 0.55rem; margin-top: 0.65rem; }
.behavior-signal { padding: 0.55rem 0.65rem; border-radius: 6px; border-left: 3px solid var(--accent); background: var(--accent-weak); }
.behavior-signal.positive { border-color: var(--positive); background: var(--positive-weak); }
.behavior-signal.negative { border-color: var(--negative); background: var(--negative-weak); }
.behavior-signal strong, .behavior-signal span { display: block; font-size: 0.8rem; }
.behavior-signal span { margin-top: 0.15rem; color: var(--text-2); line-height: 1.45; }
.chip-series-block { margin-top: 0.9rem; padding-top: 0.75rem; border-top: 1px dashed var(--border-strong); }
.chip-series-block h4 { margin: 0 0 0.5rem; font-size: 0.9rem; color: var(--text-2); }
.chip-mini-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 0.75rem;
}
.chip-mini { background: var(--panel); border-radius: var(--radius-sm); padding: 0.45rem; overflow: hidden; }
.chip-mini-t { margin: 0 0 0.25rem; font-size: 0.78rem; color: var(--muted); }
.chip-mini-el { width: 100%; min-height: 120px; }
.card-disclosure { margin-top: 0.75rem; }
.chip-help { display: grid; gap: 0.35rem; font-size: 0.82rem; color: var(--text-2); line-height: 1.5; }
.chip-help p { margin: 0; }
.card-footer-action { margin-top: 0.7rem; }
.mini-btn { padding: 0.32rem 0.75rem; font-size: 0.8rem; }
.card-note { margin: 0.65rem 0 0; }

/* Timeframe 切換（分段控制器） */
.tf-group {
  display: inline-flex; background: var(--panel-2); border-radius: 999px; padding: 2px; overflow: hidden;
}
.tf-group .tf {
  background: transparent; color: var(--muted); border: none; padding: 0.35rem 0.85rem;
  cursor: pointer; border-radius: 999px; font-weight: 500;
}
.tf-group .tf.active { background: var(--card); color: var(--text); box-shadow: 0 1px 4px rgba(0,0,0,0.12); font-weight: 600; }
.tf-group .tf:hover:not(.active) { color: var(--text); }

/* 型態清單 */
.pattern-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 0.75rem; }
.pattern-item {
  background: var(--panel); border: 1px solid transparent; border-radius: var(--radius-sm); padding: 0.8rem; cursor: pointer;
  transition: border-color 0.15s, background 0.15s, box-shadow 0.15s;
}
.pattern-item:hover { border-color: var(--accent); box-shadow: var(--shadow); }
.pattern-item.active { border-color: var(--accent); background: var(--accent-weak); }
.pattern-item.is-low-edge { opacity: 0.82; border-style: dashed; border-color: var(--border-strong); }
.pattern-item.is-low-edge:hover,
.pattern-item.is-low-edge.active { opacity: 1; }
.pattern-item .tw-emp-meta { color: var(--text-2); }
.pattern-item .ph { display: flex; align-items: center; flex-wrap: wrap; gap: 0.4rem; }
.pattern-item .pname { font-size: 0.98rem; color: var(--text); font-weight: 600; }
.pattern-item .conf { margin-left: auto; font-weight: 700; color: var(--accent); font-size: 0.88rem; }
.pattern-item .desc { margin: 0.45rem 0 0.35rem; color: var(--text-2); font-size: 0.85rem; line-height: 1.48; }
.pattern-item .meta { margin: 0.2rem 0; color: var(--muted); font-size: 0.8rem; line-height: 1.45; }
.pattern-item .meta b { color: var(--text-2); font-weight: 600; }
.pattern-item .ai-rat { color: var(--warn); }
.pattern-item .levels {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
  margin: 0.45rem 0 0;
  align-items: center;
}
.pattern-item .lvl,
.pattern-item .lvl-mini {
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  padding: 0.16rem 0.55rem;
  border-radius: 999px;
  font-size: 0.78rem;
  background: var(--card);
  border: 1px solid var(--border-strong);
  color: var(--text-2);
}
.pattern-item .lvl-mini { font-size: 0.74rem; padding: 0.1rem 0.45rem; }
.pattern-item .lvl b { color: var(--muted); font-weight: 600; margin-right: 0.1rem; }
.pattern-item .lvl em { font-style: normal; color: var(--muted); font-size: 0.74rem; }
.pattern-item .lvl-entry { border-color: #e08700; color: #b25e00; }
.pattern-item .lvl-target.up { border-color: var(--positive); color: var(--positive); }
.pattern-item .lvl-target.dn { border-color: var(--negative); color: var(--negative); }
.pattern-item .lvl-target { border-color: var(--accent); color: var(--accent); }
.pattern-item .lvl-stop { border-color: var(--muted); color: var(--muted); }
.pattern-item .lvl-ok { border-color: var(--positive); color: var(--positive); }
.pattern-item .lvl-warn { border-color: var(--warn); color: var(--warn); }
.pattern-item .lvl-pending { border-color: var(--muted); color: var(--muted); }
.pattern-details { margin-top: 0.55rem; }

/* 標籤 */
.tag { display: inline-block; padding: 0.14rem 0.55rem; border-radius: 999px; font-size: 0.74rem; font-weight: 700; }
.tag.cat-reversal { background: var(--negative-weak); color: var(--negative); }
.tag.cat-continuation { background: var(--positive-weak); color: var(--positive); }
.tag.cat-bilateral { background: var(--accent-weak); color: var(--accent); }
.tag.cat-candlestick { background: var(--warn-weak); color: var(--warn); }
.tag.dir-bullish { background: var(--positive-weak); color: var(--positive); }
.tag.dir-bearish { background: var(--negative-weak); color: var(--negative); }
.tag.dir-both { background: var(--accent-weak); color: var(--accent); }

/* 關鍵分點（回測）區塊 */
.kb-block .kb-head {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 0.5rem 0.75rem;
  margin-bottom: 0.65rem;
}
.kb-block .kb-head h3 { margin: 0; font-size: 1rem; }
.kb-block .kb-actions { display: flex; gap: 0.5rem; align-items: center; }
.kb-block .kb-link {
  color: var(--accent); font-size: 0.84rem; font-weight: 600; text-decoration: none;
}
.kb-block .kb-link:hover { text-decoration: underline; }
.table-wrap { overflow-x: auto; max-width: 100%; -webkit-overflow-scrolling: touch; }
.kb-block .kb-table { min-width: 820px; font-size: 0.82rem; }
.kb-block .kb-table th, .kb-block .kb-table td { padding: 0.45rem 0.55rem; }
.kb-block .kb-name { min-width: 120px; }
.kb-block .kb-sub { display: block; color: var(--muted); font-size: 0.75rem; margin-top: 0.1rem; }
.kb-block .kb-stack strong, .kb-block .kb-stack small { display: block; line-height: 1.4; }
.kb-block .kb-stack small { color: var(--muted); font-size: 0.75rem; }
.kb-block .kb-reason { color: var(--muted); max-width: 240px; white-space: normal; line-height: 1.4; font-size: 0.78rem; }
.kb-block .kb-score { font-weight: 700; color: var(--warn); }
.kb-block .kb-badge {
  display: inline-block; padding: 1px 7px; margin-left: 4px;
  border-radius: 999px; font-size: 0.72rem; color: #fff;
}
.kb-block .kb-badge.ok { background: var(--positive); }
.kb-block .kb-badge.bad { background: var(--negative); }
.kb-block tr.keyRow { background: var(--positive-weak); }
.kb-block tr.flipRow { background: var(--negative-weak); }
.kb-footnote { margin: 0.6rem 0 0; }
.recent-branch-flow { display: grid; grid-template-columns: 1fr 1fr; gap: 0.6rem; margin: 0.6rem 0 0; }
.recent-branch-flow > div { padding: 0.6rem 0.7rem; background: var(--panel); border-radius: var(--radius-sm); }
.recent-branch-flow span { color: var(--muted); font-size: 0.76rem; }
.recent-branch-flow p { display: flex; flex-wrap: wrap; gap: 0.35rem 0.7rem; margin: 0.3rem 0 0; }
.recent-branch-flow button, .kb-branch-link { padding: 0; border: 0; background: transparent; color: var(--accent); font: inherit; font-size: 0.8rem; text-decoration: underline; cursor: pointer; font-weight: 600; }
.branch-battle { padding: 0.7rem 0.8rem; border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel); }
.battle-head { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; }
.battle-sides { display: grid; grid-template-columns: 1fr 1fr; gap: 0.8rem; margin-top: 0.55rem; }
.battle-side { display: grid; grid-template-columns: 1fr auto; gap: 0.25rem 0.5rem; align-items: center; }
.battle-side > span, .battle-side > small { color: var(--muted); font-size: 0.76rem; }
.battle-side > strong { font-size: 1rem; }
.battle-side > i { grid-column: 1 / -1; display: block; height: 6px; border-radius: 999px; overflow: hidden; background: var(--panel-2); }
.battle-side > i > b { display: block; height: 100%; max-width: 100%; background: var(--positive); }
.battle-side.sell > i > b { background: var(--negative); }
.branch-battle > p { margin: 0.6rem 0 0; color: var(--text-2); font-size: 0.82rem; line-height: 1.45; }
.chip-warn-text { color: var(--warn); }

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

.analysis-strip {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  overflow: hidden;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--card);
  box-shadow: var(--shadow);
}
.analysis-strip > div { min-width: 0; padding: 0.75rem 0.85rem; border-right: 1px solid var(--border); }
.analysis-strip > div:last-child { border-right: 0; }
.analysis-strip span { display: block; color: var(--muted); font-size: 0.76rem; }
.analysis-strip strong { display: block; margin-top: 0.18rem; font-size: 1.04rem; overflow-wrap: anywhere; }
.analysis-strip em { display: block; margin-top: 0.16rem; color: var(--muted); font-size: 0.76rem; font-style: normal; line-height: 1.35; }

/* 策略決策卡 */
.strategy-decision-card { border-top: 4px solid var(--border-strong); border-radius: var(--radius); }
.strategy-decision-card.decision-buy { border-top-color: var(--positive); }
.strategy-decision-card.decision-wait { border-top-color: var(--warn); }
.strategy-decision-card.decision-avoid { border-top-color: var(--negative); }
.strategy-decision-card.decision-historical { border-top-color: var(--warn); background: color-mix(in srgb, var(--card) 94%, var(--warn-weak)); }
.strategy-title-row { display: flex; align-items: center; flex-wrap: wrap; gap: 0.45rem 0.5rem; }
.strategy-scope-pill { display: inline-flex; align-items: center; padding: 0.14rem 0.5rem; border-radius: 999px; background: var(--panel); border: 1px solid var(--border); color: var(--muted); font-size: 0.72rem; font-weight: 600; line-height: 1.25; }
.strategy-historical-pill { display: inline-flex; align-items: center; padding: 0.16rem 0.55rem; border-radius: 999px; background: var(--warn-weak); color: var(--warn); border: 1px solid color-mix(in srgb, var(--warn) 35%, transparent); font-size: 0.75rem; font-weight: 700; line-height: 1.25; }
.strategy-historical-banner { display: grid; gap: 0.2rem; margin-top: 0.7rem; padding: 0.6rem 0.75rem; border-left: 3px solid var(--warn); border-radius: 6px; background: var(--warn-weak); color: var(--warn); font-size: 0.82rem; line-height: 1.48; }
.strategy-historical-banner span { color: var(--text-2); font-size: 0.78rem; }
.strategy-reconcile-note { display: flex; align-items: baseline; gap: 0.55rem; margin-top: 0.65rem; padding: 0.5rem 0.72rem; border-left: 3px solid var(--warn); border-radius: 6px; background: var(--warn-weak); color: var(--text-2); font-size: 0.8rem; line-height: 1.48; }
.strategy-reconcile-note strong { flex-shrink: 0; color: var(--warn); font-size: 0.78rem; }
.strategy-reconcile-note.is-warning { border-left-color: var(--negative); background: var(--negative-weak); }
.strategy-reconcile-note.is-warning strong { color: var(--negative); }
.strategy-decision-head { display: flex; justify-content: space-between; gap: 1rem; align-items: flex-start; }
.strategy-decision-head h3 { margin: 0; font-size: 1.15rem; }
.strategy-decision-head h3.strategy-view-bullish { color: var(--positive); }
.strategy-decision-head h3.strategy-view-bearish { color: var(--negative); }
.strategy-decision-head h3.strategy-view-neutral { color: var(--text-2); }
.strategy-decision-head h3.strategy-view-quarantined { color: var(--warn); }
.strategy-meta { margin: 0.25rem 0 0; color: var(--muted); font-size: 0.8rem; line-height: 1.45; }
.strategy-meta b { color: var(--text); }
.strategy-view-drivers { display: flex; flex-wrap: wrap; gap: 0.35rem; margin-top: 0.5rem; }
.strategy-view-drivers span { padding: 0.2rem 0.55rem; border-radius: 999px; background: var(--panel-2); color: var(--muted); font-size: 0.76rem; font-weight: 600; }
.strategy-view-drivers span.bullish { background: var(--positive-weak); color: var(--positive); }
.strategy-view-drivers span.bearish { background: var(--negative-weak); color: var(--negative); }
.strategy-view-drivers span.theme-chip,
.strategy-view-drivers span.blocker-chip.is-warn { background: var(--warn-weak); color: var(--warn); }
.strategy-view-drivers span.blocker-chip.is-neg { background: var(--negative-weak); color: var(--negative); }
.strategy-decision-action { text-align: right; flex-shrink: 0; }
.strategy-decision-action strong { display: block; font-size: 0.92rem; }
.strategy-decision-action small { display: block; margin-top: 0.15rem; color: var(--muted); font-size: 0.78rem; }
.strategy-action-links { display: inline-flex; align-items: center; gap: 0.65rem; margin-top: 0.25rem; }
.strategy-decision-action a { display: inline-block; color: var(--accent); text-decoration: none; font-size: 0.82rem; font-weight: 600; }
.strategy-decision-action a:hover { text-decoration: underline; }
.strategy-decision-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: 0.75rem; border: 1px solid var(--border); border-radius: var(--radius-sm); overflow: hidden; }
.strategy-decision-grid > div { min-width: 0; padding: 0.7rem 0.8rem; border-right: 1px solid var(--border); }
.strategy-decision-grid > div:last-child { border-right: 0; }
.strategy-decision-grid > div:only-child { grid-column: 1 / -1; }
.strategy-decision-grid > .strategy-watch-condition { grid-column: span 3; background: var(--panel); }
.strategy-decision-grid span, .strategy-decision-grid small { display: block; color: var(--muted); font-size: 0.76rem; line-height: 1.45; }
.strategy-decision-grid strong { display: block; margin: 0.2rem 0; font-size: 0.92rem; overflow-wrap: anywhere; }
.strategy-confirmation-order {
  margin-top: 0.65rem;
  padding: 0.68rem 0.82rem;
  border: 1px solid rgba(23, 92, 115, 0.3);
  border-left: 3px solid #175c73;
  border-radius: var(--radius-sm);
  background: rgba(23, 92, 115, 0.04);
  display: flex;
  flex-direction: column;
  gap: 0.45rem;
}
.sco-head { display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; flex-wrap: wrap; }
.sco-head strong { font-size: 0.82rem; color: #175c73; }
.sco-pill { padding: 0.12rem 0.5rem; border-radius: 999px; background: rgba(23, 92, 115, 0.12); color: #175c73; font-size: 0.72rem; font-weight: 700; white-space: nowrap; }
.sco-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; background: var(--card, #fff); }
.sco-grid > div { min-width: 0; padding: 0.55rem 0.7rem; border-right: 1px solid var(--border); }
.sco-grid > div:last-child { border-right: 0; }
.sco-grid span, .sco-grid small { display: block; color: var(--muted); font-size: 0.74rem; line-height: 1.4; }
.sco-grid strong { display: block; margin: 0.15rem 0; font-size: 0.9rem; }
.sco-note { margin: 0; color: var(--muted); font-size: 0.74rem; line-height: 1.48; }
@media (max-width: 680px) {
  .sco-grid { grid-template-columns: 1fr; }
  .sco-grid > div { border-right: 0; border-bottom: 1px solid var(--border); }
  .sco-grid > div:last-child { border-bottom: 0; }
}
.strategy-more { margin-top: 0.75rem; }
.strategy-more-body { display: grid; gap: 0.55rem; }
.strategy-decision-note { margin: 0; color: var(--muted); font-size: 0.78rem; line-height: 1.5; }
.strategy-chip-confirmation small { display: block; margin-top: 0.35rem; color: var(--muted); font-size: 0.78rem; line-height: 1.45; }
.strategy-quality-veto { display: grid; gap: 0.2rem; margin-top: 0.7rem; padding: 0.6rem 0.75rem; border-radius: 8px; background: var(--warn-weak); color: var(--warn); font-size: 0.8rem; line-height: 1.45; }
.strategy-integrated-line { display: flex; flex-wrap: wrap; gap: 0.4rem 0.9rem; color: var(--muted); font-size: 0.8rem; line-height: 1.45; }
.strategy-integrated-line b { color: var(--text); }
.strategy-exit-alert { margin-top: 0.7rem; padding: 0.6rem 0.75rem; border-radius: 8px; background: var(--negative-weak); color: var(--negative); }
.strategy-exit-alert strong { display: block; margin-bottom: 0.4rem; font-size: 0.84rem; }

.valuation-mode-caption { display: none; margin: 0.2rem 0 0; font-size: 0.76rem; color: var(--muted); }
.valuation-mode-caption strong { color: var(--text-2); font-weight: 700; }
.valuation-legend { display: flex; justify-content: flex-end; align-items: center; gap: 0.4rem 0.7rem; flex-wrap: wrap; max-width: 66%; }
.valuation-legend span { display: inline-flex; align-items: center; gap: 0.28rem; color: var(--muted); font-size: 0.76rem; }
.valuation-legend .valuation-mode-tag { padding: 0.12rem 0.48rem; border-radius: 999px; background: var(--accent-weak); color: var(--accent); font-weight: 700; font-size: 0.73rem; }
.valuation-legend i { width: 13px; height: 2px; background: var(--accent); }
.valuation-legend i.is-dashed { height: 0; background: transparent; border-top: 2px dashed var(--accent); }
.valuation-legend .vline-0 { background: #1f8a4c; }
.valuation-legend .vline-1 { background: #55a95e; }
.valuation-legend .vline-2 { background: #798b3d; }
.valuation-legend .vline-3 { background: #b7791f; }
.valuation-legend .vline-4 { background: #b4535a; }
.valuation-legend .vline-0.is-dashed { border-top-color: #1f8a4c; }
.valuation-legend .vline-1.is-dashed { border-top-color: #55a95e; }
.valuation-legend .vline-2.is-dashed { border-top-color: #798b3d; }
.valuation-legend .vline-3.is-dashed { border-top-color: #b7791f; }
.valuation-legend .vline-4.is-dashed { border-top-color: #b4535a; }

.analysis-grid { display: grid; grid-template-columns: repeat(12, minmax(0, 1fr)); gap: 0.9rem; }
.analysis-grid > .card { margin: 0; min-width: 0; }
.analysis-grid .chip-block { grid-column: span 12; }
.analysis-grid .fundamental-block,
.analysis-grid .etf-block,
.analysis-grid .derivatives-block { grid-column: span 4; }
.analysis-grid .supply-chain-block { grid-column: span 12; }
.section-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 0.5rem 0.75rem; margin-bottom: 0.75rem; }
.section-head h3 { margin: 0; font-size: 1rem; }
.section-head a { color: var(--accent); font-size: 0.82rem; font-weight: 600; text-decoration: none; }
.section-head a:hover { text-decoration: underline; }

/* 產業鏈與公司定位 */
.company-profile-card { margin-top: 0.75rem; padding: 0.75rem 0.85rem; border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel); }
.company-profile-card > header { display: flex; justify-content: space-between; gap: 0.75rem; align-items: flex-start; flex-wrap: wrap; }
.company-profile-card > header > div { display: flex; flex-wrap: wrap; align-items: center; gap: 0.4rem 0.6rem; }
.company-profile-card > header strong { color: var(--text); font-size: 0.9rem; }
.company-profile-card > header small { color: var(--muted); font-size: 0.76rem; white-space: nowrap; }
.company-profile-card > p { margin: 0.55rem 0 0; color: var(--text-2); font-size: 0.84rem; line-height: 1.55; }
.profile-disclosure { margin-top: 0.65rem; }
.external-reference-profile { margin-top: 0.6rem; padding: 0.55rem 0.7rem; border-radius: 6px; border-left: 3px solid var(--warn); background: var(--warn-weak); }
.external-reference-profile > strong { color: var(--warn); font-size: 0.78rem; }
.external-reference-profile > small { margin-left: 0.45rem; color: var(--muted); font-size: 0.75rem; }
.external-reference-profile > p { margin: 0.35rem 0 0; color: var(--text-2); font-size: 0.8rem; line-height: 1.5; }
.external-classification-block { margin-top: 0.55rem; }
.external-classification-block > small { color: var(--muted); font-size: 0.76rem; font-weight: 700; }
.external-classification-block > em { display: block; margin-top: 0.25rem; color: var(--muted); font-size: 0.75rem; font-style: normal; }
.external-classification-tags { display: flex; flex-wrap: wrap; gap: 0.35rem; margin-top: 0.35rem; }
.external-classification-tags span { padding: 0.18rem 0.45rem; border-radius: 4px; border: 1px dashed var(--warn); background: var(--card); color: var(--text-2); font-size: 0.76rem; }
.external-classification-tags em { color: var(--muted); font-size: 0.74rem; font-style: normal; }
.profile-source-badge { padding: 0.16rem 0.45rem; border-radius: 4px; background: var(--panel-2); color: var(--muted); font-size: 0.75rem; font-weight: 700; }
.profile-source-badge.confirmed { background: var(--positive-weak); color: var(--positive); }
.profile-source-badge.official { background: var(--accent-weak); color: var(--accent); }
.profile-source-badge.review { background: var(--warn-weak); color: var(--warn); }
.company-product-tags { display: flex; flex-wrap: wrap; align-items: center; gap: 0.35rem; }
.company-product-tags small { flex: 0 0 100%; color: var(--muted); font-size: 0.76rem; }
.company-product-tags span { padding: 0.18rem 0.45rem; border-radius: 4px; border: 1px solid var(--border); background: var(--card); color: var(--text-2); font-size: 0.78rem; }
.company-theme-list { display: grid; gap: 0.5rem; margin-top: 0.65rem; }
.company-theme-list article { padding: 0.55rem 0.65rem; border-radius: 6px; border-left: 3px solid var(--muted); background: var(--card); }
.company-theme-list article.confirmed { border-left-color: var(--positive); }
.company-theme-list article.ramp { border-left-color: var(--warn); }
.company-theme-list article.narrative { border-left-color: var(--accent); }
.company-theme-list article > div { display: flex; flex-wrap: wrap; align-items: center; gap: 0.35rem 0.5rem; }
.company-theme-list article span { padding: 0.14rem 0.4rem; border-radius: 4px; background: var(--panel-2); color: var(--text-2); font-size: 0.74rem; font-weight: 700; }
.company-theme-list article.confirmed span { background: var(--positive-weak); color: var(--positive); }
.company-theme-list article.ramp span { background: var(--warn-weak); color: var(--warn); }
.company-theme-list article.narrative span { background: var(--accent-weak); color: var(--accent); }
.company-theme-list article strong { font-size: 0.84rem; }
.company-theme-list article em { margin-left: auto; color: var(--muted); font-size: 0.75rem; font-style: normal; }
.company-theme-list article p { margin: 0.3rem 0 0; color: var(--muted); font-size: 0.78rem; line-height: 1.48; }
.theme-opportunity-note { margin: 0.55rem 0 0; padding: 0.45rem 0.6rem; border-radius: 6px; border-left: 3px solid var(--warn); background: var(--warn-weak); color: var(--text-2); font-size: 0.78rem; }
.company-profile-sources { display: flex; flex-wrap: wrap; gap: 0.4rem 0.75rem; margin-top: 0.55rem; }
.company-profile-sources a { color: var(--accent); font-size: 0.78rem; text-decoration: none; }
.company-profile-sources a:hover { text-decoration: underline; }

.data-note { margin: 0.65rem 0 0; padding: 0.5rem 0.65rem; border-radius: 6px; border-left: 3px solid var(--warn); background: var(--warn-weak); color: var(--text-2); font-size: 0.82rem; line-height: 1.48; }
.data-note.error { border-left-color: var(--negative); background: var(--negative-weak); color: var(--negative); }

.valuation-provenance { display: flex; flex-wrap: wrap; gap: 0.25rem 0.65rem; margin: 0 0 0.55rem; color: var(--muted); font-size: 0.75rem; line-height: 1.45; min-width: 0; }
.valuation-provenance span { overflow-wrap: anywhere; }
.valuation-lag-note { margin: 0 0 0.55rem; padding: 0.45rem 0.6rem; border-radius: 6px; border-left: 3px solid var(--warn); background: var(--warn-weak); color: var(--text-2); font-size: 0.77rem; line-height: 1.45; }
.valuation-flag-list { display: flex; flex-wrap: wrap; gap: 0.3rem; margin: 0 0 0.55rem; min-width: 0; }
.val-flag-pill { display: inline-flex; align-items: center; padding: 0.16rem 0.5rem; border-radius: 999px; font-size: 0.73rem; font-weight: 600; line-height: 1.35; white-space: normal; background: var(--panel); color: var(--text-2); border: 1px solid var(--border); }
.val-flag-pill.is-info { background: var(--accent-weak); color: var(--accent); border-color: transparent; }
.val-flag-pill.is-warn { background: var(--warn-weak); color: var(--warn); border-color: transparent; }
.val-flag-pill.is-neg { background: var(--negative-weak); color: var(--negative); border-color: transparent; }
.fundamental-metrics { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); border: 1px solid var(--border); border-radius: var(--radius-sm); overflow: hidden; }
.fundamental-metrics > div { min-width: 0; padding: 0.6rem 0.65rem; border-right: 1px solid var(--border); border-bottom: 1px solid var(--border); }
.fundamental-metrics > div:nth-child(2n) { border-right: 0; }
.fundamental-metrics > div:nth-last-child(-n+2) { border-bottom: 0; }
.fundamental-metrics span,
.derivative-row span { display: block; color: var(--muted); font-size: 0.76rem; }
.fundamental-metrics strong { display: block; margin-top: 0.18rem; font-size: 0.96rem; overflow-wrap: anywhere; }
.fundamental-metrics .metric-sub { display: block; margin-top: 0.14rem; font-size: 0.73rem; color: var(--muted); overflow-wrap: anywhere; }
.valuation-mini-band { display: grid; grid-template-columns: repeat(6, 1fr); gap: 2px; margin-top: 0.65rem; }
.valuation-mini-band span { padding: 0.35rem 0.15rem; color: #fff; text-align: center; font-size: 0.74rem; opacity: 0.62; border-radius: 3px; }
.valuation-mini-band span.active { opacity: 1; outline: 2px solid var(--text); outline-offset: 1px; font-weight: 700; }
.mini-tier-0 { background: #1f8a4c; }
.mini-tier-1 { background: #55a95e; }
.mini-tier-2 { background: #798b3d; }
.mini-tier-3 { background: #b7791f; }
.mini-tier-4 { background: #b4535a; }
.mini-tier-5 { background: #8f3a78; }

.derivative-row { display: grid; grid-template-columns: minmax(110px, 1.2fr) minmax(80px, 1fr); gap: 0.65rem; align-items: center; padding: 0.6rem 0; border-top: 1px solid var(--border); }
.derivative-row:first-of-type { border-top: 0; }
.derivative-row > div > strong { display: block; margin-bottom: 0.1rem; font-size: 0.88rem; }
.derivative-signal { padding: 0.18rem 0.5rem; border-radius: 5px; font-size: 0.75rem; font-style: normal; font-weight: 700; white-space: nowrap; }
.derivative-signal.potential_dilution { background: var(--negative-weak); color: var(--negative); }
.derivative-signal.watch { background: var(--warn-weak); color: var(--warn); }
.derivative-signal.low { background: var(--positive-weak); color: var(--positive); }
.warrant-box { margin-top: 0.7rem; padding-top: 0.7rem; border-top: 1px solid var(--border); }
.warrant-head { display: flex; justify-content: space-between; align-items: baseline; gap: 0.5rem; font-size: 0.86rem; }
.warrant-head span { color: var(--muted); font-size: 0.76rem; }
.warrant-metrics, .etf-summary { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); margin-top: 0.5rem; border: 1px solid var(--border); border-radius: var(--radius-sm); overflow: hidden; }
.warrant-metrics > div, .etf-summary > div { min-width: 0; padding: 0.5rem; border-right: 1px solid var(--border); }
.warrant-metrics > div:last-child, .etf-summary > div:last-child { border-right: 0; }
.warrant-metrics span, .etf-summary span { display: block; color: var(--muted); font-size: 0.75rem; }
.warrant-metrics strong, .etf-summary strong { display: block; margin-top: 0.15rem; font-size: 0.88rem; overflow-wrap: anywhere; }
.warrant-signal { margin: 0.5rem 0 0; padding: 0.45rem 0.6rem; border-radius: 6px; background: var(--panel); color: var(--text-2); font-size: 0.8rem; }
.warrant-signal.material { border-left: 3px solid var(--warn); }
.warrant-signal.notable { border-left: 3px solid var(--accent); }
.etf-meta-pills { display: flex; flex-wrap: wrap; gap: 0.35rem; margin-top: 0.5rem; min-width: 0; }
.etf-list { margin-top: 0.55rem; }
.etf-list > div { display: grid; grid-template-columns: minmax(0, 1fr) auto auto; gap: 0.45rem; align-items: center; padding: 0.45rem 0; border-bottom: 1px solid var(--border); font-size: 0.8rem; min-width: 0; }
.etf-holder-meta { min-width: 0; }
.etf-row-link { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 0.25rem 0.35rem; color: var(--text); text-decoration: none; max-width: 100%; min-width: 0; }
.etf-row-link:hover strong { text-decoration: underline; }
.etf-row-link strong { color: var(--accent); font-size: 0.82rem; }
.etf-kind-badge { display: inline-flex; align-items: center; padding: 0.06rem 0.32rem; border-radius: 4px; font-size: 0.68rem; font-weight: 700; line-height: 1.3; }
.etf-kind-badge.is-active { background: var(--accent-weak); color: var(--accent); }
.etf-kind-badge.is-passive { background: var(--panel-2); color: var(--muted); }
.etf-name-text { color: var(--text-2); font-size: 0.75rem; overflow-wrap: anywhere; }
.etf-asof { display: block; margin-top: 0.1rem; color: var(--muted); font-size: 0.71rem; }
.etf-weight-col, .etf-change-col { white-space: nowrap; text-align: right; }
.etf-expand-btn { margin-top: 0.55rem; width: 100%; }
.etf-exits-box { margin-top: 0.6rem; padding: 0.55rem 0.65rem; border-radius: var(--radius-sm); border-left: 3px solid var(--warn); background: var(--warn-weak); }
.etf-exits-head { font-size: 0.78rem; font-weight: 700; color: var(--warn); margin-bottom: 0.35rem; }
.etf-exit-row { display: flex; flex-direction: column; gap: 0.18rem; padding: 0.35rem 0; border-top: 1px solid color-mix(in srgb, var(--warn) 25%, transparent); min-width: 0; }
.etf-exit-row:first-of-type { border-top: 0; padding-top: 0; }
.etf-exit-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 0.45rem; min-width: 0; }
.etf-exit-sub { display: flex; justify-content: space-between; flex-wrap: wrap; gap: 0.2rem 0.5rem; color: var(--muted); font-size: 0.72rem; }

.position-line { display: grid; grid-template-columns: 2fr 1fr; margin-top: 0.65rem; border: 1px solid var(--border); border-radius: var(--radius-sm); overflow: hidden; }
.position-line > div { padding: 0.65rem 0.75rem; border-right: 1px solid var(--border); }
.position-line > div:last-child { border-right: 0; }
.position-line span { display: block; color: var(--muted); font-size: 0.76rem; }
.position-line strong { display: block; margin-top: 0.18rem; font-size: 0.92rem; }
.supply-tags { display: flex; flex-wrap: wrap; gap: 0.35rem; }
.supply-tags .segment-tag,
.supply-tags .topic-tag { padding: 0.24rem 0.55rem; border-radius: 6px; font-size: 0.78rem; font-weight: 600; }
.supply-tags .segment-tag { background: var(--accent-weak); color: var(--accent); border: 0; cursor: pointer; font: inherit; font-size: 0.78rem; font-weight: 700; }
.supply-tags .segment-tag.primary { outline: 1px solid color-mix(in srgb, var(--accent) 45%, transparent); }
.supply-tags .segment-tag.secondary { opacity: 0.92; }
.supply-tags .segment-tag.reference { border: 1px dashed var(--warn); background: var(--warn-weak); color: var(--warn); }
.supply-tags .segment-tag.active { background: var(--accent); color: #fff; outline: none; }
.supply-tags .segment-tag em { margin-left: 0.25rem; font-size: 0.72rem; font-style: normal; opacity: 0.85; }
.supply-tags .topic-tag { background: var(--panel); color: var(--text-2); border: 1px solid var(--border); font-weight: 500; }
.external-segment-note { margin: 0.55rem 0 0; padding: 0.5rem 0.65rem; border-radius: 6px; border-left: 3px solid var(--warn); background: var(--warn-weak); color: var(--text-2); font-size: 0.78rem; line-height: 1.5; }
.active-path { display: flex; flex-wrap: wrap; align-items: center; gap: 0.35rem; margin-top: 0.55rem; color: var(--muted); font-size: 0.78rem; }
.active-path span { padding: 0.18rem 0.45rem; border-radius: 4px; border: 1px solid var(--border); background: var(--card); color: var(--text-2); }
.active-path b { color: var(--accent); }
.role-badge { display: inline-block; margin-left: 0.35rem; padding: 0.1rem 0.4rem; border-radius: 4px; background: var(--panel); color: var(--text-2); font-size: 0.74rem; font-style: normal; font-weight: 600; }
.transmission-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 0.55rem; margin-top: 0.75rem; }
.transmission-card { padding: 0.65rem 0.75rem; border-radius: var(--radius-sm); border: 1px solid var(--border); background: var(--panel); font-size: 0.82rem; line-height: 1.48; }
.transmission-card.cost_pressure { border-left: 3px solid var(--negative); }
.transmission-card.pass_through { border-left: 3px solid var(--positive); }
.transmission-card.momentum_drag { border-left: 3px solid var(--warn); }
.transmission-head { display: flex; justify-content: space-between; gap: 0.5rem; margin-bottom: 0.25rem; font-weight: 700; }
.transmission-head em { font-style: normal; color: var(--muted); font-weight: 600; font-size: 0.76rem; }
.transmission-card p { margin: 0.25rem 0; }
.transmission-card ul { margin: 0.35rem 0 0; padding-left: 1.1rem; color: var(--text-2); font-size: 0.8rem; }
.transmission-path { color: var(--muted); font-size: 0.76rem; }
.transmission-sources { display: flex; gap: 0.5rem; margin-top: 0.4rem; }
.transmission-sources a { color: var(--accent); font-size: 0.76rem; text-decoration: none; }
.chokepoint-card { margin-top: 0.75rem; padding: 0.7rem 0.8rem; border-radius: var(--radius-sm); border: 1px solid var(--border); background: var(--warn-weak); }
.chokepoint-head { display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; margin-bottom: 0.35rem; font-size: 0.88rem; }
.chokepoint-head span { padding: 0.16rem 0.5rem; border-radius: 4px; font-size: 0.78rem; font-weight: 700; }
.chokepoint-high { background: var(--negative-weak); color: var(--negative); }
.chokepoint-mid { background: var(--warn-weak); color: var(--warn); }
.chokepoint-low { background: var(--positive-weak); color: var(--positive); }
.chokepoint-card ul { margin: 0; padding-left: 1.1rem; font-size: 0.8rem; line-height: 1.48; color: var(--text-2); }
.supply-events { display: grid; gap: 0.4rem; margin-bottom: 0.7rem; }
.supply-events > strong { font-size: 0.84rem; }
.supply-events a { display: grid; grid-template-columns: auto 1fr auto; gap: 0.45rem; align-items: center; color: var(--text-2); font-size: 0.8rem; text-decoration: none; }
.supply-events a:hover { color: var(--accent); }
.supply-events a span { padding: 0.14rem 0.4rem; border-radius: 4px; background: var(--warn-weak); color: var(--warn); font-size: 0.74rem; font-weight: 700; }
.supply-events a em { color: var(--muted); font-size: 0.75rem; font-style: normal; }
.trend-badge { display: inline-block; margin-left: 0.35rem; padding: 0.12rem 0.4rem; border-radius: 4px; font-size: 0.74rem; font-style: normal; font-weight: 700; }
.trend-badge.strong_up, .trend-badge.up { background: var(--positive-weak); color: var(--positive); }
.trend-badge.neutral, .trend-badge.pending { background: var(--panel); color: var(--muted); }
.trend-badge.down, .trend-badge.strong_down { background: var(--negative-weak); color: var(--negative); }
.leader-changes { display: flex; flex-direction: column; gap: 0.12rem; align-items: flex-end; }
.leader-changes small { color: var(--muted); font-size: 0.75rem; }
.chain-flow { display: grid; grid-template-columns: minmax(0, 1fr) 28px minmax(0, 1fr) 28px minmax(0, 1fr); align-items: stretch; margin-top: 0.7rem; }
.chain-node { min-width: 0; padding: 0.65rem 0.75rem; border-radius: var(--radius-sm); border: 1px solid var(--border); background: var(--panel); }
.chain-node.current { border-color: var(--accent); background: var(--accent-weak); }
.chain-node > span { color: var(--muted); font-size: 0.75rem; }
.chain-node > strong { display: block; margin-top: 0.2rem; font-size: 0.88rem; line-height: 1.4; }
.chain-arrow { display: grid; place-items: center; color: var(--muted); }
.chain-links { display: flex; flex-wrap: wrap; gap: 0.3rem 0.5rem; margin-top: 0.45rem; }
.chain-links a { color: var(--accent); font-size: 0.78rem; text-decoration: none; }
.chain-links a:hover { text-decoration: underline; }
.pricing-logic { margin: 0.75rem 0 0; padding: 0.6rem 0.75rem; border-radius: 6px; border-left: 3px solid var(--warn); background: var(--warn-weak); color: var(--text-2); font-size: 0.82rem; line-height: 1.5; }
.global-leaders { border-top: 1px solid var(--border); }
.leader-row { display: grid; grid-template-columns: minmax(150px, 1.4fr) auto auto minmax(180px, 2fr); gap: 0.7rem; align-items: center; padding: 0.55rem 0; border-bottom: 1px solid var(--border); }
.leader-row > div span { display: block; color: var(--muted); font-size: 0.75rem; }
.leader-row > strong, .leader-row > em { font-size: 0.84rem; font-style: normal; }
.leader-row > a { min-width: 0; color: var(--accent); font-size: 0.78rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.supply-note { margin: 0.65rem 0 0; }
.empty-state { margin: 0; padding: 0.5rem 0; font-size: 0.84rem; }

@media (max-width: 980px) {
  .analysis-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .analysis-strip > div { border-bottom: 1px solid var(--border); }
  .analysis-strip > div:nth-child(2n) { border-right: 0; }
  .analysis-grid .fundamental-block,
  .analysis-grid .etf-block,
  .analysis-grid .derivatives-block { grid-column: span 12; }
  .chart-card-head { flex-direction: column; }
  .valuation-legend { max-width: 100%; justify-content: flex-start; }
  .strategy-decision-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .strategy-decision-grid > div:nth-child(2) { border-right: 0; }
  .strategy-decision-grid > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
  .strategy-decision-grid > .strategy-watch-condition,
  .strategy-decision-grid > .strategy-evidence-metric { grid-column: 1 / -1; border-right: 0; }
}

@media (max-width: 640px) {
  .analysis-header .row { align-items: stretch; }
  .search-row :deep(.stock-search) { max-width: 100%; width: 100%; }
  .analysis-strip { grid-template-columns: 1fr; }
  .analysis-strip > div { border-right: 0; }
  .chart-el { min-height: 360px; }
  .trendline-strip { padding: 0.45rem 0.75rem; }
  .trendline-chip { width: 100%; justify-content: flex-start; }
  .valuation-legend { display: none; }
  .valuation-mode-caption { display: block; }
  .derivative-row { grid-template-columns: 1fr 1fr; }
  .institution-row { grid-template-columns: 1fr 1fr; }
  .chain-flow { grid-template-columns: 1fr; gap: 0.4rem; }
  .chain-arrow { transform: rotate(90deg); }
  .leader-row { grid-template-columns: 1fr auto auto; }
  .leader-row > a { grid-column: 1 / -1; }
  .position-line { grid-template-columns: 1fr; }
  .position-line > div { border-right: 0; border-bottom: 1px solid var(--border); }
  .position-line > div:last-child { border-bottom: 0; }
  .derivative-signal { justify-self: start; }
  .supply-events a { grid-template-columns: auto 1fr; }
  .supply-events a em { grid-column: 2; }
  .recent-branch-flow { grid-template-columns: 1fr; }
  .battle-sides { grid-template-columns: 1fr; }
  .branch-select-label { flex-direction: column; align-items: stretch; width: 100%; }
  .branch-select-label select { width: 100%; }
  .pattern-list { grid-template-columns: 1fr; }
  .strategy-decision-head { display: block; }
  .strategy-decision-action { margin-top: 0.55rem; text-align: left; }
  .strategy-decision-grid { grid-template-columns: 1fr; }
  .strategy-decision-grid > div { border-right: 0; border-bottom: 1px solid var(--border); }
  .strategy-decision-grid > div:last-child { border-bottom: 0; }
  .strategy-decision-grid > .strategy-watch-condition,
  .strategy-decision-grid > .strategy-evidence-metric { grid-column: auto; }
}
</style>
