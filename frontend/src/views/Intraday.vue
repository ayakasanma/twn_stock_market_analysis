<template>
  <div class="intraday-cockpit">
    <!-- 1. Top Session Command Bar -->
    <header class="card command-bar">
      <div class="command-left">
        <h2 class="sr-only">盤中速覽即時狀態</h2>
        <span :class="['phase-badge', `phase-${phase.code}`]">
          <span class="phase-dot" aria-hidden="true"></span>
          {{ phase.label }}
        </span>
        <span class="clock-chip num" aria-label="台北時間">{{ clockText }} 台北</span>
      </div>

      <div class="command-controls">
        <button
          type="button"
          :class="['toggle-btn', { active: autoPollEnabled }]"
          :aria-pressed="autoPollEnabled ? 'true' : 'false'"
          :title="phase.shouldAutoPoll ? '盤中每 30 秒自動更新，切離分頁時暫停' : '非盤中時段預設暫停，可手動開啟'"
          @click="toggleAutoPoll"
        >
          <span :class="['poll-dot', { on: autoPollEnabled }]" aria-hidden="true"></span>
          自動更新 30s
        </button>
        <button type="button" class="primary-btn" :disabled="refreshingAll" @click="manualRefresh">
          {{ refreshingAll ? "更新中…" : "立即更新" }}
        </button>
      </div>
    </header>

    <div v-if="notice" role="status" class="banner banner-info">
      <span>{{ notice }}</span>
      <button type="button" class="banner-close" aria-label="關閉訊息" @click="clearNotice">×</button>
    </div>
    <p v-if="quoteError" role="alert" class="banner banner-error">{{ quoteError }}</p>

    <!-- 2. Market Pulse Strip -->
    <section class="pulse-grid" aria-label="台股大盤脈動">
      <!-- TAIEX Card -->
      <article
        class="card pulse-card pulse-clickable"
        :class="{ selected: spotlightKey === 'tse_t00' }"
        tabindex="0"
        role="button"
        :aria-pressed="spotlightKey === 'tse_t00' ? 'true' : 'false'"
        aria-label="檢視加權指數 5 分走勢"
        @click="selectSymbolKey('tse_t00')"
        @keydown.enter.prevent="selectSymbolKey('tse_t00')"
      >
        <div class="pulse-head">
          <div class="pulse-title-inline">
            <h3>加權指數</h3>
            <span class="mini-mkt">上市</span>
          </div>
          <span class="pulse-time num">{{ taiexQuote?.trade_time || taiexQuote?.trade_date || "—" }}</span>
        </div>
        <div class="pulse-price-row">
          <strong :class="['pulse-price', 'num', twToneClass(taiexQuote?.change)]">{{ formatPrice(effectivePrice(taiexQuote)) }}</strong>
          <div :class="['pulse-delta', 'num', twToneClass(taiexQuote?.change)]">
            <span>{{ formatSignedNumber(taiexQuote?.change) }}</span>
            <span>{{ formatSignedPct(taiexQuote?.change_pct) }}</span>
          </div>
        </div>
        <IntradaySparkline
          :points="taiexChart?.points || []"
          :prev-close="taiexQuote?.prev_close ?? taiexChart?.prev_close ?? null"
          aria-label="加權指數 5 分鐘走勢"
        />
        <div v-if="taiexRangePct !== null" class="mini-range num">
          <span>低 {{ formatPrice(taiexQuote?.low) }}</span>
          <div class="range-track"><span class="range-dot" :style="{ left: `${taiexRangePct}%` }"></span></div>
          <span>高 {{ formatPrice(taiexQuote?.high) }}</span>
        </div>
      </article>

      <!-- OTC Index Card -->
      <article
        class="card pulse-card pulse-clickable"
        :class="{ selected: spotlightKey === 'otc_o00' }"
        tabindex="0"
        role="button"
        :aria-pressed="spotlightKey === 'otc_o00' ? 'true' : 'false'"
        aria-label="檢視櫃買指數明細"
        @click="selectSymbolKey('otc_o00')"
        @keydown.enter.prevent="selectSymbolKey('otc_o00')"
      >
        <div class="pulse-head">
          <div class="pulse-title-inline">
            <h3>櫃買指數</h3>
            <span class="mini-mkt">上櫃</span>
          </div>
          <span class="pulse-time num">{{ otcQuote?.trade_time || otcQuote?.trade_date || "—" }}</span>
        </div>
        <div class="pulse-price-row">
          <strong :class="['pulse-price', 'num', twToneClass(otcQuote?.change)]">{{ formatPrice(effectivePrice(otcQuote)) }}</strong>
          <div :class="['pulse-delta', 'num', twToneClass(otcQuote?.change)]">
            <span>{{ formatSignedNumber(otcQuote?.change) }}</span>
            <span>{{ formatSignedPct(otcQuote?.change_pct) }}</span>
          </div>
        </div>
        <dl class="otc-metrics num">
          <div><dt>開盤</dt><dd>{{ formatPrice(otcQuote?.open) }}</dd></div>
          <div><dt>昨收</dt><dd>{{ formatPrice(otcQuote?.prev_close) }}</dd></div>
        </dl>
        <div v-if="otcRangePct !== null" class="mini-range num">
          <span>低 {{ formatPrice(otcQuote?.low) }}</span>
          <div class="range-track"><span class="range-dot" :style="{ left: `${otcRangePct}%` }"></span></div>
          <span>高 {{ formatPrice(otcQuote?.high) }}</span>
        </div>
      </article>

      <!-- TWSE Market Breadth Card -->
      <article class="card pulse-card" aria-label="上市漲跌家數與成交概況">
        <div class="pulse-head">
          <div class="pulse-title-inline">
            <h3>上市家數與量能</h3>
            <span
              v-if="breadth?.total_equities"
              class="mini-mkt num"
              :title="`統計 ${breadth.total_equities} 檔上市普通股與 ETF`"
            >{{ breadth.total_equities }} 檔</span>
          </div>
          <span class="pulse-time num">{{ marketBoard?.sources?.twse?.as_of || marketBoard?.as_of || "—" }}</span>
        </div>
        <template v-if="breadth">
          <div class="breadth-summary">
            <div>
              <span class="breadth-label">總成交額</span>
              <strong class="breadth-turnover num">{{ formatBillionTwd(breadth.turnover_billion, 1) }}</strong>
            </div>
            <div class="limit-counts">
              <span class="limit-pill limit-up-pill num">漲停 {{ breadth.limit_up }}</span>
              <span class="limit-pill limit-down-pill num">跌停 {{ breadth.limit_down }}</span>
            </div>
          </div>
          <div class="breadth-bar" :aria-label="`上漲 ${breadth.advancers}、平盤 ${breadth.unchanged}、下跌 ${breadth.decliners}`">
            <div class="breadth-up" :style="{ width: `${breadthShare.up}%` }"></div>
            <div class="breadth-flat" :style="{ width: `${breadthShare.flat}%` }"></div>
            <div class="breadth-down" :style="{ width: `${breadthShare.down}%` }"></div>
          </div>
          <div class="breadth-legend num">
            <span class="tw-up">上漲 <b>{{ breadth.advancers }}</b></span>
            <span class="tw-flat">平盤 <b>{{ breadth.unchanged }}</b></span>
            <span class="tw-down">下跌 <b>{{ breadth.decliners }}</b></span>
          </div>
        </template>
        <div v-else class="pulse-empty">
          {{ boardLoading ? "讀取市場廣度中…" : (boardError || "暫無市場廣度資料") }}
        </div>
      </article>
    </section>

    <!-- Quick Bellwether Strip -->
    <section class="bellwether-strip" aria-label="權值與人氣風向球">
      <button
        v-for="item in BELLWETHER_CHIPS"
        :key="item.key"
        type="button"
        :aria-pressed="spotlightKey === item.key ? 'true' : 'false'"
        :class="['bellwether-chip', 'num', { active: spotlightKey === item.key }]"
        @click="selectSymbolKey(item.key)"
      >
        <span class="chip-id">{{ item.stock_id }}</span>
        <span class="chip-name">{{ quotesMap[item.key]?.name || item.name }}</span>
        <strong class="chip-price">{{ formatPrice(effectivePrice(quotesMap[item.key])) }}</strong>
        <span :class="['chip-pct', twToneClass(quotesMap[item.key]?.change_pct)]">
          {{ formatSignedPct(quotesMap[item.key]?.change_pct) }}
        </span>
      </button>
    </section>

    <!-- 3. Spotlight Stock Cockpit -->
    <section ref="spotlightSection" class="card spotlight-card" aria-labelledby="spotlight-heading">
      <div class="spotlight-toolbar">
        <div class="spotlight-search-wrap">
          <h3 id="spotlight-heading" class="sr-only">個股即時看盤</h3>
          <form class="search-form" @submit.prevent="submitSearch">
            <StockSearch
              ref="searchRef"
              v-model="searchInput"
              input-id="intraday-stock-search"
              placeholder="輸入代號或名稱（如 2330、8358、0050）"
              allow-direct-code
              @submit="onSearchSelect"
            />
            <button type="submit" class="secondary-btn">查看</button>
          </form>
        </div>

        <div v-if="spotlightStockId && !spotlightIsIndex" class="spotlight-actions">
          <button
            type="button"
            :class="['watch-toggle-btn', { watched: isSpotlightWatched }]"
            :disabled="watchBusy"
            @click="toggleSpotlightWatch"
          >
            {{ isSpotlightWatched ? "★ 已在自選" : "☆ 加入自選" }}
          </button>
          <router-link
            :to="`/chart?stock_id=${encodeURIComponent(spotlightStockId)}&auto=1`"
            class="action-link"
          >
            盤後完整分析 ↗
          </router-link>
          <a
            :href="tradingViewUrl"
            target="_blank"
            rel="noopener noreferrer"
            class="action-link action-link-subtle"
          >
            TradingView ↗
          </a>
        </div>
      </div>

      <div :class="['spotlight-grid', { 'is-index': spotlightIsIndex }]">
        <!-- Left: Live Quote + KPI + 5m Chart -->
        <div class="spotlight-main">
          <div class="quote-hero">
            <div class="quote-identity">
              <div class="quote-title-line">
                <strong class="hero-symbol num">{{ spotlightDisplayCode }}</strong>
                <span class="hero-name">{{ spotlightDisplayName }}</span>
                <span class="market-tag">{{ spotlightMarketLabel }}</span>
                <span v-if="spotlightQuote?.limit_state === 'limit_up'" class="limit-pill limit-up-pill">漲停</span>
                <span v-else-if="spotlightQuote?.limit_state === 'limit_down'" class="limit-pill limit-down-pill">跌停</span>
                <span
                  v-else-if="spotlightQuote?.price_source === 'bid_ask_midpoint' || spotlightQuote?.price_source === 'bid_ask_indicative'"
                  class="tag-neutral"
                >試撮參考</span>
                <span
                  v-else-if="spotlightQuote?.price_source === 'yahoo_fallback'"
                  class="tag-neutral"
                  title="基本市況暫無即時回傳，改用延遲備援報價（無五檔明細）"
                >備援報價</span>
              </div>
              <div class="quote-subline">
                <span class="num">{{ spotlightTimestamp }}</span>
                <span v-if="spotlightSignal?.precise_group || spotlightSignal?.industry" class="subline-sector">
                  {{ spotlightSignal.precise_group || spotlightSignal.industry }}
                </span>
              </div>
            </div>

            <div class="hero-price-block num">
              <strong :class="['hero-price', twToneClass(spotlightQuote?.change)]">
                {{ formatPrice(spotlightEffectivePrice) }}
              </strong>
              <div :class="['hero-delta', twToneClass(spotlightQuote?.change)]">
                <span>{{ formatSignedNumber(spotlightQuote?.change) }}</span>
                <span>({{ formatSignedPct(spotlightQuote?.change_pct) }})</span>
              </div>
            </div>
          </div>

          <div class="kpi-strip">
            <div class="kpi-item">
              <span>開盤</span>
              <strong class="num">{{ formatPrice(spotlightQuote?.open) }}</strong>
            </div>
            <div class="kpi-item">
              <span>最高 / 最低</span>
              <strong class="num">
                <span class="tw-up">{{ formatPrice(spotlightQuote?.high) }}</span>
                <span class="kpi-sep">/</span>
                <span class="tw-down">{{ formatPrice(spotlightQuote?.low) }}</span>
              </strong>
            </div>
            <div class="kpi-item">
              <span>昨收</span>
              <strong class="num">{{ formatPrice(spotlightQuote?.prev_close) }}</strong>
            </div>
            <div
              class="kpi-item"
              :title="spotlightVolumeEstimate.isEstimated ? `依台股日內量能曲線推算（進度 ${spotlightVolumeEstimate.progressPct}%）` : undefined"
            >
              <span>{{ spotlightVolumeEstimate.isEstimated ? "成交量 / 預估量" : "成交量" }}</span>
              <strong class="num">
                {{ formatLots(spotlightQuote?.volume_lots) }}
                <small v-if="spotlightVolumeEstimate.isEstimated && spotlightVolumeEstimate.estimatedLots != null" class="kpi-est">
                  估 {{ spotlightVolumeEstimate.estimatedLots.toLocaleString("zh-TW") }}
                </small>
              </strong>
            </div>
            <div class="kpi-item">
              <span>VWAP 均價</span>
              <strong class="num">
                {{ formatPrice(activeSpotlightChart?.vwap) }}
                <small v-if="vwapBiasPct !== null" :class="['kpi-est', twToneClass(vwapBiasPct)]">
                  {{ formatSignedPct(vwapBiasPct) }}
                </small>
              </strong>
            </div>
            <div class="kpi-item">
              <span>漲停 / 跌停</span>
              <strong class="num">
                <span class="tw-up">{{ formatPrice(spotlightQuote?.limit_up) }}</span>
                <span class="kpi-sep">/</span>
                <span class="tw-down">{{ formatPrice(spotlightQuote?.limit_down) }}</span>
              </strong>
            </div>
          </div>

          <IntradayChart
            :points="activeSpotlightChart?.points || []"
            :prev-close="spotlightQuote?.prev_close ?? activeSpotlightChart?.prev_close ?? null"
            :vwap="activeSpotlightChart?.vwap ?? null"
            :strategy-status="spotlightStrategyStatus"
            :loading="chartLoading"
            :error="chartError"
            :empty-message="spotlightChartEmptyMessage"
          />
        </div>

        <!-- Right: 5-Level Order Book + Post-Close Strategy Price Check -->
        <aside v-if="!spotlightIsIndex" class="spotlight-side">
          <IntradayOrderBook
            :bids="spotlightQuote?.bids || []"
            :asks="spotlightQuote?.asks || []"
            :prev-close="spotlightQuote?.prev_close ?? null"
            :limit-up="spotlightQuote?.limit_up ?? null"
            :limit-down="spotlightQuote?.limit_down ?? null"
            :bid-ratio-pct="spotlightQuote?.bid_ratio_pct ?? null"
            :is-index="spotlightIsIndex"
            :price-source="spotlightQuote?.price_source || ''"
          />

          <section class="strategy-check-panel" aria-label="盤後策略價位對照">
            <div class="strategy-check-head">
              <div>
                <h4>盤後策略對照</h4>
                <small v-if="spotlightStrategyDateLabel && !spotlightStrategyStatus.isHistorical" class="strategy-ref-date num">
                  {{ spotlightStrategyDateLabel }}
                </small>
              </div>
              <span :class="['status-pill', `pill-${spotlightStrategyStatus.tone}`]">
                {{ spotlightStrategyStatus.label }}
              </span>
            </div>

            <template v-if="spotlightSignal">
              <p v-if="spotlightStrategyStatus.isHistorical" class="strategy-detail stale">
                策略日 {{ spotlightStrategyStatus.strategyDate }}（K 線 {{ spotlightStrategyStatus.latestKlineDate }}），盤後分析待重算，暫不提供買點價位。<template v-if="spotlightStrategyStatus.label.includes('出場警戒')">先前曾觸發出場警戒。</template>
              </p>
              <template v-else>
                <p v-if="spotlightStrategyDetail" class="strategy-detail">{{ spotlightStrategyDetail }}</p>

                <dl v-if="spotlightStrategyStatus.buyRange" class="strategy-levels num">
                  <div>
                    <dt>實證買點區間</dt>
                    <dd>{{ formatPrice(spotlightStrategyStatus.buyRange[0]) }} – {{ formatPrice(spotlightStrategyStatus.buyRange[1]) }}</dd>
                  </div>
                  <div v-if="spotlightStrategyStatus.riskStop != null">
                    <dt>風險停損</dt>
                    <dd class="tw-down">{{ formatPrice(spotlightStrategyStatus.riskStop) }}</dd>
                  </div>
                  <div v-if="spotlightStrategyStatus.targets?.length">
                    <dt>參考目標價</dt>
                    <dd class="tw-up">{{ spotlightStrategyStatus.targets.map((v) => formatPrice(v)).join(" / ") }}</dd>
                  </div>
                </dl>
                <dl v-else-if="spotlightStrategyStatus.state === 'exit_alert' && spotlightStrategyStatus.riskStop != null" class="strategy-levels num">
                  <div>
                    <dt>風險停損</dt>
                    <dd class="tw-down">{{ formatPrice(spotlightStrategyStatus.riskStop) }}</dd>
                  </div>
                </dl>
              </template>

              <p v-if="spotlightSignal.risk_flags?.length" class="risk-note">
                風險提醒：{{ spotlightSignal.risk_flags.slice(0, 2).join("；") }}
              </p>

              <dl
                v-if="spotlightStrategyStatus.buyRange || spotlightStrategyStatus.state === 'exit_alert'"
                class="strategy-meta-grid num"
              >
                <div>
                  <dt>盤後估值帶</dt>
                  <dd>{{ spotlightSignal.valuation_tier || "—" }}</dd>
                </div>
                <div>
                  <dt>建倉評分</dt>
                  <dd>{{ spotlightSignal.setup_score != null && Number.isFinite(Number(spotlightSignal.setup_score)) ? Number(spotlightSignal.setup_score).toFixed(1) : "—" }}</dd>
                </div>
                <div>
                  <dt>量價觀點</dt>
                  <dd>{{ spotlightMarketViewLabel }}</dd>
                </div>
                <div>
                  <dt>10日分點度</dt>
                  <dd>{{ spotlightSignal.key_branch?.key_score ?? "—" }}</dd>
                </div>
              </dl>
              <details v-else class="ui-disclosure strategy-meta-fold">
                <summary>
                  <span class="fold-summary-label">
                    盤後摘要
                    <span v-if="spotlightSignal.valuation_tier" class="fold-summary-tag">{{ spotlightSignal.valuation_tier }}</span>
                    <span v-if="spotlightMarketViewLabel !== '—'" class="fold-summary-tag">{{ spotlightMarketViewLabel }}</span>
                  </span>
                </summary>
                <div class="ui-disclosure__body">
                  <dl class="strategy-meta-grid num">
                    <div>
                      <dt>盤後估值帶</dt>
                      <dd>{{ spotlightSignal.valuation_tier || "—" }}</dd>
                    </div>
                    <div>
                      <dt>建倉評分</dt>
                      <dd>{{ spotlightSignal.setup_score != null && Number.isFinite(Number(spotlightSignal.setup_score)) ? Number(spotlightSignal.setup_score).toFixed(1) : "—" }}</dd>
                    </div>
                    <div>
                      <dt>MA20 乖離</dt>
                      <dd>{{ formatSignedPct(spotlightSignal.ma20_gap_pct) }}</dd>
                    </div>
                    <div>
                      <dt>10日分點度</dt>
                      <dd>{{ spotlightSignal.key_branch?.key_score ?? "—" }}</dd>
                    </div>
                  </dl>
                </div>
              </details>
            </template>
            <p v-else class="strategy-empty">
              {{ postCloseLoaded ? "無盤後策略資料。" : "載入盤後策略中…" }}
            </p>
          </section>
        </aside>
      </div>
    </section>

    <!-- 4. Live Watchlist & Strategy Monitor Table -->
    <section class="card monitor-card" aria-labelledby="monitor-heading">
      <div class="section-head">
        <h3 id="monitor-heading">即時監控清單</h3>
        <div class="sort-control">
          <label for="monitor-sort">排序</label>
          <select id="monitor-sort" v-model="monitorSort">
            <option value="default">預設順序</option>
            <option value="change_desc">漲跌幅 高→低</option>
            <option value="change_asc">漲跌幅 低→高</option>
            <option value="volume_desc">成交量 高→低</option>
            <option value="bid_desc">五檔買盤比 高→低</option>
          </select>
        </div>
      </div>

      <div class="tab-strip" role="tablist" aria-label="監控清單分類">
        <button
          v-for="tab in monitorTabs"
          :key="tab.key"
          type="button"
          role="tab"
          :aria-selected="activeMonitorTab === tab.key ? 'true' : 'false'"
          :class="['tab-btn', { active: activeMonitorTab === tab.key }]"
          @click="activeMonitorTab = tab.key"
        >
          {{ tab.label }}
          <span class="tab-count num">{{ tab.count }}</span>
        </button>
      </div>

      <p v-if="isPostCloseStrategyHistorical" class="strategy-stale-note" role="status">
        歷史訊號（策略日 {{ postCloseStrategyDate }}，K 線 {{ manifestKlineDate }}）：盤後尚未重算，僅標示歷史訊號、不提供買點價位。
      </p>

      <div v-if="activeMonitorTab === 'watchlist' && !monitorRows.length" class="empty-monitor">
        <p>尚無自選股，可點擊上方「加入自選」或至 <router-link to="/watchlist">自選股頁面</router-link> 新增。</p>
      </div>
      <div v-else-if="!monitorRows.length" class="empty-monitor">
        <p>{{ postCloseLoaded ? "此分類目前無符合標的。" : "載入清單中…" }}</p>
      </div>
      <div v-else class="table-wrap">
        <table class="monitor-table">
          <thead>
            <tr>
              <th>標的</th>
              <th class="num">現價</th>
              <th class="num">漲跌幅</th>
              <th>日內位階</th>
              <th class="num">成交量 (張)</th>
              <th>五檔買盤比</th>
              <th>策略狀態</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in sortedMonitorRows"
              :key="row.key"
              tabindex="0"
              :class="{ active: spotlightKey === row.key }"
              @click="selectMonitorRow(row)"
              @keydown.enter.prevent="selectMonitorRow(row)"
            >
              <td class="cell-stock">
                <strong class="num">{{ row.stock_id }}</strong>
                <span class="row-name">{{ row.name }}</span>
                <span class="mini-mkt">{{ row.market === "tpex" ? "櫃" : "市" }}</span>
                <span v-if="row.limit_state === 'limit_up'" class="limit-pill limit-up-pill">漲停</span>
                <span v-else-if="row.limit_state === 'limit_down'" class="limit-pill limit-down-pill">跌停</span>
              </td>
              <td class="num price-cell">
                <strong>{{ formatPrice(row.price) }}</strong>
              </td>
              <td :class="['num', twToneClass(row.change)]">
                <span class="delta-main">{{ formatSignedPct(row.change_pct) }}</span>
                <small class="delta-sub">{{ formatSignedNumber(row.change) }}</small>
              </td>
              <td class="cell-range">
                <div v-if="row.rangePct !== null" class="table-range-wrap" :title="`低 ${formatPrice(row.low)} · 高 ${formatPrice(row.high)}`">
                  <div class="range-track"><span class="range-dot" :style="{ left: `${row.rangePct}%` }"></span></div>
                </div>
                <span v-else class="muted">—</span>
              </td>
              <td class="num">
                <span>{{ formatLotsNumber(row.volume_lots) }}</span>
                <small v-if="row.est.isEstimated && row.est.estimatedLots != null" class="vol-est">
                  估 {{ row.est.estimatedLots.toLocaleString("zh-TW") }}
                </small>
              </td>
              <td class="cell-bidratio">
                <template v-if="row.bid_ratio_pct != null">
                  <div class="mini-pressure">
                    <div class="mini-pressure-bid" :style="{ width: `${row.bid_ratio_pct}%` }"></div>
                  </div>
                  <span :class="['bid-pct-text', 'num', row.bid_ratio_pct >= 55 ? 'tw-up' : (row.bid_ratio_pct <= 45 ? 'tw-down' : 'tw-flat')]">
                    {{ row.bid_ratio_pct.toFixed(0) }}%
                  </span>
                </template>
                <span v-else class="muted">—</span>
              </td>
              <td>
                <span v-if="row.strategyStatus.state !== 'none'" :class="['status-pill', `pill-${row.strategyStatus.tone}`]">
                  {{ row.strategyStatus.label }}
                </span>
                <span v-else-if="row.valuationTier" class="tag-neutral">{{ row.valuationTier }}</span>
                <span v-else class="muted">—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 5. Sector Heat Strip + Dual-Market Rankings -->
    <section class="card rankings-card" aria-labelledby="rankings-heading">
      <div class="section-head">
        <div class="rankings-title-row">
          <h3 id="rankings-heading">類股強弱與上市櫃排行</h3>
          <span
            v-if="marketBoard"
            class="rankings-meta num"
            :title="`取得時間：${formatTaipeiTime(marketBoard.fetched_at)}`"
          >
            {{ marketBoard.as_of || "—" }} · {{ boardSnapshotLabel }}
          </span>
          <span v-if="boardDegradedSources.length" class="status-pill pill-warn">
            {{ boardDegradedSources.join("、") }}暫時無法取得
          </span>
        </div>

        <div class="segment-group" role="group" aria-label="篩選市場別">
          <button
            v-for="opt in MARKET_FILTERS"
            :key="opt.key"
            type="button"
            :class="['segment-btn', { active: boardMarketFilter === opt.key }]"
            @click="boardMarketFilter = opt.key"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>

      <p v-if="boardError" role="alert" class="banner banner-error">{{ boardError }}</p>

      <!-- Sector Heat Pills -->
      <div v-if="marketBoard?.sectors?.length" class="sector-block" aria-label="上市主要類股指數漲跌">
        <div class="sector-head">
          <span class="sector-title">上市類股指數</span>
          <button
            v-if="hasHiddenSectors"
            type="button"
            class="sector-toggle-btn"
            @click="sectorsExpanded = !sectorsExpanded"
          >
            {{ sectorsExpanded ? "只看強弱前 12" : `展開全部 ${marketBoard.sectors.length} 類股` }}
          </button>
        </div>
        <div class="sector-pills">
          <span
            v-for="sec in visibleSectors"
            :key="sec.full_name"
            :class="['sector-pill', 'num', sectorToneClass(sec.change_pct)]"
            :title="`${sec.full_name} 收盤 ${formatPrice(sec.close)}`"
          >
            <span>{{ sec.name }}</span>
            <b>{{ formatSignedPct(sec.change_pct) }}</b>
          </span>
        </div>
      </div>

      <div v-if="!marketBoard && boardLoading" class="empty-monitor">讀取上市櫃公開排行中…</div>
      <div v-else-if="marketBoard" class="rank-grid">
        <article v-for="cat in RANK_CATEGORIES" :key="cat.key" class="rank-panel" :aria-label="cat.title">
          <div class="rank-panel-head">
            <h4 :title="cat.tooltip">{{ cat.title }}</h4>
          </div>
          <ol v-if="visibleRankRows(cat.key).length" class="rank-list">
            <li v-for="(row, idx) in visibleRankRows(cat.key)" :key="`${row.market}-${row.stock_id}`">
              <button type="button" class="rank-row-btn" @click="selectBoardRow(row)">
                <span class="rank-idx num">{{ idx + 1 }}</span>
                <span class="rank-id num">{{ row.stock_id }}</span>
                <span class="rank-name">{{ row.name }}</span>
                <span class="mini-mkt">{{ row.market === "tpex" ? "櫃" : "市" }}</span>
              </button>
              <span v-if="cat.key === 'gainers' || cat.key === 'decliners'" class="rank-values num">
                <span class="rank-price">{{ formatPrice(row.price) }}</span>
                <span :class="['rank-metric', cat.toneClass]">{{ formatSignedPct(row.change_pct) }}</span>
              </span>
              <span
                v-else
                :class="['rank-metric', 'num', cat.toneClass ? cat.toneClass : twToneClass(row.change_pct)]"
                :title="cat.key === 'active_value' && row.trade_amount_billion == null ? '櫃買中心原始申報成交值' : undefined"
              >
                {{ formatRankMetric(cat.key, row) }}
              </span>
            </li>
          </ol>
          <p v-else class="rank-empty">此市場別目前無排行資料。</p>
          <button
            v-if="allRankRows(cat.key).length > 10"
            type="button"
            class="expand-btn"
            @click="expandedRanks[cat.key] = !expandedRanks[cat.key]"
          >
            {{ expandedRanks[cat.key] ? "收合前 10 名" : `展開全部 ${allRankRows(cat.key).length} 檔` }}
          </button>
        </article>
      </div>
    </section>

    <!-- 6. Collapsible Source & Isolation Attribution -->
    <details class="ui-disclosure ui-disclosure--plain source-disclosure">
      <summary>資料來源與隔離說明</summary>
      <div class="ui-disclosure__body">
        <p class="source-note">
          即時報價與五檔取自
          <a href="https://mis.twse.com.tw/stock/index.jsp" target="_blank" rel="noopener noreferrer">證交所／櫃買基本市況 (MIS)</a>
          （異常時自動切換備援報價），5 分鐘走勢與 VWAP 均價來自 Yahoo Finance，類股與上市櫃排行取自
          <a href="https://openapi.twse.com.tw/" target="_blank" rel="noopener noreferrer">證交所 OpenAPI</a> 與
          <a href="https://www.tpex.org.tw/openapi/" target="_blank" rel="noopener noreferrer">櫃買中心 OpenAPI</a>
          （<a href="https://data.gov.tw/license" target="_blank" rel="noopener noreferrer">政府資料開放授權</a>）。
          所有盤中資料皆與本站盤後資料庫與策略模型隔離，不會影響盤後 K 線、分點與回測結果。
        </p>
      </div>
    </details>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, shallowRef, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import StockSearch from "../components/StockSearch.vue";
