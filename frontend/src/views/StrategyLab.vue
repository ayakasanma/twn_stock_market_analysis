<template>
  <div class="strategy-lab">
    <section class="card hero-card">
      <div class="hero-head">
        <div>
          <p class="eyebrow">STRATEGY RESEARCH LAB</p>
          <h2>策略實驗室</h2>
          <p class="muted">訊號於收盤後成立；一般策略隔一交易日開盤進場，右側策略只按次日 stop-limit 觸發價與追價上限成交。以成本後報酬、逐年盤勢與時間切分驗證判斷，不只看勝率。</p>
        </div>
        <button :disabled="loading" @click="load(true)">{{ loading ? "計算中…" : (isStaticApiMode ? "重新載入" : "重新計算") }}</button>
      </div>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-if="payload?.status && payload.status !== 'ready'" class="status-warning">
        策略快照尚未就緒：{{ payload.reason || payload.status }}。請勿把目前篩選名單視為已驗證勝率。
      </p>
      <div v-if="ready" class="hero-kpis">
        <div>
          <span>目前盤勢</span>
          <strong>{{ regimeLabel(payload.regime?.regime) }}</strong>
          <small>月線上方家數 {{ ratioPct(payload.regime?.breadth_above_ma20) }}</small>
        </div>
        <div>
          <span>一般右側 / 拉回候選</span>
          <strong>{{ laneCounts.right_side }} / {{ laneCounts.pullback }}</strong>
          <small>另有 {{ laneCounts.experimental }} 檔逆風試單 · {{ laneCounts.confirmation }} 檔等待確認</small>
        </div>
        <div>
          <span>最長十年技術覆蓋</span>
          <strong>{{ integer(payload.coverage?.stocks) }} 檔</strong>
          <small>{{ payload.coverage?.evaluation_first_date || payload.coverage?.first_date }} ～ {{ payload.coverage?.last_date }}</small>
        </div>
        <div>
          <span>時間切分可執行家族</span>
          <strong>{{ actionableFamilyCount }} / {{ (payload.families || []).length }}</strong>
          <small>可評估 {{ readyFamilyCount }} 家族 · {{ payload.as_of || "-" }}</small>
        </div>
      </div>
    </section>

    <template v-if="ready">
      <nav class="lab-tabs" aria-label="策略實驗室分頁">
        <button v-for="item in tabs" :key="item.id" class="secondary" :class="{ active: tab === item.id }" @click="tab = item.id">
          {{ item.label }}
        </button>
      </nav>

      <section v-if="tab === 'signals'" class="signals-panel">
        <div class="card market-diagnostic-card">
          <div class="diagnostic-head">
            <div>
              <p class="eyebrow">MARKET DIAGNOSTIC</p>
              <h3>盤面偏多難度診斷</h3>
            </div>
            <span class="regime-pill">{{ regimeLabel(marketDiagnostic.regime) }}</span>
          </div>
          <div class="diagnostic-grid">
            <div>
              <span>偏多研究觀點</span>
              <strong class="positive">{{ integer(marketDiagnostic.bullish_count) }} / {{ integer(marketDiagnostic.total) }}</strong>
              <small>{{ ratioPct(marketDiagnostic.bullish_ratio) }}，含弱偏多邊界</small>
            </div>
            <div>
              <span>站上月線廣度</span>
              <strong>{{ ratioPct(marketDiagnostic.breadth_above_ma20) }}</strong>
              <small>20 日中位報酬 {{ signedPct(marketDiagnostic.median_return_20d_pct) }}</small>
            </div>
            <div>
              <span>方向資料覆蓋</span>
              <strong>{{ ratioPct(marketDiagnostic.average_coverage_ratio) }}</strong>
              <small>相對強勢領先 {{ integer(marketDiagnostic.relative_leader_count) }} 檔</small>
            </div>
            <div>
              <span>弱方向／中性邊界</span>
              <strong>{{ integer(marketDiagnostic.weak_directional_count) }}</strong>
              <small>不把接近零分解讀成強烈多空</small>
            </div>
          </div>
          <div class="breadth-meter" aria-label="市場偏多觀點比率">
            <i :style="{ width: `${boundedRatioPct(marketDiagnostic.bullish_ratio)}%` }"></i>
          </div>
          <p class="diagnostic-note">{{ marketDiagnosticNote }}</p>
        </div>

        <div class="card radar-card">
          <div class="radar-head">
            <div>
              <p class="eyebrow">CONTROLLED ENTRY RADAR</p>
              <h3>今日交易雷達</h3>
              <p class="muted">右側單只在次一交易日觸發價至追價上限內成交；開高超過上限或未觸發就放棄。排名是條件分，不是上漲機率。</p>
            </div>
            <span class="as-of-pill">{{ payload.as_of || "-" }}</span>
          </div>

          <div class="radar-counts" aria-label="交易雷達分區數量">
            <button type="button" class="radar-count right" @click="applyLaneFilter('right_side')"><b>{{ laneCounts.right_side }}</b><span>一般右側</span></button>
            <button type="button" class="radar-count experimental" @click="applyLaneFilter('experimental')"><b>{{ laneCounts.experimental }}</b><span>逆風試單</span></button>
            <button type="button" class="radar-count pullback" @click="applyLaneFilter('pullback')"><b>{{ laneCounts.pullback }}</b><span>拉回布局</span></button>
            <button type="button" class="radar-count confirmation" @click="applyLaneFilter('confirmation')"><b>{{ laneCounts.confirmation }}</b><span>等待確認</span></button>
            <button type="button" class="radar-count risk" @click="applyLaneFilter('risk')"><b>{{ laneCounts.risk }}</b><span>風險警示</span></button>
          </div>

          <section v-if="experimentalPilotRadar.length" class="radar-lane experimental-pilot-lane" aria-labelledby="experimental-pilot-heading">
            <div class="lane-head">
              <div>
                <h4 id="experimental-pilot-heading">逆風小倉試單</h4>
                <p>固定規則時間切分已過，但目前空頭盤勢證據未達一般推薦門檻；只允許完整籌碼確認與極小部位。</p>
              </div>
              <span>{{ laneCounts.experimental }} 檔 · 非一般推薦</span>
            </div>
            <div class="pilot-card-list">
              <article v-for="item in experimentalPilotRadar" :key="`pilot-${item.stock_id}`" class="radar-item pilot-card">
                <div class="radar-item-head">
                  <div>
                    <router-link :to="`/chart?stock_id=${encodeURIComponent(item.stock_id)}&auto=1`">{{ item.stock_id }} {{ item.name || "" }}</router-link>
                    <small>{{ familyLabel(item.family) }} · 條件分 {{ integer(item.right_side?.recommendation_score) }}</small>
                  </div>
                  <span class="execution-pill pilot">逆風小倉試單</span>
                </div>
                <p class="pilot-verdict" :class="metricTone(item.right_side?.regime_evidence?.avg_return_pct)">
                  {{ pilotExpectationLabel(item) }}；排名不是上漲機率。
                </p>
                <div class="pilot-metric-grid" aria-label="目前盤勢時間切分證據">
                  <div><span>盤勢淨平均</span><strong :class="metricTone(item.right_side?.regime_evidence?.avg_return_pct)">{{ signedPct(item.right_side?.regime_evidence?.avg_return_pct) }}</strong></div>
                  <div><span>Profit Factor</span><strong>{{ profitFactor(item.right_side?.regime_evidence) }}</strong></div>
                  <div><span>勝率</span><strong>{{ pct(item.right_side?.regime_evidence?.win_rate_pct) }}</strong></div>
                  <div><span>中位報酬</span><strong :class="metricTone(item.right_side?.regime_evidence?.median_return_pct)">{{ signedPct(item.right_side?.regime_evidence?.median_return_pct) }}</strong></div>
                </div>
                <div class="pilot-plan-grid">
                  <div><span>觸發價</span><strong>{{ money(item.right_side?.trigger_price) }}</strong></div>
                  <div><span>追價上限</span><strong>{{ money(item.right_side?.chase_cap) }}</strong></div>
                  <div><span>防守價</span><strong>{{ money(item.right_side?.stop) }}</strong></div>
                  <div><span>總部位硬上限</span><strong>{{ adjustedPositionText(item) }}</strong></div>
                  <div><span>建議初始部位</span><strong>{{ starterPositionText(item) }}</strong></div>
                </div>
                <p class="pilot-cap-note">硬上限不得高於 0.50%，初始部位不得高於 0.25%；任何出場資料缺漏都會移回等待確認。</p>
              </article>
            </div>
          </section>

          <div class="radar-primary-grid">
            <section class="radar-lane right-side-lane" aria-labelledby="right-side-heading">
              <div class="lane-head">
                <div><h4 id="right-side-heading">一般右側控價候選</h4><p>目前盤勢證據與交易閘門皆通過，突破確認後才成交。</p></div>
                <span>{{ laneCounts.right_side }} 檔</span>
              </div>
              <div v-if="rightSideRadar.length" class="radar-list">
                <article v-for="item in rightSideRadar" :key="`right-${item.stock_id}`" class="radar-item">
                  <div class="radar-item-head">
                    <div>
                      <router-link :to="`/chart?stock_id=${encodeURIComponent(item.stock_id)}&auto=1`">{{ item.stock_id }} {{ item.name || "" }}</router-link>
                      <small>{{ familyLabel(item.family) }}<template v-if="item.confluence_count > 1"> · {{ item.confluence_count }} 策略共振</template></small>
                    </div>
                    <span :class="['execution-pill', rightSideTone(item)]">{{ rightSideStatusLabel(item.right_side?.status) }}</span>
                  </div>
                  <div class="radar-context-line">
                    <span :class="['bias-pill', biasTone(item.market_view)]">{{ biasLabel(item.market_view) }} {{ signedNumber(item.market_view?.score) }}</span>
                    <span>覆蓋 {{ coverageText(item.market_view) }}</span>
                    <span>條件分 {{ integer(item.right_side?.recommendation_score) }}</span>
                  </div>
                  <div class="right-plan-grid">
                    <div><span>觸發價</span><strong>{{ money(item.right_side?.trigger_price) }}</strong></div>
                    <div><span>追價上限</span><strong>{{ money(item.right_side?.chase_cap) }}</strong></div>
                    <div><span>防守價</span><strong>{{ money(item.right_side?.stop) }}</strong></div>
                    <div><span>{{ positionLimitLabel(item) }}</span><strong>{{ adjustedPositionText(item) }}</strong></div>
                  </div>
                  <div class="reason-chips positive-reasons" aria-label="右側條件通過原因">
                    <span v-for="reason in strategyPasses(item)" :key="reason">{{ reason }}</span>
                  </div>
                  <p class="right-evidence-line">固定規則時間切分：平均 {{ signedPct(item.backtest?.walk_forward_market?.avg_return_pct) }} · 中位 {{ signedPct(item.backtest?.walk_forward_market?.median_return_pct) }} · 勝率 {{ pct(item.backtest?.walk_forward_market?.win_rate_pct) }} · PF {{ profitFactor(item.backtest?.walk_forward_market) }} · n={{ integer(item.backtest?.walk_forward_market?.sample_count) }}。低勝率趨勢策略可能頻繁停損，靠少數大波段拉動期望。</p>
                  <p class="position-note">起始約占投組 {{ starterPositionText(item) }} · 盤勢×籌碼係數 {{ positionMultiplierText(item) }}；{{ positionAdjustmentNote(item) }}</p>
                </article>
              </div>
              <div v-else class="radar-empty">
                <strong>今日沒有通過全部閘門的右側控價候選</strong>
                <p>系統仍保留 {{ integer(payload.evidence_policy?.actionable_right_side_variant_count) }} 個已通過固定規則時間切分門檻的右側版本；未達觸發價、盤勢證據或籌碼條件時不會硬湊名單。</p>
              </div>
            </section>

            <section class="radar-lane pullback-lane" aria-labelledby="pullback-heading">
              <div class="lane-head">
                <div><h4 id="pullback-heading">拉回布局候選</h4><p>已有有效訊號，但只在月線或突破區回測。</p></div>
                <span>{{ laneCounts.pullback }} 檔</span>
              </div>
              <div v-if="pullbackRadar.length" class="radar-list compact-list">
                <article v-for="item in pullbackRadar" :key="`pullback-${item.stock_id}`" class="radar-item compact">
                  <div class="radar-item-head">
                    <div>
                      <router-link :to="`/chart?stock_id=${encodeURIComponent(item.stock_id)}&auto=1`">{{ item.stock_id }} {{ item.name || "" }}</router-link>
                      <small>{{ familyLabel(item.family) }}<template v-if="item.confluence_count > 1"> · {{ item.confluence_count }} 策略共振</template></small>
                    </div>
                    <span :class="['bias-pill', biasTone(item.market_view)]">{{ biasLabel(item.market_view) }}</span>
                  </div>
                  <div class="pullback-plan">
                    <div><span>等待區</span><strong>{{ range(item.entry?.range) }}</strong></div>
                    <div><span>防守</span><strong>{{ money(item.exit?.stop) }}</strong></div>
                  </div>
                  <p>方向 {{ signedNumber(item.market_view?.score) }} · 覆蓋 {{ coverageText(item.market_view) }} · 籌碼 {{ chipStatusLabel(item.chip_confirmation) }}</p>
                </article>
              </div>
              <div v-else class="radar-empty"><strong>今日沒有拉回布局價帶</strong><p>未出現合格訊號時不預先猜底。</p></div>
            </section>
          </div>

          <div class="radar-secondary-grid">
            <section>
              <div class="secondary-head"><h4>等待確認</h4><button type="button" class="text-button" @click="applyLaneFilter('confirmation')">查看 {{ laneCounts.confirmation }} 檔</button></div>
              <div v-if="confirmationRadar.length" class="secondary-list">
                <div v-for="item in confirmationRadar" :key="`confirm-${item.stock_id}`">
                  <router-link :to="`/chart?stock_id=${encodeURIComponent(item.stock_id)}&auto=1`">{{ item.stock_id }} {{ item.name || "" }}</router-link>
                  <span>{{ strategyBlockers(item)[0] || decisionLabel(item.decision) }}</span>
                </div>
              </div>
              <p v-else class="muted compact-empty">目前沒有待確認候選。</p>
            </section>
            <section>
              <div class="secondary-head"><h4>風險警示</h4><button type="button" class="text-button" @click="applyLaneFilter('risk')">查看 {{ laneCounts.risk }} 檔</button></div>
              <div v-if="riskRadar.length" class="secondary-list risk-list">
                <div v-for="item in riskRadar" :key="`risk-${item.stock_id}`">
                  <router-link :to="`/chart?stock_id=${encodeURIComponent(item.stock_id)}&auto=1`">{{ item.stock_id }} {{ item.name || "" }}</router-link>
                  <span>{{ strategyBlockers(item)[0] || "出貨／減碼條件成立" }}</span>
                </div>
              </div>
              <p v-else class="muted compact-empty">目前沒有新增風險警示。</p>
            </section>
          </div>
        </div>

        <div class="card filter-card">
          <div class="filters">
            <label>交易分區
              <select v-model="signalLaneFilter">
                <option value="">全部</option>
                <option value="right_side">一般右側控價</option>
                <option value="experimental">逆風小倉試單</option>
                <option value="pullback">拉回布局</option>
                <option value="confirmation">等待確認</option>
                <option value="risk">風險警示</option>
              </select>
            </label>
            <label>策略家族
              <select v-model="signalFamily">
                <option value="">全部</option>
                <option v-for="family in availableFamilies" :key="family" :value="family">{{ familyLabel(family) }}</option>
              </select>
            </label>
            <label>決策
              <select v-model="signalDecision">
                <option value="">全部</option>
                <option value="buy_on_confirmation">確認後買進</option>
                <option value="wait_pullback">等待回檔</option>
                <option value="wait_right_side_confirmation">等待右側價格確認</option>
                <option value="wait_chip_confirmation">等待籌碼確認</option>
                <option value="wait_backtest_evidence">時間切分證據不支持</option>
                <option value="wait_entry_open">等待隔日開盤</option>
                <option value="avoid_or_reduce">避開／減碼</option>
              </select>
            </label>
            <label>搜尋股票
              <input v-model.trim="signalQuery" placeholder="代號或名稱" />
            </label>
          </div>
          <p class="muted result-count">顯示 {{ visibleSignals.length }} / {{ filteredSignals.length }} 筆；每個價格計畫都必須搭配停損與時間切分證據。</p>
        </div>

        <div v-if="visibleSignals.length" class="signal-grid">
          <article v-for="item in visibleSignals" :key="`${item.stock_id}-${item.strategy_id}`" class="card signal-card" :class="[decisionTone(item.decision), { 'decision-pilot': item.right_side?.status === 'experimental_pilot' }]">
            <div class="signal-head">
              <div>
                <router-link :to="`/chart?stock_id=${encodeURIComponent(item.stock_id)}&auto=1`">{{ item.stock_id }} {{ item.name || "" }}</router-link>
                <p>{{ familyLabel(item.family) }} · {{ item.signal_date }}（{{ item.signal_age_bars }} 根前）</p>
              </div>
              <span class="decision-badge">{{ strategyExecutionLabel(item) }}</span>
            </div>
            <div v-if="item.market_view" class="market-view-summary" :class="item.market_view.stance">
              <div class="market-view-title">
                <strong>{{ biasLabel(item.market_view) }}</strong>
                <span>方向 {{ signedNumber(item.market_view.score) }} · {{ marketConfidenceLabel(item.market_view.confidence) }} · 覆蓋 {{ coverageText(item.market_view) }}</span>
              </div>
              <div v-if="marketViewDrivers(item.market_view).length" class="market-view-drivers" aria-label="方向主要驅動">
                <span
                  v-for="driver in marketViewDrivers(item.market_view)"
                  :key="driver.id"
                  :class="marketDriverClass(driver)"
                >
                  {{ marketDriverSummary(driver) }}
                </span>
              </div>
              <p v-if="marketThemeOpportunity(item.market_view)" class="market-theme-opportunity">
                題材機會：<strong>{{ marketThemeOpportunity(item.market_view).name }}</strong>
                · {{ marketThemeStatusLabel(marketThemeOpportunity(item.market_view).status) }}
              </p>
            </div>
            <div class="decision-line">
              <strong>{{ strategyExecutionLabel(item) }}</strong>
              <span>收盤 {{ money(item.close) }} · {{ regimeLabel(item.regime) }}</span>
            </div>
            <div v-if="strategyBlockers(item).length" class="decision-blockers">
              <span>目前卡點</span>
              <div><b v-for="reason in strategyBlockers(item)" :key="reason">{{ reason }}</b></div>
            </div>
            <div v-if="item.evidence_gate?.actionable === false" class="evidence-veto">
              <strong>時間切分執行門檻尚未通過：先把技術訊號列為研究觀察</strong>
              <small>淨期望 {{ pct(item.evidence_gate.avg_return_pct) }} · PF {{ number(item.evidence_gate.profit_factor, 2) }} · n={{ integer(item.evidence_gate.sample_count) }}</small>
            </div>
            <div v-if="item.chip_confirmation" class="chip-confirmation">
              <FactorStateBadges :items="item.chip_confirmation.factors" />
              <small>近期籌碼 {{ item.chip_confirmation.pass_count }}/{{ item.chip_confirmation.required_count }}；缺資料不算通過</small>
            </div>
            <div v-if="item.exit_alert?.triggered" class="exit-alert">
              <strong>主力與投信同步轉賣：持股應檢查減碼／出場</strong>
              <FactorStateBadges :items="item.exit_alert.factors" />
            </div>
            <div v-if="hasStrategyTradePlan(item) && item.execution_lane === 'right_side' && item.right_side" class="trade-plan right-side-inline-plan">
              <div><span>觸發價</span><strong>{{ money(item.right_side.trigger_price) }}</strong><small>次一交易日才判定</small></div>
              <div><span>追價上限</span><strong>{{ money(item.right_side.chase_cap) }}</strong><small>超過即放棄</small></div>
              <div><span>防守</span><strong>{{ money(item.right_side.stop) }}</strong><small>時間出場 {{ item.exit?.time_stop_days || "-" }} 日</small></div>
              <div><span>{{ positionLimitLabel(item) }}</span><strong>{{ adjustedPositionText(item) }}</strong><small>係數 {{ positionMultiplierText(item) }}</small></div>
            </div>
            <p v-if="hasStrategyTradePlan(item) && item.execution_lane === 'right_side'" class="position-note">{{ positionAdjustmentNote(item) }}</p>
            <div v-else-if="hasStrategyTradePlan(item)" class="trade-plan">
              <div><span>{{ item.decision === "buy_on_confirmation" ? "建議區" : "條件觀察區" }}</span><strong>{{ range(item.entry?.range) }}</strong><small>有效 {{ item.entry?.valid_bars || "-" }} 根</small></div>
              <div><span>{{ usesTimeExit(item) ? "災難停損" : "防守" }}</span><strong>{{ money(item.exit?.stop) }}</strong><small>{{ usesTimeExit(item) ? "期間不設移動停利" : `移動停利 ${pct(item.exit?.trailing_stop_pct)}` }}</small></div>
              <div><span>{{ usesTimeExit(item) ? "出場規則" : "目標" }}</span><strong>{{ usesTimeExit(item) ? `${item.exit?.time_stop_days || "-"} 日時間出場` : targets(item.exit?.targets) }}</strong><small>{{ usesTimeExit(item) ? "不設固定停利" : `時間出場 ${item.exit?.time_stop_days || "-"} 日` }}</small></div>
            </div>
            <div v-else class="watch-condition">
              <span>下一步觀察條件</span>
              <strong>{{ strategyWatchCondition(item) }}</strong>
              <small>方向觀點仍會更新；執行門檻未通過時不顯示交易價位。</small>
            </div>
            <p v-if="item.right_side?.status === 'experimental_pilot' && hasStrategyTradePlan(item)" class="pilot-inline-note">
              {{ pilotExpectationLabel(item) }}；總部位硬上限 {{ adjustedPositionText(item) }}、建議初始 {{ starterPositionText(item) }}，不可視為一般右側推薦。
            </p>
            <div v-if="!hasStrategyTradePlan(item) && item.decision === 'avoid_or_reduce'" class="avoid-note">短線出貨風險成立，不提供反向做空績效，也不應把空手報酬誤列為獲利。</div>
            <div v-else-if="!hasStrategyTradePlan(item) && item.decision === 'wait_backtest_evidence'" class="avoid-note">此訊號先保留研究紀錄；時間切分證據轉正前不顯示執行價格。</div>
            <div v-else-if="!hasStrategyTradePlan(item) && item.decision === 'wait_entry_open'" class="avoid-note">研究訊號在收盤後才成立；隔日開盤尚未知，不能用今日收盤價冒充實際進場、停損或目標。</div>
            <div v-else-if="!hasStrategyTradePlan(item)" class="avoid-note">目前保留方向與等待條件，待執行門檻通過後才顯示進場、停損或目標價。</div>
            <div class="validation-strip">
              <span>時間切分 n={{ integer(item.backtest?.walk_forward_market?.sample_count) }}</span>
              <span>{{ item.family === "distribution_warning" ? "避跌效益" : "淨平均" }} <b :class="metricTone(item.backtest?.walk_forward_market?.avg_return_pct)">{{ pct(item.backtest?.walk_forward_market?.avg_return_pct) }}</b></span>
              <span>勝率 {{ pct(item.backtest?.walk_forward_market?.win_rate_pct) }}</span>
              <span>PF {{ number(item.backtest?.walk_forward_market?.profit_factor, 2) }}</span>
              <span>個股 n={{ integer(item.backtest?.stock?.sample_count) }}</span>
            </div>
          </article>
        </div>
        <div v-else class="card"><p class="muted">目前沒有符合篩選條件的有效訊號；沒有訊號不等於建議買進。</p></div>
      </section>

      <section v-else-if="tab === 'validation'" class="validation-panel">
        <div class="card evidence-shortlist">
          <div class="table-head">
            <div>
              <h3>樣本外研究排序</h3>
              <p class="muted">僅依逐年樣本外已選版本排序，不用全期最佳績效挑策略；通過家族證據門檻也不等於可立即買進。</p>
            </div>
            <div class="evidence-controls">
              <label><input v-model="evidenceOnly" type="checkbox" /> 只看通過證據門檻</label>
              <label>排序
                <select v-model="evidenceSort">
                  <option value="stress">額外成本後淨平均</option>
                  <option value="expectancy">原成本後淨平均</option>
                  <option value="samples">樣本數</option>
                </select>
              </label>
            </div>
          </div>
          <p class="muted evidence-context">額外成本為既有完整手續費、交易稅與滑價之外，每筆往返再扣 0.20 個百分點；這只是敏感度，不是未來獲利預測。</p>
          <div v-if="researchEvidence.long.length" class="evidence-grid">
            <article v-for="row in researchEvidence.long" :key="row.family" class="evidence-row">
              <div class="evidence-row-head"><h4>{{ row.label }}</h4><span :class="['status-badge', row.actionable === true ? 'ready' : 'insufficient']">{{ row.actionable === true ? '樣本外門檻通過' : '僅供研究' }}</span></div>
              <p v-if="row.hypothesis" class="muted">{{ row.hypothesis }}</p>
              <div class="evidence-numbers">
                <span>淨平均 <b :class="metricTone(row.metrics.avgReturnPct)">{{ pct(row.metrics.avgReturnPct) }}</b></span>
                <span>壓力後 <b :class="metricTone(row.stressed?.avgReturnPct)">{{ pct(row.stressed?.avgReturnPct) }}</b></span>
                <span>樣本 <b>{{ integer(row.metrics.sampleCount) }}</b></span>
                <span>PF <b>{{ row.metrics.profitFactorLabel }}</b></span>
                <span>個股 <b>{{ integer(row.distinctStocks) }}</b></span>
                <span>正收益測試年 <b>{{ row.positiveYears == null || row.testYears == null ? '-' : `${row.positiveYears}/${row.testYears}` }}</b></span>
                <span>最差測試年 <b :class="metricTone(row.worstTestYearReturnPct)">{{ pct(row.worstTestYearReturnPct) }}</b></span>
                <span>最近測試年 <b>{{ row.latestTest?.year || '-' }} · n={{ integer(row.latestTest?.sampleCount) }}</b></span>
              </div>
            </article>
          </div>
          <p v-else class="muted">{{ evidenceOnly ? '目前沒有通過既定樣本外門檻的多方家族；可取消篩選檢視研究假說，但不應因此買進。' : '目前沒有可呈現的多方樣本外資料。' }}</p>
          <p v-if="researchEvidence.avoid.length" class="muted evidence-context">避跌家族另外檢視：{{ researchEvidence.avoid.map((row) => row.label).join('、') }}；避跌效益不是多單或放空獲利，不能混入上方排序。</p>
        </div>
        <div class="family-grid">
          <article v-for="family in payload.families || []" :key="family.family" class="card family-card">
            <div class="family-head">
              <div><p class="eyebrow">TEMPORAL VALIDATION</p><h3>{{ familyLabel(family.family) }}</h3></div>
              <span :class="['status-badge', familyGateTone(family)]">{{ familyGateStatusLabel(family) }}</span>
            </div>
            <div class="family-metrics">
              <div><span>樣本</span><b>{{ integer(family.metrics?.sample_count) }}</b></div>
              <div><span>{{ family.direction === "avoid" ? "避跌效益" : "淨平均" }}</span><b :class="metricTone(family.metrics?.avg_return_pct)">{{ pct(family.metrics?.avg_return_pct) }}</b></div>
              <div><span>勝率</span><b>{{ pct(family.metrics?.win_rate_pct) }}</b></div>
              <div><span>95% 區間</span><b>{{ interval(family.metrics?.win_rate_ci95) }}</b></div>
              <div><span>PF</span><b>{{ profitFactor(family.metrics) }}</b></div>
              <div><span>最大回落</span><b class="negative">{{ pct(family.metrics?.max_drawdown_pct) }}</b></div>
            </div>
            <p v-if="!familyEvidenceActionable(family)" class="evidence-veto compact">時間切分淨期望或 PF 尚未過門檻，本家族目前先列研究觀察，不產生買進／技術減碼價位。</p>
            <p class="muted">逐年擴張訓練，只用過去資料選版本，再測下一曆年；不使用測試年調參。</p>
          </article>
        </div>

        <div class="card table-card">
          <div class="table-head"><div><h3>基線 vs 預先定義條件／出場版本</h3><p class="muted">全期結果用於診斷；購買判斷應優先看上方時間切分結果。</p></div></div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>策略</th><th>版本</th><th>持有</th><th>樣本</th><th>淨平均／避跌效益</th><th>勝率（95%）</th><th>PF</th><th>最大回落</th><th>近12月</th><th>穩定度</th></tr></thead>
              <tbody>
                <tr v-for="item in payload.variants || []" :key="item.id">
                  <td><strong>{{ item.label }}</strong><small>{{ familyLabel(item.family) }}</small></td>
                  <td><span :class="['variant-badge', item.optimized && 'optimized']">{{ variantKindLabel(item) }}</span><small>{{ exitPolicyLabel(item.exit_policy) }}</small></td>
                  <td>{{ item.primary_horizon_days }} 日<small v-if="item.exit_policy === 'time_or_emergency_stop'">災難停損 {{ pct(item.emergency_stop_pct) }}</small><small v-else-if="item.exit_policy === 'avoidance_horizon'">固定觀察期，不模擬放空</small></td>
                  <td>{{ integer(item.metrics?.sample_count) }}</td>
                  <td :class="metricTone(item.metrics?.avg_return_pct)">{{ pct(item.metrics?.avg_return_pct) }}</td>
                  <td>{{ pct(item.metrics?.win_rate_pct) }} <small>{{ interval(item.metrics?.win_rate_ci95) }}</small></td>
                  <td>{{ number(item.metrics?.profit_factor, 2) }}</td>
                  <td class="negative">{{ pct(item.metrics?.max_drawdown_pct) }}</td>
                  <td :class="metricTone(item.recent_12m?.avg_return_pct)">{{ pct(item.recent_12m?.avg_return_pct) }} <small>n={{ integer(item.recent_12m?.sample_count) }}</small></td>
                  <td>{{ item.metrics?.stability_grade || "-" }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </section>

      <section v-else-if="tab === 'breakdowns'" class="breakdown-panel">
        <div class="card breakdown-picker">
          <label>檢視策略
            <select v-model="selectedVariantId">
              <option v-for="item in payload.variants || []" :key="item.id" :value="item.id">{{ item.label }}（{{ variantKindLabel(item) }}）</option>
            </select>
          </label>
          <p class="muted">同一策略在不同年份與盤勢可能反轉；避免只用全期平均掩蓋景氣循環。</p>
        </div>
        <div v-if="selectedVariant" class="breakdown-grid">
          <div class="card table-card">
            <h3>逐年結果</h3>
            <div class="table-wrap"><table><thead><tr><th>年度</th><th>樣本</th><th>{{ selectedVariant.direction === "avoid" ? "避跌效益" : "淨平均" }}</th><th>勝率</th><th>PF</th><th>最大回落</th></tr></thead><tbody><tr v-for="row in selectedVariant.by_year || []" :key="row.year"><td>{{ row.year }}</td><td>{{ integer(row.sample_count) }}</td><td :class="metricTone(row.avg_return_pct)">{{ pct(row.avg_return_pct) }}</td><td>{{ pct(row.win_rate_pct) }}</td><td>{{ number(row.profit_factor, 2) }}</td><td class="negative">{{ pct(row.max_drawdown_pct) }}</td></tr></tbody></table></div>
          </div>
          <div class="card table-card">
            <h3>盤勢分解</h3>
            <div class="table-wrap"><table><thead><tr><th>盤勢</th><th>樣本</th><th>{{ selectedVariant.direction === "avoid" ? "避跌效益" : "淨平均" }}</th><th>勝率</th><th>PF</th><th>最大回落</th></tr></thead><tbody><tr v-for="row in selectedVariant.by_regime || []" :key="row.regime"><td>{{ regimeLabel(row.regime) }}</td><td>{{ integer(row.sample_count) }}</td><td :class="metricTone(row.avg_return_pct)">{{ pct(row.avg_return_pct) }}</td><td>{{ pct(row.win_rate_pct) }}</td><td>{{ number(row.profit_factor, 2) }}</td><td class="negative">{{ pct(row.max_drawdown_pct) }}</td></tr></tbody></table></div>
          </div>
        </div>
        <div v-if="selectedVariant" class="card horizon-card">
          <h3>持有期敏感度</h3>
          <div class="horizon-grid"><div v-for="(metrics, horizon) in selectedVariant.horizons || {}" :key="horizon"><span>{{ horizon }}</span><strong :class="metricTone(metrics.avg_return_pct)">{{ pct(metrics.avg_return_pct) }}</strong><small>勝率 {{ pct(metrics.win_rate_pct) }} · n={{ integer(metrics.sample_count) }}</small></div></div>
        </div>
      </section>

      <section v-else class="method-panel">
        <div class="card cost-card">
          <h3>回測執行與成本</h3>
          <div class="method-grid">
            <div><span>訊號時間</span><strong>第 t 日收盤後</strong><small>不使用尚未完成的當日資料</small></div>
            <div><span>一般進場</span><strong>下一交易日開盤</strong><small>避免同日收盤偷看未來</small></div>
            <div><span>右側進場</span><strong>次日 stop-limit</strong><small>只在 trigger–cap 價帶成交；超價或未觸發即放棄</small></div>
            <div><span>明確來回成本</span><strong>{{ pct(payload.methodology?.costs?.round_trip_explicit_cost_pct) }}</strong><small>另含每邊 {{ number(payload.methodology?.costs?.slippage_bps_per_side, 1) }} bps 滑價</small></div>
            <div><span>同根停損/停利</span><strong>先計停損</strong><small>採保守成交順序</small></div>
          </div>
        </div>
        <div class="card cost-card">
          <h3>資料覆蓋</h3>
          <div class="method-grid coverage-grid">
            <div><span>回測股票數</span><strong>{{ integer(payload.coverage?.stocks) }}</strong><small>最長 {{ integer(payload.coverage?.evaluation_years) }} 年 · K 線 {{ integer(payload.coverage?.kline_rows) }} 筆</small></div>
            <div><span>五年基線（1,280 根）</span><strong>{{ integer(payload.coverage?.stocks_with_1280_bars ?? payload.coverage?.stocks_with_1200_bars) }}</strong><small>未滿基線／新股 {{ integer(payload.coverage?.underfilled_or_recent_listings) }} · 十年級 2,400 根 {{ integer(payload.coverage?.stocks_with_2400_bars) }}</small></div>
            <div><span>分點 {{ payload.coverage?.branch?.target_trading_days || 60 }} 日達標</span><strong>{{ integer(payload.coverage?.branch?.stocks_with_target_days ?? payload.coverage?.branch?.stocks_with_60_days) }} 檔</strong><small>個股中位 {{ number(payload.coverage?.branch?.median_stock_days, 1) }} 日 · 最新 {{ payload.coverage?.branch?.last_date || "-" }}</small></div>
            <div><span>法人近期覆蓋</span><strong>{{ integer(payload.coverage?.institutional?.trading_days) }} 日</strong><small>{{ integer(payload.coverage?.institutional?.stocks) }} 檔 · {{ payload.coverage?.institutional?.last_date || "-" }}</small></div>
          </div>
        </div>
        <div class="card">
          <h3>資料邊界與不可忽略限制</h3>
          <ul class="limitation-list"><li v-for="item in payload.limitations || []" :key="item">{{ item }}</li></ul>
          <p class="branch-note">{{ payload.coverage?.branch_note }}</p>
        </div>
        <div class="card">
          <h3>公開方法來源</h3>
          <p class="muted">僅獨立實作公開概念，未複製付費資料、原文內容或宣稱作者授權；網站數字均由本專案資料重算。</p>
          <div class="source-list"><a v-for="(source, index) in payload.sources || []" :key="`${source.url}-${index}`" :href="source.url" target="_blank" rel="noreferrer">{{ sourceRole(source.role) }}</a></div>
        </div>
      </section>
    </template>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import { cachedFetch, fetchJson, isStaticApiMode } from "../stores/apiCache";
import FactorStateBadges from "../components/FactorStateBadges.vue";
import {
  biasLabel,
  biasTone,
  blockerLabels as strategyBlockers,
  buildStrategyLanes,
  chaseLabel,
  coveragePercent,
  decisionLabel,
  hasExecutablePlan as hasStrategyTradePlan,
  marketDiagnosticText,
  marketDiagnostics,
  passedCriterionLabels as strategyPasses,
  positionPlan,
  rightSideStatusLabel,
  signalLane as classifySignalLane,
  sortSignals,
} from "../models/strategyLabModel";
import { buildStrategyEvidence, strategyFamilyLabel } from "../models/strategyEvidenceModel.js";

const route = useRoute();
const loading = ref(false);
const error = ref("");
const payload = ref(null);
const tab = ref("signals");
const signalLaneFilter = ref("");
const signalFamily = ref("");
const signalDecision = ref("");
const signalQuery = ref("");
const selectedVariantId = ref("");
const evidenceOnly = ref(true);
const evidenceSort = ref("stress");

const tabs = [
  { id: "signals", label: "今日決策" },
  { id: "validation", label: "時間切分驗證" },
  { id: "breakdowns", label: "逐年／盤勢" },
  { id: "method", label: "方法與限制" },
];

const familyNames = {
  breakout: "量價突破",
  boll_squeeze: "布林收斂突破",
  ma20_pullback: "月線回檔",
  floor_reversal: "地板反轉",
  distribution_warning: "出貨警示",
  persistent_momentum: "報酬持續性動能",
  signed_volume_continuation: "Signed-volume 量價延續",
  trend_filtered_reversion: "上升趨勢短線超跌",
  annual_high_proximity: "年度高點附近趨勢",
};

const ready = computed(() => payload.value?.status === "ready");
const availableFamilies = computed(() => [...new Set((payload.value?.variants || []).map((item) => item.family))]);
const readyFamilyCount = computed(() => (payload.value?.families || []).filter((item) => item.status === "ready").length);
const actionableFamilyCount = computed(() => Number(payload.value?.evidence_policy?.actionable_family_count || 0));
const strategyLanes = computed(() => buildStrategyLanes(payload.value || {}));
const laneCounts = computed(() => strategyLanes.value.counts);
const marketDiagnostic = computed(() => marketDiagnostics(payload.value || {}));
const marketDiagnosticNote = computed(() => marketDiagnosticText(marketDiagnostic.value));
const rightSideRadar = computed(() => strategyLanes.value.right_side.slice(0, 5));
const experimentalPilotRadar = computed(() => strategyLanes.value.experimental.slice(0, 5));
const pullbackRadar = computed(() => strategyLanes.value.pullback.slice(0, 5));
const confirmationRadar = computed(() => strategyLanes.value.confirmation.slice(0, 4));
const riskRadar = computed(() => strategyLanes.value.risk.slice(0, 4));
const researchEvidence = computed(() => buildStrategyEvidence(payload.value, { evidenceOnly: evidenceOnly.value, sortBy: evidenceSort.value }));
const filteredSignals = computed(() => {
  const query = signalQuery.value.toUpperCase();
  const matches = (payload.value?.current_signals || []).filter((item) => {
    if (signalLaneFilter.value && classifySignalLane(item) !== signalLaneFilter.value) return false;
    if (signalFamily.value && item.family !== signalFamily.value) return false;
    if (signalDecision.value && item.decision !== signalDecision.value) return false;
    if (query && !`${item.stock_id} ${item.name || ""}`.toUpperCase().includes(query)) return false;
    return true;
  });
  return sortSignals(matches);
});
const visibleSignals = computed(() => filteredSignals.value.slice(0, 100));
const selectedVariant = computed(() =>
  (payload.value?.variants || []).find((item) => item.id === selectedVariantId.value) || null
);

function finite(value) {
  const n = Number(value);
  return value != null && Number.isFinite(n) ? n : null;
}
function pct(value) { const n = finite(value); return n == null ? "-" : `${n.toFixed(2)}%`; }
function signedPct(value) { const n = finite(value); return n == null ? "-" : `${n > 0 ? "+" : ""}${n.toFixed(2)}%`; }
function ratioPct(value) { const n = finite(value); return n == null ? "-" : `${(n * 100).toFixed(1)}%`; }
function number(value, digits = 2) { const n = finite(value); return n == null ? "-" : n.toFixed(digits); }
function signedNumber(value) { const n = finite(value); return n == null ? "-" : `${n > 0 ? "+" : ""}${n.toFixed(0)}`; }
function integer(value) { const n = finite(value); return n == null ? "-" : Math.round(n).toLocaleString(); }
function money(value) { const n = finite(value); return n == null ? "-" : n.toLocaleString("zh-TW", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
function range(values) { return Array.isArray(values) && values.length === 2 ? `${money(values[0])}–${money(values[1])}` : "等待條件"; }
function targets(values) { return Array.isArray(values) && values.length ? values.map(money).join(" / ") : "-"; }
function interval(values) { return Array.isArray(values) && values.length === 2 && values.every((v) => finite(v) != null) ? `${Number(values[0]).toFixed(1)}–${Number(values[1]).toFixed(1)}%` : "-"; }
function metricTone(value) { const n = finite(value); return n == null ? "muted" : n > 0 ? "positive" : n < 0 ? "negative" : ""; }
function boundedRatioPct(value) { const n = finite(value); return n == null ? 0 : Math.max(0, Math.min(100, n * 100)); }
function coverageText(view) { const value = coveragePercent(view); return value == null ? "待補" : `${value.toFixed(0)}%`; }
function rightSideTone(item) { return item?.right_side?.status === "actionable" ? "positive" : item?.right_side?.status === "conditional" ? "conditional" : "warn"; }
function adjustedPositionText(item) { const value = positionPlan(item).adjusted_max_pct; return value == null ? "依風險預算" : `約 ${value.toFixed(value < 1 ? 2 : 1)}%`; }
function starterPositionText(item) { const value = positionPlan(item).initial_pct; return value == null ? "依風險預算" : `${value.toFixed(value < 1 ? 2 : 1)}%`; }
function positionMultiplierText(item) { const value = positionPlan(item).multiplier_pct; return value == null ? "待補" : `${value.toFixed(0)}%`; }
function positionLimitLabel(item) { return positionPlan(item).is_integrated ? "最終部位硬上限" : "策略基礎上限"; }
function positionAdjustmentNote(item) {
  const plan = positionPlan(item);
  if (plan.is_integrated) {
    return plan.valuation_multiplier_pct == null
      ? "已納入個股風險折減，不是滿倉指示。"
      : `已納入估值風險係數 ${plan.valuation_multiplier_pct.toFixed(0)}%，不是滿倉指示。`;
  }
  return "這是策略基礎部位；點入個股頁後會再依估值與個股風險折減，個股頁數字才是最終硬上限。";
}
function pilotExpectationLabel(item) {
  const value = finite(item?.right_side?.regime_evidence?.avg_return_pct);
  if (value == null) return "目前盤勢證據缺失，不得視為一般推薦";
  if (value <= 0) return `目前盤勢為負期望（淨平均 ${signedPct(value)}），不是一般推薦`;
  return "目前盤勢的 Profit Factor 或其他門檻未通過，不是一般推薦";
}
function chipStatusLabel(chip) { return ({ pass: "完整通過", conditional_pass: "小倉通過", fail: `通過 ${chip?.pass_count || 0}/${chip?.required_count || 3}`, insufficient: "資料待補" })[chip?.status] || "待確認"; }
function familyLabel(value) { return familyNames[value] || strategyFamilyLabel(value); }
function regimeLabel(value) {
  return ({ bull_normal_vol: "多頭／常態波動", bull_high_vol: "多頭／高波動", range_normal_vol: "區間／常態波動", range_high_vol: "區間／高波動", bear_normal_vol: "空頭／常態波動", bear_high_vol: "空頭／高波動" })[value] || value || "未知";
}
function strategyExecutionLabel(item) {
  if (item?.right_side?.status === "experimental_pilot" && hasStrategyTradePlan(item)) return "逆風小倉試單（非一般推薦）";
  return hasStrategyTradePlan(item) ? chaseLabel(item.chase) : "方向保留，等待執行條件";
}
function marketConfidenceLabel(value) { return ({ high: "高信心", medium: "中等信心", low: "低信心" })[value] || "信心待補"; }
function marketViewDrivers(view) {
  return (view?.drivers || [])
    .filter((driver) => !["theme_opportunity", "data_quality"].includes(String(driver?.id || "")) && driver?.score != null && Number.isFinite(Number(driver.score)))
    .sort((left, right) => marketDriverImpact(right) - marketDriverImpact(left))
    .slice(0, 3);
}
function marketDriverImpact(driver) {
  const weight = driver?.weight != null && Number.isFinite(Number(driver.weight)) ? Number(driver.weight) : 1;
  return Math.abs(Number(driver.score) * weight);
}
function marketDriverLabel(value) {
  return ({ trend: "趨勢", cross_section_relative_strength: "市場相對強弱", signed_volume: "量價延續", industry_relative_strength: "產業相對強弱", chip: "籌碼", valuation: "估值" })[value] || value || "方向因子";
}
function marketDriverSummary(driver) {
  const score = Number(driver?.score);
  const direction = score > 0 ? "偏多" : score < 0 ? "偏空" : "中性";
  return `${marketDriverLabel(driver?.id)} ${direction} ${score > 0 ? "+" : ""}${score.toFixed(0)}`;
}
function marketDriverClass(driver) {
  const score = Number(driver?.score);
  return score > 0 ? "bullish" : score < 0 ? "bearish" : "neutral";
}
function marketThemeOpportunity(view) {
  const driver = (view?.drivers || []).find((item) => item?.id === "theme_opportunity");
  if (!driver || Number(driver.weight || 0) <= 0 || String(driver.note || "").includes("suppressed")) return null;
  const themes = Array.isArray(driver?.themes) ? [...driver.themes] : [];
  return themes.sort((left, right) => Number(right?.score || 0) - Number(left?.score || 0))[0] || null;
}
function usesTimeExit(item) { return item?.exit?.policy === "time_or_emergency_stop"; }
function exitPolicyLabel(value) {
  return ({ time_or_emergency_stop: "時間出場＋災難停損", avoidance_horizon: "固定觀察期／避跌效益", bracket_trailing: "停損／停利＋移動停利" })[value] || "出場規則未標示";
}
function variantKindLabel(item) {
  if (item?.entry_policy === "next_session_stop_limit") return "右側控價驗證";
  if (item?.exit_policy === "time_or_emergency_stop") return "出場研究";
  if (item?.exit_policy === "avoidance_horizon") return item?.optimized ? "條件優化" : "避跌基線";
  return item?.optimized ? "條件優化" : "基線";
}
function marketThemeStatusLabel(value) {
  return ({ confirmed_product_exposure: "已確認產品曝險", company_disclosed: "公司已揭露", qualification_and_ramp_watch: "驗證／放量觀察", market_narrative_watch: "市場題材觀察" })[value] || "題材觀察";
}
function strategyWatchCondition(item) {
  const trigger = String(item?.entry?.trigger || "").trim();
  if (trigger) return trigger;
  return ({
    wait_right_side_confirmation: "等待價格進入右側觸發帶，且盤勢、相對強弱與量能條件同時通過。",
    wait_chip_confirmation: "等待近期分點買超與集保集中條件同時確認。",
    wait_backtest_evidence: "等待同策略的時間切分淨期望與獲利因子通過執行門檻。",
    wait_entry_open: "收盤後訊號已成立，等待隔日實際開盤價，再評估風險；今日沒有可執行價位。",
    avoid_or_reduce: "等待出貨警示解除，再重新檢查趨勢與籌碼。",
    wait_for_signal: "等待所選策略的價格與成交量條件成立。",
  })[item?.decision] || "等待下一個可驗證的策略條件成立。";
}
function decisionTone(value) { return ({ buy_on_confirmation: "decision-buy", wait_pullback: "decision-wait", wait_right_side_confirmation: "decision-wait", wait_chip_confirmation: "decision-wait", wait_backtest_evidence: "decision-wait", wait_entry_open: "decision-wait", avoid_or_reduce: "decision-avoid" })[value] || ""; }
function familyEvidenceActionable(family) {
  const gate = payload.value?.evidence_policy?.family_gates?.[family?.family];
  return gate?.actionable === true;
}
function familyGateTone(family) { return familyEvidenceActionable(family) ? "ready" : family?.status === "ready" ? "research-only" : "insufficient"; }
function familyGateStatusLabel(family) { return familyEvidenceActionable(family) ? "可執行" : family?.status === "ready" ? "研究可用／未過執行門檻" : "樣本不足"; }
function profitFactor(metrics) {
  const pf = finite(metrics?.profit_factor);
  if (pf != null) return pf.toFixed(2);
  return finite(metrics?.win_rate_pct) >= 100 && Number(metrics?.sample_count || 0) > 0 ? "∞（無虧損）" : "-";
}
function metricStatus(value) { return value === "ready" ? "樣本可用" : "樣本不足"; }
function sourceRole(value) { return ({ pocket: "基礎籌碼條件", main_trust: "主力＋投信", branch: "關鍵分點", system: "多訊號／進出場", bollinger: "布林策略", floor: "地板股", regime: "盤勢方法", persistent_momentum_research: "台股報酬持續性研究", signed_volume_research: "台股方向成交量研究", finlab_momentum: "FinLab 台股動能公開研究", finlab_exit_timing: "FinLab 公開出場研究", short_term_reversal_research: "短期反轉原始研究", liquidity_reversal_research: "流動性與短期反轉研究", annual_high_research: "年度高點錨定研究", commission: "官方手續費依據", transaction_tax: "官方證交稅依據", backtest_overfitting: "回測過度擬合研究", anomaly_trading_costs: "交易成本與異象研究" })[value] || value || "方法來源"; }

function applyLaneFilter(value) {
  signalLaneFilter.value = value;
}

async function load(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const url = !isStaticApiMode && force ? "/api/market/strategy-lab?force=true" : "/api/market/strategy-lab";
    payload.value = await cachedFetch("/api/market/strategy-lab", () => fetchJson(url), { force });
    const requestedFamily = String(route.query.family || "");
    if (requestedFamily && availableFamilies.value.includes(requestedFamily)) {
      signalFamily.value = requestedFamily;
      tab.value = "validation";
    }
    if (!selectedVariantId.value && payload.value?.variants?.length) {
      selectedVariantId.value = (payload.value.variants.find((item) => item.optimized) || payload.value.variants[0]).id;
    }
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
.strategy-lab { display: flex; flex-direction: column; gap: 1rem; }
.strategy-lab .card { margin-bottom: 0; }
.hero-card { background: linear-gradient(145deg, #fff, #f2f7f8); border-top: 4px solid #175c73; }
.hero-head { display: flex; justify-content: space-between; gap: 1rem; align-items: flex-start; }
.hero-head h2 { margin-bottom: 0.35rem; font-size: 1.45rem; }
.hero-head p.muted { max-width: 780px; margin: 0; line-height: 1.55; }
.eyebrow { margin: 0 0 0.15rem; color: #175c73; font-size: 0.68rem; font-weight: 800; letter-spacing: .06em; }
.hero-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: 1rem; border: 1px solid var(--border); border-radius: 12px; overflow: hidden; background: rgba(255,255,255,.76); }
.hero-kpis > div { padding: .85rem; min-width: 0; border-right: 1px solid var(--border); }
.hero-kpis > div:last-child { border-right: 0; }
.hero-kpis span, .hero-kpis small { display: block; color: var(--muted); font-size: .7rem; }
.hero-kpis strong { display: block; margin: .2rem 0; font-size: 1.05rem; overflow-wrap: anywhere; }
.status-warning, .branch-note, .avoid-note { padding: .6rem .7rem; border-radius: 8px; background: var(--warn-weak); color: var(--warn); font-size: .8rem; line-height: 1.5; }
.evidence-veto { display: grid; gap: .2rem; padding: .65rem .75rem; border-radius: 8px; background: var(--negative-weak); color: var(--negative); font-size: .78rem; line-height: 1.45; }
.evidence-veto.compact { margin: .7rem 0 0; }
.lab-tabs { display: flex; gap: .45rem; overflow-x: auto; padding-bottom: .1rem; }
.lab-tabs button { white-space: nowrap; }
.lab-tabs button.active { background: #175c73; color: #fff; }
.filter-card { padding: .85rem 1rem; }
.filters { display: flex; gap: .75rem; align-items: end; flex-wrap: wrap; }
.filters label, .breakdown-picker label { display: flex; flex-direction: column; gap: .25rem; color: var(--muted); font-size: .75rem; }
.filters input { min-width: 190px; }
.result-count { margin: .65rem 0 0; font-size: .76rem; }
.market-diagnostic-card { border-left: 4px solid #175c73; }
.diagnostic-head, .radar-head, .lane-head, .secondary-head { display: flex; justify-content: space-between; gap: 1rem; align-items: flex-start; }
.diagnostic-head h3, .radar-head h3, .lane-head h4, .secondary-head h4 { margin: 0; }
.diagnostic-head h3, .radar-head h3 { font-size: 1.08rem; }
.regime-pill, .as-of-pill, .execution-pill, .bias-pill { display: inline-flex; align-items: center; flex: 0 0 auto; padding: .2rem .52rem; border-radius: 999px; background: var(--panel-2); color: var(--text-2); font-size: .68rem; font-weight: 750; white-space: nowrap; }
.diagnostic-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: .85rem; overflow: hidden; border: 1px solid var(--border); border-radius: 10px; }
.diagnostic-grid > div { min-width: 0; padding: .72rem; border-right: 1px solid var(--border); }
.diagnostic-grid > div:last-child { border-right: 0; }
.diagnostic-grid span, .diagnostic-grid small { display: block; color: var(--muted); font-size: .66rem; line-height: 1.4; }
.diagnostic-grid strong { display: block; margin: .18rem 0; font-size: .9rem; overflow-wrap: anywhere; }
.breadth-meter { height: 5px; margin-top: .7rem; overflow: hidden; border-radius: 999px; background: var(--panel-2); }
.breadth-meter i { display: block; height: 100%; border-radius: inherit; background: var(--positive); transition: width .2s ease; }
.diagnostic-note { margin: .6rem 0 0; color: var(--text-2); font-size: .74rem; line-height: 1.5; }
.radar-card { overflow: hidden; }
.radar-head > div { min-width: 0; }
.radar-head p.muted { max-width: 800px; margin: .25rem 0 0; font-size: .74rem; line-height: 1.5; }
.radar-counts { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: .5rem; margin-top: .85rem; }
.radar-count { display: flex; justify-content: space-between; align-items: center; min-width: 0; padding: .55rem .65rem; border: 1px solid var(--border); border-radius: 10px; background: var(--panel); color: var(--text-2); box-shadow: none; }
.radar-count:hover { background: var(--panel-2); }
.radar-count b { font-size: 1rem; }
.radar-count span { overflow: hidden; font-size: .7rem; font-weight: 700; text-overflow: ellipsis; white-space: nowrap; }
.radar-count.right b { color: var(--positive); }
.radar-count.experimental b, .radar-count.pullback b, .radar-count.confirmation b { color: var(--warn); }
.radar-count.risk b { color: var(--negative); }
.radar-primary-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .8rem; margin-top: .8rem; }
.radar-lane { min-width: 0; overflow: hidden; border: 1px solid var(--border); border-radius: 12px; background: var(--panel); }
.right-side-lane { border-top: 3px solid var(--positive); }
.experimental-pilot-lane { margin-top: .8rem; border-top: 4px solid var(--warn); background: linear-gradient(145deg, var(--warn-weak), var(--panel)); }
.pullback-lane { border-top: 3px solid var(--warn); }
.lane-head { padding: .7rem .75rem; border-bottom: 1px solid var(--border); background: rgba(255,255,255,.65); }
.lane-head > div { min-width: 0; }
.lane-head h4, .secondary-head h4 { font-size: .86rem; }
.lane-head p { margin: .12rem 0 0; color: var(--muted); font-size: .7rem; line-height: 1.45; }
.lane-head > span { color: var(--muted); font-size: .68rem; white-space: nowrap; }
.radar-list { display: grid; gap: 1px; background: var(--border); }
.radar-item { min-width: 0; padding: .72rem; background: var(--card); }
.radar-item-head { display: flex; justify-content: space-between; gap: .65rem; align-items: flex-start; }
.radar-item-head > div { min-width: 0; }
.radar-item-head a, .secondary-list a { color: var(--accent); font-size: .86rem; font-weight: 800; text-decoration: none; }
.radar-item-head small { display: block; margin-top: .1rem; color: var(--muted); font-size: .7rem; overflow-wrap: anywhere; }
.execution-pill.positive { background: var(--positive-weak); color: var(--positive); }
.execution-pill.conditional { background: var(--warn-weak); color: var(--warn); }
.execution-pill.warn { background: var(--warn-weak); color: var(--warn); }
.execution-pill.pilot { background: var(--warn); color: #fff; }
.pilot-card-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 1px; background: var(--border); }
.pilot-card-list:has(.pilot-card:only-child) { grid-template-columns: minmax(0, 1fr); }
.pilot-card { border-left: 3px solid var(--warn); }
.pilot-verdict { margin: .55rem 0 0; padding: .45rem .55rem; border-radius: 8px; background: var(--warn-weak); color: var(--warn); font-size: .68rem; font-weight: 800; line-height: 1.5; }
.pilot-metric-grid, .pilot-plan-grid { display: grid; margin-top: .55rem; overflow: hidden; border: 1px solid var(--border); border-radius: 8px; }
.pilot-metric-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.pilot-plan-grid { grid-template-columns: repeat(5, minmax(0, 1fr)); }
.pilot-metric-grid > div, .pilot-plan-grid > div { min-width: 0; padding: .48rem; border-right: 1px solid var(--border); background: var(--card); }
.pilot-metric-grid > div:last-child, .pilot-plan-grid > div:last-child { border-right: 0; }
.pilot-metric-grid span, .pilot-plan-grid span { display: block; color: var(--muted); font-size: .72rem; }
.pilot-metric-grid strong, .pilot-plan-grid strong { display: block; margin-top: .12rem; font-size: .76rem; overflow-wrap: anywhere; }
.pilot-cap-note, .pilot-inline-note { margin: .45rem 0 0; color: var(--warn); font-size: .72rem; font-weight: 700; line-height: 1.55; }
.pilot-warning { display: grid; gap: .18rem; margin-top: .5rem; padding: .48rem .55rem; border: 1px solid color-mix(in srgb, var(--warn) 35%, transparent); border-radius: 8px; background: var(--warn-weak); }
.pilot-warning strong { color: var(--warn); font-size: .7rem; }
.pilot-warning span, .right-evidence-line { color: var(--text-2); font-size: .65rem; line-height: 1.5; }
.right-evidence-line { margin: .45rem 0 0; }
.radar-context-line { display: flex; align-items: center; flex-wrap: wrap; gap: .28rem .5rem; margin-top: .55rem; color: var(--muted); font-size: .64rem; }
.bias-pill { padding: .14rem .4rem; font-size: .62rem; }
.bias-pill.bullish { background: var(--positive-weak); color: var(--positive); }
.bias-pill.bearish { background: var(--negative-weak); color: var(--negative); }
.bias-pill.neutral { background: var(--panel-2); color: var(--text-2); }
.right-plan-grid, .pullback-plan { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-top: .55rem; overflow: hidden; border: 1px solid var(--border); border-radius: 8px; }
.right-plan-grid > div, .pullback-plan > div { min-width: 0; padding: .48rem; border-right: 1px solid var(--border); }
.right-plan-grid > div:last-child, .pullback-plan > div:last-child { border-right: 0; }
.right-plan-grid span, .pullback-plan span { display: block; color: var(--muted); font-size: .69rem; }
.right-plan-grid strong, .pullback-plan strong { display: block; margin-top: .12rem; font-size: .72rem; overflow-wrap: anywhere; }
.reason-chips { display: flex; flex-wrap: wrap; gap: .25rem; margin-top: .5rem; }
.reason-chips span { padding: .14rem .35rem; border-radius: 999px; background: var(--panel); color: var(--text-2); font-size: .68rem; font-weight: 700; }
.reason-chips.positive-reasons span { background: var(--positive-weak); color: var(--positive); }
.position-note, .radar-item.compact > p { margin: .42rem 0 0; color: var(--muted); font-size: .65rem; line-height: 1.45; }
.pullback-plan { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.radar-empty { padding: 1rem .75rem; background: var(--card); text-align: center; }
.radar-empty strong { font-size: .78rem; }
.radar-empty p { margin: .3rem auto 0; max-width: 440px; color: var(--muted); font-size: .65rem; line-height: 1.5; }
.radar-secondary-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .8rem; margin-top: .8rem; }
.radar-secondary-grid > section { min-width: 0; padding: .7rem .75rem; border: 1px solid var(--border); border-radius: 10px; }
.text-button { padding: 0; background: transparent; color: var(--accent); border-radius: 0; box-shadow: none; font-size: .64rem; font-weight: 700; }
.text-button:hover { background: transparent; text-decoration: underline; }
.secondary-list { display: grid; gap: .3rem; margin-top: .45rem; }
.secondary-list > div { display: grid; grid-template-columns: minmax(90px, auto) minmax(0, 1fr); gap: .45rem; align-items: baseline; }
.secondary-list a { font-size: .69rem; }
.secondary-list span { overflow: hidden; color: var(--muted); font-size: .62rem; text-align: right; text-overflow: ellipsis; white-space: nowrap; }
.risk-list span { color: var(--negative); }
.compact-empty { margin: .45rem 0 0; font-size: .65rem; }
.decision-blockers { display: grid; gap: .3rem; margin: -.2rem 0 .7rem; padding: .5rem .6rem; border-radius: 8px; background: var(--warn-weak); }
.decision-blockers > span { color: var(--warn); font-size: .64rem; font-weight: 800; }
.decision-blockers > div { display: flex; flex-wrap: wrap; gap: .25rem; }
.decision-blockers b { padding: .14rem .35rem; border-radius: 999px; background: rgba(255,255,255,.72); color: var(--text-2); font-size: .6rem; font-weight: 700; }
.signal-grid, .family-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1rem; margin-top: 1rem; }
.signal-card { border-top: 4px solid var(--border-strong); }
.signal-card.decision-buy { border-top-color: var(--positive); }
.signal-card.decision-pilot { border-top-color: var(--warn); }
.signal-card.decision-pilot .decision-badge { background: var(--warn-weak); color: var(--warn); }
.signal-card.decision-wait { border-top-color: var(--warn); }
.signal-card.decision-avoid { border-top-color: var(--negative); }
.signal-head, .family-head, .table-head { display: flex; justify-content: space-between; gap: .75rem; align-items: flex-start; }
.signal-head a { color: var(--accent); font-size: 1rem; font-weight: 800; text-decoration: none; }
.signal-head p { margin: .15rem 0 0; color: var(--muted); font-size: .72rem; }
.decision-badge, .status-badge, .variant-badge { padding: .2rem .5rem; border-radius: 999px; background: var(--panel-2); color: var(--text-2); font-size: .7rem; font-weight: 700; white-space: nowrap; }
.decision-buy .decision-badge, .status-badge.ready { background: var(--positive-weak); color: var(--positive); }
.decision-wait .decision-badge { background: var(--warn-weak); color: var(--warn); }
.decision-avoid .decision-badge { background: var(--negative-weak); color: var(--negative); }
.status-badge.insufficient, .status-badge.research-only { background: var(--warn-weak); color: var(--warn); }
.variant-badge.optimized { background: var(--accent-weak); color: var(--accent); }
.market-view-summary { display: grid; gap: .4rem; margin-top: .75rem; padding: .6rem; border-left: 3px solid var(--border-strong); background: var(--panel); }
.market-view-title { display: flex; justify-content: space-between; gap: .75rem; align-items: baseline; }
.market-view-title strong { font-size: 1rem; }
.market-view-title span { color: var(--muted); font-size: .7rem; text-align: right; }
.market-view-summary.bullish { border-left-color: var(--positive); }
.market-view-summary.bullish .market-view-title strong { color: var(--positive); }
.market-view-summary.bearish { border-left-color: var(--negative); }
.market-view-summary.bearish .market-view-title strong { color: var(--negative); }
.market-view-drivers { display: flex; flex-wrap: wrap; gap: .28rem; }
.market-view-drivers span { padding: .16rem .38rem; border-radius: 999px; background: var(--card); color: var(--muted); font-size: .63rem; font-weight: 700; }
.market-view-drivers span.bullish { background: var(--positive-weak); color: var(--positive); }
.market-view-drivers span.bearish { background: var(--negative-weak); color: var(--negative); }
.market-view-summary p.market-theme-opportunity { margin: 0; padding-top: .35rem; border-top: 1px dashed var(--border); color: var(--muted); font-size: .66rem; line-height: 1.4; }
.market-theme-opportunity strong { color: var(--text-2); font-size: inherit; }
.decision-line { display: flex; justify-content: space-between; gap: .75rem; margin: .8rem 0; }
.decision-line span { color: var(--muted); font-size: .75rem; text-align: right; }
.chip-confirmation { margin: -.15rem 0 .75rem; }
.chip-confirmation small { display: block; margin-top: .3rem; color: var(--muted); font-size: .68rem; }
.exit-alert { margin: -.15rem 0 .75rem; padding: .55rem .65rem; border-radius: 8px; background: var(--negative-weak); color: var(--negative); }
.exit-alert strong { display: block; margin-bottom: .35rem; font-size: .76rem; }
.trade-plan { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.trade-plan.right-side-inline-plan { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.trade-plan > div { padding: .6rem; border-right: 1px solid var(--border); }
.trade-plan > div:last-child { border-right: 0; }
.trade-plan span, .trade-plan small { display: block; color: var(--muted); font-size: .66rem; }
.trade-plan strong { display: block; margin: .18rem 0; font-size: .85rem; overflow-wrap: anywhere; }
.watch-condition { display: grid; gap: .18rem; margin-top: .7rem; padding: .6rem; border-left: 3px solid var(--accent); background: var(--accent-weak); }
.watch-condition span, .watch-condition small { color: var(--muted); font-size: .66rem; line-height: 1.4; }
.watch-condition strong { color: var(--text-2); font-size: .76rem; line-height: 1.45; }
.validation-strip { display: flex; flex-wrap: wrap; gap: .35rem .75rem; margin-top: .75rem; color: var(--muted); font-size: .7rem; }
.family-card h3, .table-card h3, .horizon-card h3, .cost-card h3, .method-panel h3 { margin: 0 0 .65rem; font-size: 1rem; }
.family-metrics { display: grid; grid-template-columns: repeat(3, 1fr); gap: .65rem; }
.family-metrics span { display: block; color: var(--muted); font-size: .66rem; }
.family-metrics b { font-size: .88rem; }
.family-card > p { margin: .75rem 0 0; font-size: .72rem; line-height: 1.45; }
.evidence-shortlist h3 { margin: 0 0 .3rem; font-size: 1rem; }
.evidence-controls { display: flex; flex-wrap: wrap; align-items: end; gap: .6rem 1rem; }
.evidence-controls label { display: flex; align-items: center; gap: .35rem; color: var(--muted); font-size: .72rem; }
.evidence-controls select { max-width: 190px; }
.evidence-context { margin: .65rem 0; font-size: .72rem; line-height: 1.5; }
.evidence-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .7rem; }
.evidence-row { min-width: 0; padding: .7rem; border: 1px solid var(--border); border-radius: 8px; }
.evidence-row-head { display: flex; justify-content: space-between; align-items: flex-start; gap: .5rem; }
.evidence-row h4 { margin: 0; font-size: .85rem; }
.evidence-row p { font-size: .7rem; line-height: 1.5; }
.evidence-numbers { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: .4rem; font-size: .69rem; }
.evidence-numbers span { min-width: 0; overflow-wrap: anywhere; color: var(--muted); }
.evidence-numbers b { color: var(--text-2); }
.table-card { overflow: hidden; }
.table-head p { margin: -.4rem 0 .7rem; font-size: .75rem; }
.table-wrap { overflow-x: auto; }
.table-card table { min-width: 850px; }
.table-card td small { display: block; margin-top: .1rem; color: var(--muted); font-size: .66rem; }
.breakdown-picker { display: flex; align-items: end; gap: 1rem; flex-wrap: wrap; }
.breakdown-picker select { min-width: 280px; }
.breakdown-picker p { margin: 0 0 .45rem; }
.breakdown-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; margin: 1rem 0; }
.horizon-grid, .method-grid { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.horizon-grid > div, .method-grid > div { padding: .7rem; border-right: 1px solid var(--border); }
.horizon-grid > div:last-child, .method-grid > div:last-child { border-right: 0; }
.horizon-grid span, .horizon-grid small, .method-grid span, .method-grid small { display: block; color: var(--muted); font-size: .66rem; }
.horizon-grid strong, .method-grid strong { display: block; margin: .2rem 0; }
.method-panel { display: flex; flex-direction: column; gap: 1rem; }
.method-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.limitation-list { margin: 0; padding-left: 1.2rem; color: var(--text-2); font-size: .82rem; line-height: 1.65; }
.branch-note { margin: .8rem 0 0; color: var(--text-2); }
.source-list { display: flex; flex-wrap: wrap; gap: .45rem; }
.source-list a { padding: .35rem .65rem; border-radius: 999px; background: var(--accent-weak); color: var(--accent); text-decoration: none; font-size: .76rem; font-weight: 700; }
@media (max-width: 900px) {
  .hero-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hero-kpis > div:nth-child(2) { border-right: 0; }
  .hero-kpis > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
  .signal-grid, .family-grid, .breakdown-grid, .evidence-grid { grid-template-columns: 1fr; }
  .diagnostic-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .diagnostic-grid > div:nth-child(2) { border-right: 0; }
  .diagnostic-grid > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
  .method-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .pilot-card-list { grid-template-columns: 1fr; }
  .radar-primary-grid, .radar-secondary-grid { grid-template-columns: 1fr; }
  .method-grid > div:nth-child(2) { border-right: 0; }
  .method-grid > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
}
@media (max-width: 560px) {
  .lab-tabs { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); overflow-x: visible; padding-bottom: 0; }
  .lab-tabs button { width: 100%; }
  .hero-head { display: block; }
  .hero-head button { margin-top: .75rem; }
  .hero-kpis { grid-template-columns: 1fr; }
  .diagnostic-head, .radar-head { display: block; }
  .regime-pill, .as-of-pill { margin-top: .5rem; }
  .diagnostic-grid { grid-template-columns: 1fr; }
  .diagnostic-grid > div { border-right: 0; border-bottom: 1px solid var(--border); }
  .diagnostic-grid > div:last-child { border-bottom: 0; }
  .radar-counts { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .pilot-metric-grid, .pilot-plan-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .pilot-metric-grid > div, .pilot-plan-grid > div { border-bottom: 1px solid var(--border); }
  .pilot-metric-grid > div:nth-child(2n), .pilot-plan-grid > div:nth-child(2n) { border-right: 0; }
  .pilot-metric-grid > div:nth-last-child(-n+2) { border-bottom: 0; }
  .pilot-plan-grid > div:last-child { grid-column: 1 / -1; border-right: 0; border-bottom: 0; }
  .radar-primary-grid, .radar-secondary-grid { grid-template-columns: 1fr; }
  .right-plan-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .right-plan-grid > div:nth-child(2) { border-right: 0; }
  .right-plan-grid > div:nth-child(-n+2) { border-bottom: 1px solid var(--border); }
  .secondary-list > div { display: block; }
  .secondary-list span { display: block; margin-top: .08rem; text-align: left; white-space: normal; }
  .hero-kpis > div { border-right: 0; border-bottom: 1px solid var(--border); }
  .hero-kpis > div:last-child { border-bottom: 0; }
  .trade-plan, .trade-plan.right-side-inline-plan, .family-metrics, .horizon-grid, .method-grid { grid-template-columns: 1fr; }
  .trade-plan > div, .horizon-grid > div, .method-grid > div { border-right: 0; border-bottom: 1px solid var(--border); }
  .trade-plan > div:last-child, .horizon-grid > div:last-child, .method-grid > div:last-child { border-bottom: 0; }
  .decision-line { display: block; }
  .decision-line span { display: block; margin-top: .25rem; text-align: left; }
  .market-view-summary { display: block; }
  .market-view-summary span { display: block; margin-top: .2rem; text-align: left; }
  .filters > label, .filters input, .filters select { width: 100%; }
  .breakdown-picker select { min-width: 0; width: 100%; }
}
</style>