import IntradaySparkline from "../components/IntradaySparkline.vue";
import IntradayChart from "../components/IntradayChart.vue";
import IntradayOrderBook from "../components/IntradayOrderBook.vue";
import { cachedFetch, fetchJson, fetchStaticManifest, invalidate, isStaticApiMode } from "../stores/apiCache";
import {
  describeWatchlistBlock,
  isWatchlistPlanExecutable,
  normalizeIsoDate,
  resolveManifestKlineDate,
} from "../models/chartModel.js";
import { describeMarketView } from "../models/strategyEvidenceModel.js";
import {
  computeIntradayRangePosition,
  estimateIntradayVolume,
  evaluateStrategyPriceStatus,
  formatBillionTwd,
  formatLots,
  formatPrice,
  formatRankNumber,
  formatSignedNumber,
  formatSignedPct,
  formatTaipeiClock,
  formatTaipeiTime,
  normalizeIntradayStockId,
  snapshotState,
  stockSymbolKey,
  taipeiMarketPhase,
  twToneClass,
} from "../utils/intradayBoard";

const WATCHLIST_KEY = "chip_strategy_watchlist_v1";
const MANUAL_COOLDOWN_MS = 8_000;
const QUOTE_POLL_MS = 30_000;
const CHART_POLL_MS = 120_000;
const BOARD_POLL_MS = 300_000;
const MAX_MONITOR_SYMBOLS = 30;

const KNOWN_MARKETS = {
  "2330": "twse", "2317": "twse", "2454": "twse", "2308": "twse", "2382": "twse",
  "2881": "twse", "2882": "twse", "2603": "twse", "3711": "twse", "3231": "twse",
  "2303": "twse", "2412": "twse", "0050": "twse", "0056": "twse", "00878": "twse",
  "00919": "twse", "00929": "twse", "00940": "twse", "00981A": "twse",
  "8358": "tpex", "6488": "tpex", "3293": "tpex", "3529": "tpex", "5274": "tpex",
};

const BELLWETHER_CHIPS = [
  { key: "tse_2330", stock_id: "2330", name: "台積電", market: "twse" },
  { key: "tse_2317", stock_id: "2317", name: "鴻海", market: "twse" },
  { key: "tse_2454", stock_id: "2454", name: "聯發科", market: "twse" },
  { key: "tse_2308", stock_id: "2308", name: "台達電", market: "twse" },
  { key: "tse_2382", stock_id: "2382", name: "廣達", market: "twse" },
  { key: "tse_0050", stock_id: "0050", name: "元大台灣50", market: "twse" },
];

const BELLWETHER_MONITOR = [
  ...BELLWETHER_CHIPS,
  { key: "tse_2881", stock_id: "2881", name: "富邦金", market: "twse" },
  { key: "tse_2882", stock_id: "2882", name: "國泰金", market: "twse" },
  { key: "tse_2603", stock_id: "2603", name: "長榮", market: "twse" },
  { key: "tse_3711", stock_id: "3711", name: "日月光投控", market: "twse" },
  { key: "tse_3231", stock_id: "3231", name: "緯創", market: "twse" },
  { key: "otc_8358", stock_id: "8358", name: "金居", market: "tpex" },
];

const MARKET_FILTERS = [
  { key: "all", label: "全市場" },
  { key: "twse", label: "上市" },
  { key: "tpex", label: "上櫃" },
];

const RANK_CATEGORIES = [
  { key: "gainers", title: "漲幅排行", tooltip: "上市四碼 ≥100 張 / 上櫃公開前 30", toneClass: "tw-up" },
  { key: "decliners", title: "跌幅排行", tooltip: "上市四碼 ≥100 張 / 上櫃公開前 30", toneClass: "tw-down" },
  { key: "active_value", title: "成交值排行", tooltip: "上市以億元計 / 上櫃以原始申報值排序", toneClass: "tw-flat" },
  { key: "active_volume", title: "成交量排行", tooltip: "以張數（千股）排序", toneClass: "tw-flat" },
];

const route = useRoute();
const router = useRouter();
const searchRef = ref(null);
const spotlightSection = ref(null);

const now = ref(new Date());
const phase = computed(() => taipeiMarketPhase(now.value));
const clockText = computed(() => formatTaipeiClock(now.value));
const autoPollEnabled = ref(taipeiMarketPhase(new Date()).shouldAutoPoll);
const userToggledPoll = ref(false);

const stockIndexItems = shallowRef([]);
const entrySignalsMap = shallowRef({});
const entrySignalsAsOf = ref("");
const manifest = shallowRef(null);
const risingItems = shallowRef([]);
const highRiskItems = shallowRef([]);
const postCloseLoaded = ref(false);
const watchlistIds = ref([]);
const watchBusy = ref(false);

const searchInput = ref("");
const spotlightKey = ref("tse_2330");
const quotesMap = shallowRef({});
const taiexChart = shallowRef(null);
const spotlightChart = shallowRef(null);
const marketBoard = shallowRef(null);

const refreshingAll = ref(false);
const chartLoading = ref(false);
const boardLoading = ref(false);
const quoteError = ref("");
const chartError = ref("");
const boardError = ref("");
const notice = ref("");

const activeMonitorTab = ref("bellwether");
const monitorSort = ref("default");
const boardMarketFilter = ref("all");
const sectorsExpanded = ref(false);
const expandedRanks = reactive({
  gainers: false,
  decliners: false,
  active_value: false,
  active_volume: false,
});

let clockTimer = null;
let pollTimer = null;
let noticeTimer = null;
let lastManualRefreshAt = 0;
let lastChartFetchAt = 0;
let lastBoardFetchAt = 0;
let quotesController = null;
let chartController = null;
let boardController = null;
let chartSeq = 0;
let unmounted = false;
let initializing = true;

function clearNotice() {
  if (noticeTimer != null) {
    window.clearTimeout(noticeTimer);
    noticeTimer = null;
  }
  notice.value = "";
}

function showNotice(message, ttlMs = 3500) {
  clearNotice();
  if (!message) return;
  notice.value = message;
  if (ttlMs > 0) {
    noticeTimer = window.setTimeout(() => {
      noticeTimer = null;
      if (!unmounted) notice.value = "";
    }, ttlMs);
  }
}

function formatLotsNumber(value) {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return "—";
  const num = Number(value);
  return Number.isFinite(num) ? Math.round(num).toLocaleString("zh-TW") : "—";
}

function effectivePrice(quote) {
  if (!quote) return null;
  return quote.price ?? quote.indicative_price ?? null;
}

function readLocalWatchlist() {
  try {
    const raw = localStorage.getItem(WATCHLIST_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return Array.from(
      new Set(
        parsed
          .map((item) => normalizeIntradayStockId(item?.stock_id || item))
          .filter((id) => id && id !== "t00" && id !== "o00"),
      ),
    );
  } catch {
    return [];
  }
}

function writeLocalWatchlist(ids) {
  try {
    localStorage.setItem(WATCHLIST_KEY, JSON.stringify(ids.map((stock_id) => ({ stock_id }))));
  } catch {
    // Ignore storage quota / privacy mode errors cleanly.
  }
}

function resolveKeyForStockId(stockId, explicitMarket = "") {
  const id = normalizeIntradayStockId(stockId);
  if (!id) return "";
  if (id === "t00") return "tse_t00";
  if (id === "o00") return "otc_o00";
  const fromIndex = stockSymbolKey(stockIndexItems.value, id, explicitMarket);
  if (fromIndex) return fromIndex;
  const known = KNOWN_MARKETS[id];
  if (known) return `${known === "twse" ? "tse" : "otc"}_${id}`;
  // Check market board rows if loaded
  const boardAll = [
    ...(marketBoard.value?.rankings?.twse?.gainers || []),
    ...(marketBoard.value?.rankings?.twse?.decliners || []),
    ...(marketBoard.value?.rankings?.twse?.active_value || []),
    ...(marketBoard.value?.rankings?.tpex?.gainers || []),
    ...(marketBoard.value?.rankings?.tpex?.decliners || []),
    ...(marketBoard.value?.rankings?.tpex?.active_value || []),
  ];
  const boardHit = boardAll.find((r) => r.stock_id === id);
  if (boardHit?.market) return `${boardHit.market === "twse" ? "tse" : "otc"}_${id}`;
  return "";
}

const taiexQuote = computed(() => quotesMap.value.tse_t00 || null);
const otcQuote = computed(() => quotesMap.value.otc_o00 || null);
const taiexRangePct = computed(() =>
  computeIntradayRangePosition(effectivePrice(taiexQuote.value), taiexQuote.value?.low, taiexQuote.value?.high),
);
const otcRangePct = computed(() =>
  computeIntradayRangePosition(effectivePrice(otcQuote.value), otcQuote.value?.low, otcQuote.value?.high),
);

const breadth = computed(() => marketBoard.value?.breadth || null);
const breadthShare = computed(() => {
  const b = breadth.value;
  if (!b) return { up: 0, flat: 0, down: 0 };
  const total = Math.max(1, (b.advancers || 0) + (b.unchanged || 0) + (b.decliners || 0));
  return {
    up: Math.round(((b.advancers || 0) / total) * 1000) / 10,
    flat: Math.round(((b.unchanged || 0) / total) * 1000) / 10,
    down: Math.round(((b.decliners || 0) / total) * 1000) / 10,
  };
});

const spotlightParts = computed(() => {
  const [ex, code] = String(spotlightKey.value || "tse_2330").split("_");
  return { ex: ex || "tse", code: code || "2330" };
});
const spotlightStockId = computed(() => spotlightParts.value.code);
const spotlightIsIndex = computed(() => spotlightStockId.value === "t00" || spotlightStockId.value === "o00");
const spotlightQuote = computed(() => quotesMap.value[spotlightKey.value] || null);
const spotlightEffectivePrice = computed(() => effectivePrice(spotlightQuote.value));
const manifestKlineDate = computed(() => resolveManifestKlineDate(manifest.value));
const postCloseStrategyDate = computed(() => normalizeIsoDate(entrySignalsAsOf.value));
const isPostCloseStrategyHistorical = computed(() => Boolean(
  manifestKlineDate.value && postCloseStrategyDate.value && manifestKlineDate.value > postCloseStrategyDate.value,
));
const strategyDateContext = computed(() => ({
  latestKlineDate: manifestKlineDate.value,
  payloadAsOf: entrySignalsAsOf.value || null,
}));
const spotlightSignal = computed(() =>
  spotlightIsIndex.value ? null : (entrySignalsMap.value[spotlightStockId.value] || null),
);
const spotlightStrategyStatus = computed(() =>
  spotlightIsIndex.value
    ? { state: "none", label: "", tone: "flat", buyRange: null, riskStop: null, targets: [], isHistorical: false, strategyDate: null, latestKlineDate: null }
    : evaluateStrategyPriceStatus(spotlightEffectivePrice.value, spotlightSignal.value, strategyDateContext.value),
);
const spotlightStrategyDetail = computed(() => {
  const status = spotlightStrategyStatus.value;
  if (status.state === "not_executable" && spotlightSignal.value && !status.isHistorical) {
    return describeWatchlistBlock(spotlightSignal.value, strategyDateContext.value).detailReason || status.detail || "";
  }
  return status.detail || "";
});
const spotlightMarketViewLabel = computed(() => {
  const mv = spotlightSignal.value?.strategy_validation?.market_view;
  return mv ? describeMarketView(mv).shortLabel : "—";
});
const spotlightStrategyDateLabel = computed(() => {
  const status = spotlightStrategyStatus.value;
  if (!spotlightSignal.value || status.state === "none") return "";
  if (status.isHistorical && status.strategyDate && status.latestKlineDate) {
    return `策略日 ${status.strategyDate} · K 線 ${status.latestKlineDate}`;
  }
  const sDate = status.strategyDate || normalizeIsoDate(spotlightSignal.value?.as_of) || postCloseStrategyDate.value;
  return sDate ? `策略日 ${sDate}` : "";
});
const spotlightDisplayCode = computed(() => {
  if (spotlightStockId.value === "t00") return "TAIEX";
  if (spotlightStockId.value === "o00") return "TPEx";
  return spotlightStockId.value;
});
const spotlightDisplayName = computed(() => {
  if (spotlightQuote.value?.name) return spotlightQuote.value.name;
  if (spotlightStockId.value === "t00") return "加權股價指數";
  if (spotlightStockId.value === "o00") return "櫃買指數";
  const idx = stockIndexItems.value.find((it) => String(it.stock_id) === spotlightStockId.value);
  return idx?.name || spotlightSignal.value?.name || "";
});
const spotlightMarketLabel = computed(() => {
  if (spotlightIsIndex.value) return "大盤指數";
  return spotlightParts.value.ex === "otc" ? "上櫃" : "上市";
});
const spotlightTimestamp = computed(() => {
  const q = spotlightQuote.value;
  if (!q) return "—";
  if (q.trade_date && q.trade_time) return `${q.trade_date} ${q.trade_time}`;
  return q.trade_date || q.trade_time || "—";
});
const spotlightVolumeEstimate = computed(() =>
  estimateIntradayVolume(spotlightQuote.value?.volume_lots, now.value, spotlightQuote.value?.trade_date),
);
const activeSpotlightChart = computed(() => {
  if (spotlightChart.value?.symbol === spotlightKey.value) return spotlightChart.value;
  if (spotlightKey.value === "tse_t00" && taiexChart.value?.symbol === "tse_t00") return taiexChart.value;
  return null;
});
const spotlightChartEmptyMessage = computed(() =>
  spotlightKey.value === "otc_o00"
    ? "櫃買指數僅提供即時報價，無 5 分鐘走勢。"
    : "暫無 5 分鐘走勢資料。",
);
const vwapBiasPct = computed(() => {
  const price = spotlightEffectivePrice.value;
  const vwap = activeSpotlightChart.value?.vwap;
  if (!Number.isFinite(price) || !Number.isFinite(vwap) || vwap <= 0) return null;
  return Math.round(((price - vwap) / vwap) * 10000) / 100;
});
const isSpotlightWatched = computed(() => watchlistIds.value.includes(spotlightStockId.value));
const tradingViewUrl = computed(() => {
  const prefix = spotlightParts.value.ex === "otc" ? "TPEX" : "TWSE";
  return `https://www.tradingview.com/symbols/${prefix}-${encodeURIComponent(spotlightStockId.value)}/`;
});

const strategyFocusItems = computed(() => {
  const list = Object.values(entrySignalsMap.value || {});
  if (!list.length) return [];
  const ctx = strategyDateContext.value;
  return [...list]
    .filter((item) => normalizeIntradayStockId(item?.stock_id))
    .sort((a, b) => {
      const aAct = isWatchlistPlanExecutable(a, ctx) ? 1 : 0;
      const bAct = isWatchlistPlanExecutable(b, ctx) ? 1 : 0;
      if (aAct !== bAct) return bAct - aAct;
      return (b?.setup_score ?? -1) - (a?.setup_score ?? -1);
    })
    .slice(0, 24);
});

const monitorTabLists = computed(() => {
  const toEntries = (list) => {
    const out = [];
    const seen = new Set();
    for (const raw of list) {
      const id = normalizeIntradayStockId(typeof raw === "string" ? raw : raw?.stock_id);
      if (!id || id === "t00" || id === "o00" || seen.has(id)) continue;
      const key = typeof raw === "object" && raw?.key ? raw.key : resolveKeyForStockId(id, raw?.market);
      if (!key) continue;
      seen.add(id);
      const idx = stockIndexItems.value.find((it) => String(it.stock_id) === id);
      const sig = entrySignalsMap.value[id];
      out.push({
        key,
        stock_id: id,
        market: key.startsWith("otc_") ? "tpex" : "twse",
        name: (typeof raw === "object" && raw?.name) || idx?.name || sig?.name || id,
      });
      if (out.length >= MAX_MONITOR_SYMBOLS) break;
    }
    return out;
  };

  return {
    watchlist: toEntries(watchlistIds.value),
    bellwether: BELLWETHER_MONITOR,
    strategy: toEntries(strategyFocusItems.value),
    rising: toEntries(risingItems.value),
    high_risk: toEntries(highRiskItems.value),
  };
});

const monitorTabs = computed(() => [
  { key: "watchlist", label: "自選股", count: monitorTabLists.value.watchlist.length },
  { key: "bellwether", label: "權值股", count: monitorTabLists.value.bellwether.length },
  { key: "strategy", label: "策略焦點", count: monitorTabLists.value.strategy.length },
  { key: "rising", label: "飆風向上", count: monitorTabLists.value.rising.length },
  { key: "high_risk", label: "高危險", count: monitorTabLists.value.high_risk.length },
]);

const monitorRows = computed(() => {
  const entries = monitorTabLists.value[activeMonitorTab.value] || [];
  const ctx = strategyDateContext.value;
  return entries.map((entry) => {
    const q = quotesMap.value[entry.key] || null;
    const price = effectivePrice(q);
    const signal = entrySignalsMap.value[entry.stock_id] || null;
    return {
      ...entry,
      name: q?.name || entry.name,
      price,
      change: q?.change ?? null,
      change_pct: q?.change_pct ?? null,
      high: q?.high ?? null,
      low: q?.low ?? null,
      limit_state: q?.limit_state || null,
      volume_lots: q?.volume_lots ?? null,
      bid_ratio_pct: q?.bid_ratio_pct ?? null,
      rangePct: computeIntradayRangePosition(price, q?.low, q?.high),
      est: estimateIntradayVolume(q?.volume_lots, now.value, q?.trade_date),
      strategyStatus: evaluateStrategyPriceStatus(price, signal, ctx),
      valuationTier: signal?.valuation_tier || "",
    };
  });
});

const sortedMonitorRows = computed(() => {
  const rows = [...monitorRows.value];
  if (monitorSort.value === "change_desc") {
    return rows.sort((a, b) => (b.change_pct ?? -999) - (a.change_pct ?? -999));
  }
  if (monitorSort.value === "change_asc") {
    return rows.sort((a, b) => (a.change_pct ?? 999) - (b.change_pct ?? 999));
  }
  if (monitorSort.value === "volume_desc") {
    return rows.sort((a, b) => (b.volume_lots ?? -1) - (a.volume_lots ?? -1));
  }
  if (monitorSort.value === "bid_desc") {
    return rows.sort((a, b) => (b.bid_ratio_pct ?? -1) - (a.bid_ratio_pct ?? -1));
  }
  return rows;
});

const boardSnapshotLabel = computed(() => ({
  session: "盤中快照",
  today: "今日收盤",
  historical: "最近交易日",
  unavailable: "日期未確認",
}[snapshotState(marketBoard.value?.as_of, now.value)]));

const boardDegradedSources = computed(() => {
  const src = marketBoard.value?.sources;
  if (!src) return [];
  const out = [];
  if (src.twse && src.twse.status !== "ok") out.push("上市");
  if (src.tpex && src.tpex.status !== "ok") out.push("上櫃");
  return out;
});

const hasHiddenSectors = computed(() => (marketBoard.value?.sectors?.length || 0) > 14);
const visibleSectors = computed(() => {
  const list = marketBoard.value?.sectors || [];
  if (sectorsExpanded.value || list.length <= 14) return list;
  return [...list.slice(0, 6), ...list.slice(-6)];
});

function allRankRows(categoryKey) {
  return marketBoard.value?.rankings?.[boardMarketFilter.value]?.[categoryKey] || [];
}

function visibleRankRows(categoryKey) {
  const rows = allRankRows(categoryKey);
  return expandedRanks[categoryKey] ? rows : rows.slice(0, 10);
}

function formatRankMetric(categoryKey, row) {
  if (categoryKey === "active_value") {
    if (row.trade_amount_billion != null) return formatBillionTwd(row.trade_amount_billion, 2);
    return formatRankNumber(row.trade_amount, 0);
  }
  if (categoryKey === "active_volume") {
    return formatLots(row.volume_lots);
  }
  return formatSignedPct(row.change_pct);
}

function sectorToneClass(pct) {
  if (!Number.isFinite(pct) || pct === 0) return "sector-flat";
  if (pct >= 1.5) return "sector-strong-up";
  if (pct > 0) return "sector-up";
  if (pct <= -1.5) return "sector-strong-down";
  return "sector-down";
}

function collectBatchSymbols() {
  const ordered = [
    "tse_t00",
    "otc_o00",
    spotlightKey.value,
    ...BELLWETHER_CHIPS.map((c) => c.key),
    ...(monitorTabLists.value[activeMonitorTab.value] || []).map((e) => e.key),
  ];
  const unique = [];
  const seen = new Set();
  for (const sym of ordered) {
    if (sym && !seen.has(sym)) {
      seen.add(sym);
      unique.push(sym);
      if (unique.length >= 40) break;
    }
  }
  return unique;
}

async function fetchQuotesBatch(extraSymbols = []) {
  if (unmounted) return;
  const prioritized = [
    "tse_t00",
    "otc_o00",
    spotlightKey.value,
    ...extraSymbols,
    ...collectBatchSymbols(),
  ].filter(Boolean);
  const symbols = Array.from(new Set(prioritized)).slice(0, 40);
  if (!symbols.length) return;
  quotesController?.abort();
  quotesController = new AbortController();
  try {
    const url = `/intraday/quotes?symbols=${encodeURIComponent(symbols.join(","))}`;
    const res = await fetch(url, { cache: "default", signal: quotesController.signal });
    const ct = res.headers.get("content-type") || "";
    if (!res.ok) throw new Error(`報價服務回應 HTTP ${res.status}`);
    if (!ct.includes("application/json")) throw new Error("報價端點回傳非 JSON");
    const payload = await res.json();
    if (unmounted) return;
    if (payload?.quotes && typeof payload.quotes === "object") {
      quotesMap.value = { ...quotesMap.value, ...payload.quotes };
      quoteError.value = "";
    }
  } catch (err) {
    if (!unmounted && err?.name !== "AbortError") {
      quoteError.value = `即時報價暫時無法更新：${err?.message || "連線異常"}`;
    }
  }
}

async function fetchChartFor(symbolKey, targetRef) {
  if (unmounted) return;
  if (!symbolKey || symbolKey === "otc_o00") {
    if (targetRef === spotlightChart) {
      spotlightChart.value = null;
      chartError.value = "";
      chartLoading.value = false;
    }
    return;
  }
  const isSpotlight = targetRef === spotlightChart;
  const seq = isSpotlight ? ++chartSeq : 0;
  if (isSpotlight) {
    chartController?.abort();
    chartController = new AbortController();
    chartLoading.value = true;
    chartError.value = "";
  }
  try {
    const res = await fetch(`/intraday/chart?symbol=${encodeURIComponent(symbolKey)}`, {
      cache: "default",
      signal: isSpotlight ? chartController.signal : undefined,
    });
    const ct = res.headers.get("content-type") || "";
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    if (!ct.includes("application/json")) throw new Error("走勢端點回傳非 JSON");
    const data = await res.json();
    if (unmounted || (isSpotlight && seq !== chartSeq)) return;
    targetRef.value = data;
    if (symbolKey === "tse_t00") taiexChart.value = data;
    lastChartFetchAt = Date.now();
  } catch (err) {
    if (!unmounted && err?.name !== "AbortError" && (!isSpotlight || seq === chartSeq)) {
      if (isSpotlight) chartError.value = `5 分走勢暫時無法取得：${err?.message || "連線異常"}`;
    }
  } finally {
    if (!unmounted && isSpotlight && seq === chartSeq) chartLoading.value = false;
  }
}

async function fetchMarketBoard() {
  if (unmounted) return;
  boardController?.abort();
  boardController = new AbortController();
  boardLoading.value = true;
  boardError.value = "";
  try {
    const res = await fetch("/intraday/market-board", { cache: "default", signal: boardController.signal });
    const ct = res.headers.get("content-type") || "";
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    if (!ct.includes("application/json")) throw new Error("排行端點回傳非 JSON");
    const data = await res.json();
    if (unmounted) return;
    marketBoard.value = data;
    lastBoardFetchAt = Date.now();
  } catch (err) {
    if (!unmounted && err?.name !== "AbortError") {
      boardError.value = `上市櫃公開排行暫時無法更新：${err?.message || "連線異常"}`;
    }
  } finally {
    if (!unmounted) boardLoading.value = false;
  }
}

async function loadWatchlist() {
  if (isStaticApiMode) {
    watchlistIds.value = readLocalWatchlist();
    return;
  }
  try {
    const data = await cachedFetch("/api/watchlist", () => fetchJson("/api/watchlist"));
    if (unmounted) return;
    const fromApi = (data?.items || [])
      .map((item) => normalizeIntradayStockId(item?.stock_id))
      .filter((id) => id && id !== "t00" && id !== "o00");
    watchlistIds.value = fromApi.length ? fromApi : readLocalWatchlist();
  } catch {
    if (!unmounted) watchlistIds.value = readLocalWatchlist();
  }
}

async function loadPostCloseContext() {
  const [indexRes, signalsRes, risingRes, highRiskRes, manifestRes] = await Promise.allSettled([
    cachedFetch("/api/market/stock-index", () => fetchJson("/api/market/stock-index")),
    cachedFetch("/api/market/entry-signals?limit=5000", () => fetchJson("/api/market/entry-signals?limit=5000")),
    cachedFetch("/api/screen/rising?min_volume=1000", () => fetchJson("/api/screen/rising?min_volume=1000")),
    cachedFetch(
      "/api/screen/high-risk?lookback=5&rise_threshold=10&min_volume=1000",
      () => fetchJson("/api/screen/high-risk?lookback=5&rise_threshold=10&min_volume=1000"),
    ),
    fetchStaticManifest(),
  ]);
  if (unmounted) return;
  if (indexRes.status === "fulfilled" && Array.isArray(indexRes.value?.items)) {
    stockIndexItems.value = indexRes.value.items;
  }
  if (signalsRes.status === "fulfilled" && Array.isArray(signalsRes.value?.items)) {
    entrySignalsAsOf.value = signalsRes.value?.as_of || "";
    entrySignalsMap.value = Object.fromEntries(
      signalsRes.value.items.map((item) => [String(item.stock_id), item]),
    );
  }
  if (risingRes.status === "fulfilled" && Array.isArray(risingRes.value?.items)) {
    risingItems.value = risingRes.value.items;
  }
  if (highRiskRes.status === "fulfilled" && Array.isArray(highRiskRes.value?.items)) {
    highRiskItems.value = highRiskRes.value.items;
  }
  if (manifestRes.status === "fulfilled" && manifestRes.value) {
    manifest.value = manifestRes.value;
  }
  await loadWatchlist();
  if (unmounted) return;
  if (watchlistIds.value.length > 0 && activeMonitorTab.value === "bellwether") {
    activeMonitorTab.value = "watchlist";
  }
  postCloseLoaded.value = true;
}

async function selectSymbolKey(key, { scroll = false } = {}) {
  if (!key) return;
  spotlightKey.value = key;
  spotlightChart.value = key === "tse_t00" && taiexChart.value?.symbol === "tse_t00" ? taiexChart.value : null;
  chartError.value = "";
  const [, code] = key.split("_");
  searchInput.value = code === "t00" || code === "o00" ? "" : code;
  if (code !== "t00" && code !== "o00") {
    router.replace({ path: "/intraday", query: { stock_id: code } });
  } else {
    router.replace({ path: "/intraday", query: {} });
  }
  if (scroll && spotlightSection.value) {
    spotlightSection.value.scrollIntoView({ behavior: "smooth", block: "start" });
  }
  await Promise.all([
    fetchQuotesBatch([key]),
    fetchChartFor(key, spotlightChart),
  ]);
}

async function selectStockById(stockId, explicitMarket = "", { scroll = false } = {}) {
  const id = normalizeIntradayStockId(stockId);
  if (!id) {
    showNotice("請輸入有效的台股代號（例如 2330、8358、0050）。");
    return;
  }
  clearNotice();
  const resolved = resolveKeyForStockId(id, explicitMarket);
  if (resolved) {
    await selectSymbolKey(resolved, { scroll });
    return;
  }
  // Probe both TWSE and TPEx via MIS in one call when an ETF or newly listed stock isn't in stock-index yet.
  const tseKey = `tse_${id}`;
  const otcKey = `otc_${id}`;
  await fetchQuotesBatch([tseKey, otcKey]);
  if (unmounted) return;
  const hitKey = quotesMap.value[tseKey]?.price != null || quotesMap.value[tseKey]?.prev_close != null
    ? tseKey
    : (quotesMap.value[otcKey]?.price != null || quotesMap.value[otcKey]?.prev_close != null ? otcKey : tseKey);
  await selectSymbolKey(hitKey, { scroll });
}

function submitSearch() {
  const trimmed = normalizeIntradayStockId(searchInput.value);
  if (trimmed) {
    selectStockById(trimmed);
    return;
  }
  if (searchRef.value?.submit() === false) {
    showNotice("請輸入完整代號或從下拉建議中選擇標的。");
  }
}

function onSearchSelect(item) {
  if (!item?.stock_id) return;
  selectStockById(item.stock_id, item.market || "");
}

function selectMonitorRow(row) {
  selectSymbolKey(row.key, { scroll: true });
}

function selectBoardRow(row) {
  selectStockById(row.stock_id, row.market || "", { scroll: true });
}

async function toggleSpotlightWatch() {
  const id = spotlightStockId.value;
  if (!id || spotlightIsIndex.value || watchBusy.value) return;
  watchBusy.value = true;
  clearNotice();
  const already = watchlistIds.value.includes(id);
  try {
    if (isStaticApiMode) {
      const next = already
        ? watchlistIds.value.filter((x) => x !== id)
        : [id, ...watchlistIds.value];
      writeLocalWatchlist(next);
      watchlistIds.value = next;
      showNotice(already ? `已從自選移除 ${id}` : `已加入自選 ${id}`);
    } else {
      const endpoint = already
        ? `/api/watchlist/remove?stock_id=${encodeURIComponent(id)}`
        : `/api/watchlist/add?stock_id=${encodeURIComponent(id)}`;
      await fetchJson(endpoint, { method: "POST" });
      if (unmounted) return;
      invalidate("/api/watchlist");
      await loadWatchlist();
      if (unmounted) return;
      showNotice(already ? `已從自選移除 ${id}` : `已加入自選 ${id}`);
    }
  } catch (err) {
    if (unmounted) return;
    // Fallback to local watchlist if backend DB has not loaded stock_basic for this ETF yet
    const next = already
      ? watchlistIds.value.filter((x) => x !== id)
      : [id, ...watchlistIds.value];
    writeLocalWatchlist(next);
    watchlistIds.value = next;
    showNotice(already ? `已移除 ${id}` : `已暫存 ${id} 至本機自選`, 4500);
  } finally {
    if (!unmounted) watchBusy.value = false;
  }
}

function toggleAutoPoll() {
  userToggledPoll.value = true;
  autoPollEnabled.value = !autoPollEnabled.value;
  clearNotice();
}

async function manualRefresh() {
  if (refreshingAll.value) return;
  const elapsed = Date.now() - lastManualRefreshAt;
  if (lastManualRefreshAt > 0 && elapsed < MANUAL_COOLDOWN_MS) {
    const wait = Math.ceil((MANUAL_COOLDOWN_MS - elapsed) / 1000);
    showNotice(`請 ${wait} 秒後再手動更新。`, 2500);
    return;
  }
  refreshingAll.value = true;
  clearNotice();
  lastManualRefreshAt = Date.now();
  try {
    const tasks = [
      fetchQuotesBatch(),
      fetchChartFor(spotlightKey.value, spotlightChart),
      fetchMarketBoard(),
    ];
    if (spotlightKey.value !== "tse_t00") {
      tasks.push(fetchChartFor("tse_t00", taiexChart));
    }
    await Promise.all(tasks);
  } finally {
    if (!unmounted) refreshingAll.value = false;
  }
}

watch(activeMonitorTab, () => {
  if (!initializing && !unmounted) fetchQuotesBatch();
});

watch(
  () => route.query.stock_id,
  (id) => {
    const norm = normalizeIntradayStockId(id);
    if (norm && norm !== spotlightStockId.value) {
      selectStockById(norm);
    }
  },
);

onMounted(async () => {
  const initialQueryId = normalizeIntradayStockId(route.query.stock_id);
  // Start fast live fetches immediately in parallel with post-close context.
  const postClosePromise = loadPostCloseContext();

  if (initialQueryId && initialQueryId !== "2330") {
    await postClosePromise;
    if (unmounted) return;
    const key = resolveKeyForStockId(initialQueryId) || `tse_${initialQueryId}`;
    spotlightKey.value = key;
    searchInput.value = initialQueryId === "t00" || initialQueryId === "o00" ? "" : initialQueryId;
  } else {
    searchInput.value = "2330";
  }

  await Promise.all([
    fetchQuotesBatch(),
    fetchChartFor("tse_t00", taiexChart),
    spotlightKey.value !== "tse_t00" ? fetchChartFor(spotlightKey.value, spotlightChart) : Promise.resolve(),
    fetchMarketBoard(),
  ]);
  if (unmounted) return;

  await postClosePromise;
  if (unmounted) return;
  initializing = false;
  // Re-batch quotes once watchlist & post-close focus tabs resolve.
  fetchQuotesBatch();

  clockTimer = window.setInterval(() => {
    now.value = new Date();
    if (!userToggledPoll.value) {
      autoPollEnabled.value = taipeiMarketPhase(now.value).shouldAutoPoll;
    }
  }, 1_000);

  pollTimer = window.setInterval(() => {
    if (!autoPollEnabled.value || document.visibilityState !== "visible") return;
    const t = Date.now();
    fetchQuotesBatch();
    if (t - lastChartFetchAt >= CHART_POLL_MS) {
      fetchChartFor(spotlightKey.value, spotlightChart);
      if (spotlightKey.value !== "tse_t00") fetchChartFor("tse_t00", taiexChart);
    }
    if (t - lastBoardFetchAt >= BOARD_POLL_MS) {
      fetchMarketBoard();
    }
  }, QUOTE_POLL_MS);
});

onUnmounted(() => {
  unmounted = true;
  clearNotice();
  if (clockTimer != null) window.clearInterval(clockTimer);
  if (pollTimer != null) window.clearInterval(pollTimer);
  clockTimer = null;
  pollTimer = null;
  quotesController?.abort();
  chartController?.abort();
  boardController?.abort();
});
</script>

<style scoped>
.intraday-cockpit {
  --tw-up: #d92d20;
  --tw-up-bg: rgba(217, 45, 32, 0.1);
  --tw-down: #15803d;
  --tw-down-bg: rgba(21, 128, 61, 0.1);
  --tw-flat: #48484d;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
}
.card {
  min-width: 0;
  padding: 1.05rem 1.2rem;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--card);
  box-shadow: var(--shadow);
  margin-bottom: 0;
}
.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
}
.num { font-variant-numeric: tabular-nums; }
.tw-up { color: var(--tw-up); }
.tw-down { color: var(--tw-down); }
.tw-flat { color: var(--tw-flat); }
.muted { color: var(--muted); }

/* 1. Command Bar */
.command-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem 1rem;
  flex-wrap: wrap;
  padding: 0.65rem 1rem;
}
.command-left {
  min-width: 0;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.6rem;
}
.phase-badge {
  display: inline-flex;
  align-items: center;
  gap: 0.38rem;
  padding: 0.22rem 0.62rem;
  border-radius: 999px;
  font-size: 0.76rem;
  font-weight: 700;
}
.phase-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
}
.phase-open, .phase-preopen, .phase-closing_auction {
  background: var(--tw-up-bg);
  color: var(--tw-up);
}
.phase-after_hours {
  background: var(--accent-weak);
  color: var(--accent);
}
.phase-closed, .phase-weekend {
  background: var(--panel);
  color: var(--text-2);
}
.clock-chip {
  font-size: 0.82rem;
  font-weight: 600;
  color: var(--text-2);
}
.command-controls {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  flex-wrap: wrap;
}
.toggle-btn, .secondary-btn, .watch-toggle-btn {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  padding: 0.44rem 0.8rem;
  border: 1px solid var(--border-strong);
  border-radius: 9px;
  background: var(--card);
  color: var(--text);
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
}
.toggle-btn:hover, .secondary-btn:hover, .watch-toggle-btn:hover:not(:disabled) {
  background: var(--panel);
}
.toggle-btn.active {
  border-color: var(--accent);
  background: var(--accent-weak);
  color: var(--accent);
}
.toggle-btn.active:hover {
  background: rgba(0, 113, 227, 0.16);
}
.poll-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--muted);
  transition: background 0.15s;
}
.poll-dot.on {
  background: var(--tw-down);
}
.primary-btn {
  padding: 0.44rem 0.9rem;
  border: 1px solid transparent;
  border-radius: 9px;
  background: var(--accent);
  color: #ffffff;
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
}
.primary-btn:hover:not(:disabled) { background: var(--accent-hover); }
.primary-btn:disabled, .watch-toggle-btn:disabled { opacity: 0.55; cursor: not-allowed; }

.banner {
  margin: 0;
  padding: 0.55rem 0.85rem;
  border-radius: 10px;
  font-size: 0.8rem;
}
.banner-info {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.6rem;
  background: var(--accent-weak);
  color: var(--accent);
}
.banner-close {
  padding: 0.05rem 0.4rem;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: inherit;
  font-size: 1rem;
  line-height: 1;
  cursor: pointer;
}
.banner-close:hover {
  background: rgba(0, 113, 227, 0.14);
}
.banner-error { background: var(--tw-up-bg); color: var(--tw-up); }

/* 2. Market Pulse Grid */
.pulse-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 0.85rem;
}
.pulse-card {
  display: flex;
  flex-direction: column;
  gap: 0.55rem;
}
.pulse-clickable {
  cursor: pointer;
  transition: border-color 0.15s, box-shadow 0.15s;
}
.pulse-clickable:hover { border-color: var(--accent); }
.pulse-clickable.selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px rgba(0, 113, 227, 0.15), var(--shadow);
}
.pulse-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.5rem;
}
.pulse-title-inline {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  min-width: 0;
}
.pulse-head h3 {
  margin: 0;
  font-size: 0.96rem;
  font-weight: 700;
}
.pulse-time {
  font-size: 0.75rem;
  color: var(--muted);
  white-space: nowrap;
}
.pulse-price-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 0.5rem;
  flex-wrap: wrap;
}
.pulse-price {
  font-size: 1.55rem;
  line-height: 1.1;
  letter-spacing: -0.02em;
}
.pulse-delta {
  display: flex;
  gap: 0.35rem;
  font-size: 0.85rem;
  font-weight: 700;
}
.otc-metrics {
  margin: 0;
  min-height: 56px;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  align-items: center;
  gap: 0.4rem 0.75rem;
  padding: 0.55rem 0.75rem;
  border-radius: 10px;
  background: var(--panel);
}
.otc-metrics div {
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
}
.otc-metrics dt { font-size: 0.75rem; color: var(--muted); }
.otc-metrics dd { margin: 0; font-size: 0.88rem; font-weight: 700; }

.mini-range {
  display: grid;
  grid-template-columns: auto 1fr auto;
  align-items: center;
  gap: 0.45rem;
  font-size: 0.75rem;
  color: var(--muted);
}
.range-track {
  position: relative;
  height: 5px;
  border-radius: 999px;
  background: var(--panel-2);
}
.range-dot {
  position: absolute;
  top: 50%;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--accent);
  border: 1.5px solid #ffffff;
  transform: translate(-50%, -50%);
}

/* Breadth */
.breadth-summary {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 0.5rem;
}
.breadth-label {
  display: block;
  font-size: 0.75rem;
  color: var(--muted);
}
.breadth-turnover {
  font-size: 1.38rem;
}
.limit-counts {
  display: flex;
  gap: 0.35rem;
}
.limit-pill {
  display: inline-block;
  padding: 0.12rem 0.44rem;
  border-radius: 6px;
  font-size: 0.75rem;
  font-weight: 700;
}
.limit-up-pill { background: var(--tw-up); color: #ffffff; }
.limit-down-pill { background: var(--tw-down); color: #ffffff; }
.breadth-bar {
  height: 10px;
  border-radius: 999px;
  overflow: hidden;
  display: flex;
  background: var(--panel-2);
}
.breadth-up { background: var(--tw-up); }
.breadth-flat { background: #cbd5e1; }
.breadth-down { background: var(--tw-down); }
.breadth-legend {
  display: flex;
  justify-content: space-between;
  font-size: 0.8rem;
}
.pulse-empty {
  padding: 1.2rem 0.5rem;
  color: var(--muted);
  font-size: 0.82rem;
  text-align: center;
}

/* Bellwether Strip */
.bellwether-strip {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 0.55rem;
}
.bellwether-chip {
  min-width: 0;
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 0.14rem 0.4rem;
  align-items: baseline;
  padding: 0.55rem 0.7rem;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--card);
  color: var(--text);
  text-align: left;
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s;
}
.bellwether-chip:hover {
  border-color: var(--accent);
  background: var(--card);
}
.bellwether-chip.active {
  border-color: var(--accent);
  background: var(--accent-weak);
}
.chip-id { font-size: 0.75rem; font-weight: 700; color: var(--muted); }
.chip-name {
  font-size: 0.78rem;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.chip-price { font-size: 0.9rem; }
.chip-pct { font-size: 0.8rem; font-weight: 700; text-align: right; }

/* 3. Spotlight Cockpit */
.spotlight-card {
  display: flex;
  flex-direction: column;
  gap: 0.95rem;
}
.spotlight-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  flex-wrap: wrap;
}
.spotlight-search-wrap {
  flex: 1 1 320px;
  max-width: 500px;
}
.search-form {
  display: flex;
  gap: 0.5rem;
  align-items: center;
}
.search-form :deep(.stock-search) {
  flex: 1 1 auto;
}
.spotlight-actions {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  flex-wrap: wrap;
}
.watch-toggle-btn.watched {
  border-color: #d97706;
  background: rgba(245, 158, 11, 0.12);
  color: #b45309;
}
.watch-toggle-btn.watched:hover:not(:disabled) {
  background: rgba(245, 158, 11, 0.2);
}
.action-link {
  display: inline-block;
  padding: 0.44rem 0.8rem;
  border: 1px solid var(--border-strong);
  border-radius: 9px;
  text-decoration: none;
  color: var(--accent);
  font-size: 0.8rem;
  font-weight: 600;
}
.action-link:hover { background: var(--accent-weak); }
.action-link-subtle {
  color: var(--text-2);
  border-color: var(--border);
}
.action-link-subtle:hover {
  color: var(--accent);
  background: var(--panel);
}

.spotlight-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) minmax(0, 1fr);
  gap: 1rem;
  align-items: start;
}
.spotlight-grid.is-index {
  grid-template-columns: minmax(0, 1fr);
}
.spotlight-main, .spotlight-side {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 0.8rem;
}
.quote-hero {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: 0.8rem;
  flex-wrap: wrap;
  padding-bottom: 0.65rem;
  border-bottom: 1px solid var(--border);
}
.quote-title-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.45rem;
}
.hero-symbol { font-size: 1.38rem; letter-spacing: -0.01em; }
.hero-name { font-size: 1.1rem; font-weight: 600; color: var(--text-2); }
.market-tag, .tag-neutral {
  padding: 0.14rem 0.48rem;
  border-radius: 6px;
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.75rem;
  font-weight: 700;
}
.quote-subline {
  margin-top: 0.28rem;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.55rem;
  font-size: 0.76rem;
  color: var(--muted);
}
.subline-sector {
  padding: 0.08rem 0.45rem;
  border-radius: 6px;
  background: var(--panel);
  color: var(--text-2);
}
.hero-price-block {
  display: flex;
  align-items: baseline;
  gap: 0.55rem;
}
.hero-price {
  font-size: 2rem;
  line-height: 1;
  letter-spacing: -0.02em;
}
.hero-delta {
  display: flex;
  gap: 0.3rem;
  font-size: 0.96rem;
  font-weight: 700;
}

.kpi-strip {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 0.5rem;
}
.kpi-item {
  min-width: 0;
  padding: 0.5rem 0.68rem;
  border-radius: 10px;
  background: var(--panel);
  display: flex;
  flex-direction: column;
  gap: 0.16rem;
}
.kpi-item > span {
  font-size: 0.75rem;
  color: var(--muted);
}
.kpi-item > strong {
  font-size: 0.88rem;
  color: var(--text);
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.28rem;
}
.kpi-sep { color: var(--muted); font-weight: 400; }
.kpi-est { font-size: 0.75rem; font-weight: 600; color: var(--text-2); }

/* Strategy Check Panel */
.strategy-check-panel {
  padding: 0.85rem 0.9rem;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--card);
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
}
.strategy-check-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 0.5rem;
}
.strategy-check-head h4 { margin: 0; font-size: 0.9rem; }
.strategy-ref-date {
  display: block;
  margin-top: 0.14rem;
  font-size: 0.75rem;
  color: var(--muted);
}
.status-pill {
  display: inline-block;
  padding: 0.18rem 0.54rem;
  border-radius: 999px;
  font-size: 0.75rem;
  font-weight: 700;
  white-space: nowrap;
}
.pill-up { background: var(--tw-up-bg); color: var(--tw-up); }
.pill-down { background: var(--tw-down-bg); color: var(--tw-down); }
.pill-warn { background: var(--warn-weak); color: var(--warn); }
.pill-flat { background: var(--panel); color: var(--text-2); }

.strategy-detail {
  margin: 0;
  font-size: 0.8rem;
  color: var(--text-2);
  line-height: 1.45;
}
.strategy-detail.stale {
  padding: 0.48rem 0.62rem;
  border-radius: 8px;
  background: var(--warn-weak);
  color: var(--warn);
}
.strategy-stale-note {
  margin: 0 0 0.75rem;
  padding: 0.5rem 0.72rem;
  border-left: 3px solid var(--warn);
  border-radius: 8px;
  background: var(--warn-weak);
  color: var(--warn);
  font-size: 0.78rem;
  line-height: 1.45;
}
.strategy-levels {
  margin: 0;
  padding: 0.58rem 0.7rem;
  border-radius: 9px;
  background: var(--panel);
  display: flex;
  flex-direction: column;
  gap: 0.32rem;
}
.strategy-levels div {
  display: flex;
  justify-content: space-between;
  font-size: 0.82rem;
}
.strategy-levels dt { color: var(--muted); }
.strategy-levels dd { margin: 0; font-weight: 700; }
.strategy-meta-grid {
  margin: 0;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.45rem 0.6rem;
}
.strategy-meta-grid div {
  padding: 0.42rem 0.55rem;
  border-radius: 8px;
  background: var(--panel);
}
.strategy-meta-grid dt { font-size: 0.75rem; color: var(--muted); }
.strategy-meta-grid dd { margin: 0.1rem 0 0; font-size: 0.84rem; font-weight: 700; }
.strategy-meta-fold {
  margin: 0;
}
.fold-summary-label {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
}
.fold-summary-tag {
  padding: 0.06rem 0.42rem;
  border-radius: 6px;
  background: var(--panel-2);
  color: var(--text-2);
  font-size: 0.75rem;
  font-weight: 600;
}
.risk-note {
  margin: 0;
  padding: 0.45rem 0.6rem;
  border-radius: 8px;
  background: var(--warn-weak);
  color: var(--warn);
  font-size: 0.78rem;
  line-height: 1.45;
}
.strategy-empty {
  margin: 0;
  font-size: 0.8rem;
  color: var(--muted);
  line-height: 1.45;
}

/* 4. Monitor Table */
.section-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  flex-wrap: wrap;
  margin-bottom: 0.7rem;
}
.section-head h3 { margin: 0; font-size: 1.02rem; }
.sort-control {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  font-size: 0.8rem;
  color: var(--text-2);
}
.sort-control select {
  padding: 0.35rem 0.55rem;
  border: 1px solid var(--border-strong);
  border-radius: 8px;
  background: var(--card);
  color: var(--text);
  font-size: 0.8rem;
}
.tab-strip {
  display: flex;
  gap: 0.4rem;
  flex-wrap: wrap;
  margin-bottom: 0.75rem;
}
.tab-btn {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding: 0.4rem 0.76rem;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
}
.tab-btn:hover {
  background: var(--panel-2);
}
.tab-btn.active {
  border-color: var(--accent);
  background: var(--accent);
  color: #ffffff;
}
.tab-btn.active:hover {
  background: var(--accent-hover);
}
.tab-count {
  padding: 0.04rem 0.38rem;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.08);
  font-size: 0.75rem;
}
.tab-btn.active .tab-count { background: rgba(255, 255, 255, 0.22); }

.empty-monitor {
  padding: 1.4rem 1rem;
  border-radius: 10px;
  background: var(--panel);
  color: var(--muted);
  font-size: 0.84rem;
  text-align: center;
}
.empty-monitor p { margin: 0; }
.empty-monitor a { color: var(--accent); }

.table-wrap {
  width: 100%;
  overflow-x: auto;
}
.monitor-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.84rem;
  font-variant-numeric: tabular-nums;
}
.monitor-table th {
  padding: 0.55rem 0.65rem;
  border-bottom: 1px solid var(--border-strong);
  color: var(--muted);
  font-size: 0.76rem;
  font-weight: 700;
  text-align: left;
  white-space: nowrap;
}
.monitor-table th.num, .monitor-table td.num { text-align: right; }
.monitor-table tbody tr {
  border-bottom: 1px solid var(--border);
  cursor: pointer;
  transition: background 0.12s;
}
.monitor-table tbody tr:hover { background: var(--panel); }
.monitor-table tbody tr.active { background: var(--accent-weak); }
.monitor-table tbody tr:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: -2px;
}
.monitor-table td {
  padding: 0.56rem 0.65rem;
  white-space: nowrap;
}
.cell-stock {
  display: flex;
  align-items: center;
  gap: 0.42rem;
}
.row-name { color: var(--text-2); }
.mini-mkt {
  padding: 0.08rem 0.34rem;
  border-radius: 4px;
  background: var(--panel);
  color: var(--muted);
  font-size: 0.75rem;
  font-weight: 700;
}
.delta-main { font-weight: 700; }
.delta-sub, .vol-est {
  display: block;
  font-size: 0.75rem;
  color: var(--muted);
}
.cell-range { min-width: 86px; }
.table-range-wrap { width: 78px; }
.cell-bidratio {
  display: flex;
  align-items: center;
  gap: 0.42rem;
}
.mini-pressure {
  width: 56px;
  height: 6px;
  border-radius: 999px;
  overflow: hidden;
  background: var(--tw-down);
}
.mini-pressure-bid {
  height: 100%;
  background: var(--tw-up);
}
.bid-pct-text { font-size: 0.78rem; font-weight: 700; }

/* 5. Sector Heat + Rankings */
.rankings-title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.5rem 0.65rem;
}
.rankings-meta {
  font-size: 0.78rem;
  color: var(--muted);
}
.segment-group {
  display: inline-flex;
  padding: 0.18rem;
  border-radius: 10px;
  background: var(--panel);
  gap: 0.18rem;
}
.segment-btn {
  padding: 0.36rem 0.72rem;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--text-2);
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
}
.segment-btn:hover {
  background: rgba(0, 0, 0, 0.04);
}
.segment-btn.active {
  background: var(--card);
  color: var(--text);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.08);
}

.sector-block {
  margin-bottom: 0.9rem;
  padding: 0.7rem 0.85rem;
  border-radius: 12px;
  background: var(--panel);
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}
.sector-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.5rem;
}
.sector-title {
  font-size: 0.78rem;
  font-weight: 700;
  color: var(--muted);
}
.sector-toggle-btn {
  padding: 0.15rem 0.45rem;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--accent);
  font-size: 0.76rem;
  font-weight: 600;
  cursor: pointer;
}
.sector-toggle-btn:hover {
  background: var(--accent-weak);
}
.sector-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
}
.sector-pill {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding: 0.28rem 0.58rem;
  border-radius: 8px;
  font-size: 0.78rem;
}
.sector-strong-up { background: rgba(217, 45, 32, 0.16); color: #b91c1c; }
.sector-up { background: rgba(217, 45, 32, 0.08); color: var(--tw-up); }
.sector-flat { background: var(--card); color: var(--text-2); }
.sector-down { background: rgba(21, 128, 61, 0.08); color: var(--tw-down); }
.sector-strong-down { background: rgba(21, 128, 61, 0.16); color: #166534; }

.rank-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.85rem;
}
.rank-panel {
  min-width: 0;
  padding: 0.85rem 0.95rem;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--card);
}
.rank-panel-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 0.5rem;
  margin-bottom: 0.45rem;
}
.rank-panel-head h4 { margin: 0; font-size: 0.92rem; }
.rank-list {
  margin: 0;
  padding: 0;
  list-style: none;
}
.rank-list li {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.5rem;
  padding: 0.42rem 0;
  border-bottom: 1px solid var(--border);
  font-size: 0.82rem;
}
.rank-row-btn {
  min-width: 0;
  flex: 1 1 auto;
  display: flex;
  align-items: center;
  gap: 0.4rem;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--text);
  text-align: left;
  cursor: pointer;
}
.rank-row-btn:hover {
  background: transparent;
}
.rank-row-btn:hover .rank-name, .rank-row-btn:hover .rank-id {
  color: var(--accent);
}
.rank-idx {
  width: 1.35rem;
  color: var(--muted);
  font-size: 0.76rem;
  text-align: right;
  flex: 0 0 auto;
}
.rank-id { font-weight: 700; flex: 0 0 auto; }
.rank-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-2);
}
.rank-values {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: baseline;
  gap: 0.55rem;
}
.rank-price {
  color: var(--text-2);
  font-size: 0.8rem;
  font-weight: 600;
}
.rank-metric {
  flex: 0 0 auto;
  font-weight: 700;
  font-size: 0.82rem;
  min-width: 4.4rem;
  text-align: right;
}
.rank-empty {
  margin: 0.6rem 0;
  color: var(--muted);
  font-size: 0.8rem;
}
.expand-btn {
  margin-top: 0.55rem;
  padding: 0.15rem 0.35rem;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--accent);
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
}
.expand-btn:hover {
  background: var(--accent-weak);
}

/* 6. Collapsible Source Attribution */
.source-disclosure {
  margin: 0;
}
.source-note {
  margin: 0;
  font-size: 0.78rem;
  color: var(--muted);
  line-height: 1.6;
}
.source-note a { color: var(--accent); }

/* Responsive */
@media (max-width: 1180px) {
  .bellwether-strip { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 1040px) {
  .pulse-grid { grid-template-columns: 1fr; }
  .spotlight-grid { grid-template-columns: 1fr; }
  .rank-grid { grid-template-columns: 1fr; }
}
@media (max-width: 640px) {
  .card { padding: 0.9rem; }
  .bellwether-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .hero-price { font-size: 1.6rem; }
}
</style>
