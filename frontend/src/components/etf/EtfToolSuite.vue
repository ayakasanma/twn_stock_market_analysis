<template>
  <section class="etf-tool-suite">
    <div
      v-if="showReadinessBanner"
      class="etf-data-readiness"
      :class="`is-${toolkitReadiness.tone}`"
      :aria-busy="toolkitLoading"
      :role="toolkitError ? 'alert' : 'status'"
    >
      <LoaderCircle v-if="toolkitLoading" :size="17" class="is-spinning" aria-hidden="true" />
      <Database v-else :size="17" aria-hidden="true" />
      <span><strong>{{ toolkitReadiness.label }}</strong>{{ toolkitReadiness.detail }}</span>
      <button v-if="toolkitError" type="button" @click="emit('retry-toolkit')">重新載入</button>
    </div>

    <template v-if="mode === 'overview'">
      <header class="etf-tool-head">
        <div><h2>市場總覽</h2></div>
        <span class="etf-tool-date num"><Database :size="14" /> 資料日 {{ toolkit.as_of || recommendationDate || "整理中" }}</span>
      </header>
      <div class="etf-kpi-grid">
        <article><span>追蹤 ETF</span><strong class="num">{{ etfOptions.length }}</strong><small class="num">主動 {{ activeCount }} · 被動 {{ passiveCount }}</small></article>
        <article><span>持股可比較</span><strong class="num">{{ comparableCount }}</strong><small>至少兩個快照日</small></article>
        <article><span>價格績效可用</span><strong class="num">{{ performanceAvailableCount }}</strong><small>官方未調整收盤價</small></article>
        <article><span>配息紀錄</span><strong class="num">{{ dividendItems.length }}</strong><small class="num">{{ dividendCoverage }}</small></article>
      </div>

      <section class="etf-tool-card">
        <div class="etf-card-title etf-card-title--wrap">
          <h3>ETF 狀態一覽 <small class="etf-count-tag num">{{ filteredOverview.length }} 檔</small></h3>
          <div class="etf-overview-filters">
            <div class="etf-segmented-control etf-segmented-control--compact" role="group" aria-label="總覽 ETF 類型篩選">
              <button type="button" :aria-pressed="overviewTypeFilter === 'all'" @click="overviewTypeFilter = 'all'">全部類型</button>
              <button type="button" :aria-pressed="overviewTypeFilter === 'active'" @click="overviewTypeFilter = 'active'">主動</button>
              <button type="button" :aria-pressed="overviewTypeFilter === 'passive'" @click="overviewTypeFilter = 'passive'">被動</button>
            </div>
            <label><Search :size="15" /><input v-model.trim="overviewQuery" type="search" placeholder="搜尋代號、名稱或主題" /></label>
          </div>
        </div>
        <div class="etf-table-wrap">
          <table>
            <thead>
              <tr>
                <th :aria-sort="overviewAriaSort('etf_id')"><button type="button" class="etf-sort-btn" @click="toggleOverviewSort('etf_id')">ETF <span>{{ overviewSortGlyph('etf_id') }}</span></button></th>
                <th>類型</th>
                <th class="num-col" :aria-sort="overviewAriaSort('latest_close')"><button type="button" class="etf-sort-btn etf-sort-btn--right" @click="toggleOverviewSort('latest_close')">最新收盤 <span>{{ overviewSortGlyph('latest_close') }}</span></button></th>
                <th class="num-col" :aria-sort="overviewAriaSort('estimated_units_market_value_twd')" title="發行單位數 × 最新收盤價（非官方 NAV／AUM）"><button type="button" class="etf-sort-btn etf-sort-btn--right" @click="toggleOverviewSort('estimated_units_market_value_twd')">估算規模代理 <span>{{ overviewSortGlyph('estimated_units_market_value_twd') }}</span></button></th>
                <th class="num-col" :aria-sort="overviewAriaSort('trailing_cash_distribution_yield_pct')"><button type="button" class="etf-sort-btn etf-sort-btn--right" @click="toggleOverviewSort('trailing_cash_distribution_yield_pct')">近 12 月配息率 <span>{{ overviewSortGlyph('trailing_cash_distribution_yield_pct') }}</span></button></th>
                <th :aria-sort="overviewAriaSort('as_of')"><button type="button" class="etf-sort-btn" @click="toggleOverviewSort('as_of')">持股日 <span>{{ overviewSortGlyph('as_of') }}</span></button></th>
                <th class="num-col" :aria-sort="overviewAriaSort('holdings_count')"><button type="button" class="etf-sort-btn etf-sort-btn--right" @click="toggleOverviewSort('holdings_count')">持股數 <span>{{ overviewSortGlyph('holdings_count') }}</span></button></th>
                <th class="num-col" :aria-sort="overviewAriaSort('net_buy_value')"><button type="button" class="etf-sort-btn etf-sort-btn--right" @click="toggleOverviewSort('net_buy_value')">當期調整估值 <span>{{ overviewSortGlyph('net_buy_value') }}</span></button></th>
                <th>資料狀態</th>
                <th class="num-col">比較</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in displayedOverview" :key="item.etf_id">
                <td>
                  <button type="button" class="etf-link-button" @click="emit('open-etf', item.etf_id)">
                    <strong class="num">{{ item.etf_id }}</strong>
                    <span>{{ item.name }}</span>
                  </button>
                </td>
                <td>{{ item.is_active ? "主動" : "被動" }}</td>
                <td class="num-col num">{{ item.latest_close == null ? "—" : Number(item.latest_close).toFixed(2) }}</td>
                <td class="num-col num" title="發行單位數 × 最新收盤價（非官方 NAV／AUM）">{{ formatMoney(item.estimated_units_market_value_twd, { compact: true }) }}</td>
                <td class="num-col num" :title="item.dividendStatus.label">
                  <span v-if="item.dividendStatus.state === 'zero'" class="etf-zero-div-tag">無配息</span>
                  <span v-else-if="item.dividendStatus.state === 'paying'">{{ unsignedPercent(item.dividendStatus.yieldPct) }}</span>
                  <span v-else>—</span>
                </td>
                <td class="num">{{ item.as_of || "—" }}</td>
                <td class="num-col num">{{ item.holdings_count ?? "—" }}</td>
                <td class="num-col num" :class="metricTone(item.net_buy_value)">{{ formatMoney(item.net_buy_value, { compact: true }) }}</td>
                <td><span class="etf-status" :class="item.freshnessBadge.tone" :title="item.freshnessBadge.title || undefined">{{ item.freshnessBadge.label }}</span></td>
                <td class="num-col">
                  <button
                    type="button"
                    class="etf-row-compare-btn"
                    :class="{ 'is-added': comparisonIds.includes(item.etf_id) }"
                    :aria-pressed="comparisonIds.includes(item.etf_id)"
                    :aria-label="comparisonIds.includes(item.etf_id) ? `從比較清單移除 ${item.etf_id}` : `將 ${item.etf_id} 加入比較清單`"
                    :disabled="isCompareFull && !comparisonIds.includes(item.etf_id)"
                    :title="overviewCompareTitle(item.etf_id)"
                    @click="emit('toggle-compare', item.etf_id)"
                  >
                    <Star :size="14" :fill="comparisonIds.includes(item.etf_id) ? 'currentColor' : 'none'" aria-hidden="true" />
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <button v-if="filteredOverview.length > overviewLimit" type="button" class="etf-expand-btn" @click="showAllOverview = !showAllOverview">
          {{ showAllOverview ? "收合清單" : `展開更多（共 ${filteredOverview.length} 檔）` }}
        </button>
      </section>

      <div class="etf-overview-analytics">
        <section class="etf-tool-card">
          <div class="etf-card-title etf-card-title--wrap">
            <div><h3><ArrowLeftRight :size="17" /> 跨 ETF 經理人持股調整</h3><span>配置加減碼估值，非投資人申購／贖回</span></div>
            <div class="etf-ranking-controls">
              <label>回看<select v-model.number="rankingDaysLocal" @change="applyRankingFilters"><option :value="1">當日</option><option :value="5">5 日</option><option :value="20">20 日</option><option :value="60">60 日</option></select></label>
              <label class="etf-check-control"><input v-model="rankingOnlyActiveLocal" type="checkbox" @change="applyRankingFilters" /> 只看主動式</label>
            </div>
          </div>
          <div v-if="rankingError" class="etf-inline-alert" role="alert">
            <span>持股調整排行載入失敗（{{ rankingError }}）</span>
            <button type="button" @click="emit('retry-ranking')">重試</button>
          </div>
          <template v-else>
          <div class="etf-ranking-columns">
            <div>
              <h4 class="positive">調整增加</h4>
              <p v-if="!(ranking?.buys?.length)" class="etf-ranking-empty">{{ ranking?.message || "此回看區間內無調整增加標的。" }}</p>
              <div v-for="item in ranking?.buys?.slice(0, 8) || []" :key="`overview-buy-${item.stock_id}`" class="etf-ranking-entry">
                <div class="etf-ranking-row">
                  <div class="etf-ranking-stock">
                    <router-link :to="{ path: '/chart', query: { stock_id: item.stock_id } }" class="stock-link">
                      <strong class="num">{{ item.stock_id }}</strong> {{ item.stock_name }}
                    </router-link>
                    <small
                      class="etf-flow-meta num"
                      :title="formatExactSharesTooltip(item.total_change_shares, { signed: true }) || undefined"
                    >
                      {{ item.etf_count ?? (item.etfs?.length || 0) }} 檔 ETF · {{ formatLots(item.total_change_shares, { signed: true }) }}
                    </small>
                  </div>
                  <div class="etf-ranking-val">
                    <b class="num" :class="item.has_price === false || item.total_value == null ? 'neutral' : 'positive'">
                      {{ item.has_price === false || item.total_value == null ? "無收盤價" : formatMoney(item.total_value, { compact: true }) }}
                    </b>
                    <button
                      v-if="item.etfs?.length"
                      type="button"
                      class="etf-mini-toggle"
                      :aria-expanded="expandedFlowKey === `buy-${item.stock_id}`"
                      @click="toggleFlowBreakdown(`buy-${item.stock_id}`)"
                    >
                      明細
                    </button>
                  </div>
                </div>
                <ul v-if="expandedFlowKey === `buy-${item.stock_id}` && item.etfs?.length" class="etf-ranking-sublist num">
                  <li v-for="sub in item.etfs" :key="`buy-${item.stock_id}-${sub.etf_id}`">
                    <button type="button" class="etf-inline-code-btn" @click="emit('open-etf', sub.etf_id)">{{ sub.etf_id }}</button>
                    <span :title="formatExactSharesTooltip(sub.change_shares, { signed: true }) || undefined">{{ formatLots(sub.change_shares, { signed: true }) }}</span>
                    <b>{{ sub.value == null ? "無收盤價" : formatMoney(sub.value, { compact: true }) }}</b>
                  </li>
                </ul>
              </div>
            </div>
            <div>
              <h4 class="negative">調整減少</h4>
              <p v-if="!(ranking?.sells?.length)" class="etf-ranking-empty">{{ ranking?.message || "此回看區間內無調整減少標的。" }}</p>
              <div v-for="item in ranking?.sells?.slice(0, 8) || []" :key="`overview-sell-${item.stock_id}`" class="etf-ranking-entry">
                <div class="etf-ranking-row">
                  <div class="etf-ranking-stock">
                    <router-link :to="{ path: '/chart', query: { stock_id: item.stock_id } }" class="stock-link">
                      <strong class="num">{{ item.stock_id }}</strong> {{ item.stock_name }}
                    </router-link>
                    <small
                      class="etf-flow-meta num"
                      :title="formatExactSharesTooltip(item.total_change_shares, { signed: true }) || undefined"
                    >
                      {{ item.etf_count ?? (item.etfs?.length || 0) }} 檔 ETF · {{ formatLots(item.total_change_shares, { signed: true }) }}
                    </small>
                  </div>
                  <div class="etf-ranking-val">
                    <b class="num" :class="item.has_price === false || item.total_value == null ? 'neutral' : 'negative'">
                      {{ item.has_price === false || item.total_value == null ? "無收盤價" : formatMoney(item.total_value, { compact: true }) }}
                    </b>
                    <button
                      v-if="item.etfs?.length"
                      type="button"
                      class="etf-mini-toggle"
                      :aria-expanded="expandedFlowKey === `sell-${item.stock_id}`"
                      @click="toggleFlowBreakdown(`sell-${item.stock_id}`)"
                    >
                      明細
                    </button>
                  </div>
                </div>
                <ul v-if="expandedFlowKey === `sell-${item.stock_id}` && item.etfs?.length" class="etf-ranking-sublist num">
                  <li v-for="sub in item.etfs" :key="`sell-${item.stock_id}-${sub.etf_id}`">
                    <button type="button" class="etf-inline-code-btn" @click="emit('open-etf', sub.etf_id)">{{ sub.etf_id }}</button>
                    <span :title="formatExactSharesTooltip(sub.change_shares, { signed: true }) || undefined">{{ formatLots(sub.change_shares, { signed: true }) }}</span>
                    <b>{{ sub.value == null ? "無收盤價" : formatMoney(sub.value, { compact: true }) }}</b>
                  </li>
                </ul>
              </div>
            </div>
          </div>
          <p class="etf-tool-note num">
            基準日 {{ ranking?.as_of || "—" }}
            <template v-if="ranking?.start_date && ranking.start_date !== ranking.as_of">（區間 {{ ranking.start_date }}～{{ ranking.as_of }}）</template>
          </p>
          </template>
        </section>

        <section class="etf-tool-card">
          <div class="etf-card-title etf-card-title--wrap">
            <div>
              <h3><Layers3 :size="17" /> ETF 重倉持有排行</h3>
              <span class="etf-scope-meta num">
                <em class="etf-scope-badge">{{ topHoldingsScopeLabel }}</em>
                <template v-if="topHoldings?.as_of"> · {{ topHoldings.as_of }}</template>
                · 點選股票反查
              </span>
            </div>
            <div class="etf-segmented-control etf-segmented-control--compact" role="group" aria-label="重倉排行範圍">
              <button type="button" :aria-pressed="effectiveTopHoldingsScope === 'all'" @click="emit('top-holdings-scope-change', 'all')">全部 ETF</button>
              <button type="button" :aria-pressed="effectiveTopHoldingsScope === 'active'" @click="emit('top-holdings-scope-change', 'active')">僅主動式</button>
            </div>
          </div>
          <p v-if="topHoldingsFallbackActive" class="etf-tool-note">目前靜態資料僅提供主動式 ETF 重倉排行，已自動切換顯示。</p>
          <div v-if="topHoldingsLoading" class="etf-inline-state"><LoaderCircle :size="20" class="is-spinning" aria-hidden="true" /> 正在載入重倉排行…</div>
          <div v-else-if="topHoldingsError" class="etf-inline-alert" role="alert"><span>重倉排行暫時無法載入。</span><button type="button" @click="emit('retry-top-holdings')">重試</button></div>
          <template v-else>
            <div class="etf-table-wrap">
              <table>
                <thead><tr><th scope="col">#</th><th scope="col">股票</th><th scope="col" class="num-col">ETF 檔數</th><th scope="col" class="num-col">合計權重</th><th scope="col" class="num-col">平均權重</th></tr></thead>
                <tbody>
                  <tr v-for="(item, index) in displayedTopHoldings" :key="item.stock_id">
                    <td class="num">{{ index + 1 }}</td>
                    <td>
                      <button type="button" class="etf-link-button" :aria-label="`將 ${item.stock_id} ${item.stock_name || ''} 加入股票反查`" @click="openTopHoldingLookup(item)">
                        <strong class="num">{{ item.stock_id }}</strong>
                        <span>{{ item.stock_name }}</span>
                      </button>
                    </td>
                    <td class="num-col num">{{ item.etf_count }}</td>
                    <td class="num-col num">{{ unsignedPercent(item.total_weight_pct) }}</td>
                    <td class="num-col num">{{ unsignedPercent(item.avg_weight_pct) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <button
              v-if="(topHoldings?.items?.length || 0) > topHoldingsLimit"
              type="button"
              class="etf-expand-btn"
              @click="showAllTopHoldings = !showAllTopHoldings"
            >
              {{ showAllTopHoldings ? "收合清單" : `展開更多（共 ${topHoldings.items.length} 檔）` }}
            </button>
          </template>
        </section>
      </div>

      <details class="ui-disclosure etf-inline-disclosure">
        <summary><span class="etf-inline-summary-label"><ShieldCheck :size="15" /> 指標口徑與資料說明</span></summary>
        <div class="ui-disclosure__body etf-policy-grid">
          <div><strong>持股調整估值</strong><p>經理人持股增減股數乘收盤價，不是投資人申購／贖回資金流。</p></div>
          <div><strong>價格績效</strong><p>未含配息時明確標為價格報酬；缺少完整配息紀錄時總報酬維持未知。</p></div>
          <div><strong>持股日期</strong><p>各 ETF 揭露時間可能不同，判讀時以各檔自己的資料日為準。</p></div>
          <div><strong>單位數代理</strong><p>僅作追蹤規模代理，缺少官方 NAV 時不標示為基金規模（AUM）。</p></div>
        </div>
      </details>
    </template>

    <template v-else-if="mode === 'dividends'">
      <header class="etf-tool-head">
        <div><h2>配息日曆</h2><span>官方除息、基準與發放日程</span></div>
        <div class="etf-tool-head-meta">
          <span v-if="toolkit.as_of" class="etf-tool-date num">涵蓋 {{ toolkit.availability?.dividend_covered_etf_count ?? 0 }}/{{ toolkit.availability?.dividend_tracked_etf_count ?? 0 }} 檔 · {{ toolkit.as_of }}</span>
          <a v-if="dividendSource" :href="dividendSource" target="_blank" rel="noreferrer" class="etf-source-link">官方來源 <ExternalLink :size="14" /></a>
        </div>
      </header>

      <div class="etf-kpi-grid">
        <article>
          <span>即將除息</span>
          <strong class="num">{{ upcomingDividendCount }}</strong>
          <small class="num">全區間共 {{ dividendItems.length }} 筆</small>
        </article>
        <article>
          <span>最近除息日</span>
          <strong class="num">{{ nextUpcomingDividend?.ex_date || "目前無排程" }}</strong>
          <small class="num">{{ nextUpcomingDividend ? `${nextUpcomingDividend.etf_id} · ${dividendStatus(nextUpcomingDividend).label}` : "可切換近 90 天或近 1 年檢視" }}</small>
        </article>
        <article>
          <span>官方覆蓋</span>
          <strong class="num">{{ toolkit.availability?.dividend_covered_etf_count ?? 0 }}/{{ toolkit.availability?.dividend_tracked_etf_count ?? 0 }} 檔</strong>
          <small class="num">{{ dividendCoverage }}</small>
        </article>
        <article>
          <span>近 12 月配息概況</span>
          <strong class="num">{{ ttmDividendStats.paying }} 檔有配息</strong>
          <small class="num">無配息 {{ ttmDividendStats.zero }} 檔<template v-if="ttmDividendStats.missing > 0"> · 待補 {{ ttmDividendStats.missing }} 檔</template></small>
        </article>
      </div>

      <div class="etf-tool-toolbar etf-tool-toolbar--wrap">
        <label class="etf-tool-search"><Search :size="17" /><input v-model.trim="dividendQuery" type="search" placeholder="搜尋 ETF 代號或名稱" /></label>
        <div class="etf-segmented-control" role="group" aria-label="配息日期範圍">
          <button v-for="option in dividendRanges" :key="option.value" type="button" :aria-pressed="dividendRange === option.value" @click="dividendRange = option.value">{{ option.label }}</button>
        </div>
        <div class="etf-segmented-control etf-segmented-control--compact" role="group" aria-label="配息 ETF 類型">
          <button type="button" :aria-pressed="dividendTypeFilter === 'all'" @click="dividendTypeFilter = 'all'">全部類型</button>
          <button type="button" :aria-pressed="dividendTypeFilter === 'active'" @click="dividendTypeFilter = 'active'">主動</button>
          <button type="button" :aria-pressed="dividendTypeFilter === 'passive'" @click="dividendTypeFilter = 'passive'">被動</button>
        </div>
        <select v-model="dividendFreqFilter" aria-label="配息頻率篩選">
          <option value="all">全部頻率</option>
          <option value="monthly">月配</option>
          <option value="quarterly">季配</option>
          <option value="semiannual">半年配</option>
          <option value="annual">年配</option>
          <option value="irregular">不定期</option>
        </select>
      </div>

      <section class="etf-tool-card">
        <div v-if="!filteredDividends.length" class="etf-empty-state">
          <CalendarDays :size="30" />
          <strong>{{ dividendItems.length ? "沒有符合篩選的配息事件" : "配息資料待補" }}</strong>
          <span>{{ dividendItems.length ? "請調整日期範圍、類型、頻率或搜尋條件。" : "官方來源尚未同步完成，系統不會以估算日期代替。" }}</span>
          <div v-if="dividendItems.length" class="etf-empty-actions">
            <button
              v-if="dividendEmptyFallback"
              type="button"
              @click="dividendRange = dividendEmptyFallback.range"
            >
              {{ dividendEmptyFallback.label }}
            </button>
            <button
              v-if="hasDividendSubFilters"
              type="button"
              class="etf-secondary-btn"
              @click="resetDividendSubFilters"
            >
              清除篩選
            </button>
          </div>
        </div>
        <template v-else>
          <div class="etf-table-wrap etf-dividend-scroll">
            <table class="etf-dividend-table">
              <thead><tr><th>除息日</th><th>ETF</th><th class="num-col">現金配息</th><th>基準日</th><th>發放日</th><th class="num-col" title="單次現金配息 ÷ 最新收盤價（非年化）">單次配息／收盤價</th><th>狀態</th></tr></thead>
              <tbody>
                <tr v-for="item in displayedDividends" :key="`${item.etf_id}-${item.ex_date}`">
                  <td class="num"><strong>{{ item.ex_date }}</strong></td>
                  <td>
                    <button type="button" class="etf-link-button" @click="emit('open-etf', item.etf_id)">
                      <strong class="num">{{ item.etf_id }}</strong>
                      <span>{{ item.etf_name || item.name }}</span>
                    </button>
                  </td>
                  <td class="num-col num">{{ item.cash_distribution == null ? "—" : `${Number(item.cash_distribution).toFixed(4)} 元` }}</td>
                  <td class="num">{{ item.record_date || "—" }}</td>
                  <td class="num">{{ item.payment_date || "—" }}</td>
                  <td class="num-col num">{{ unsignedPercent(item.cash_distribution_to_latest_close_pct) }}</td>
                  <td><span class="etf-status" :class="dividendStatus(item).tone">{{ dividendStatus(item).label }}</span></td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="filteredDividends.length > displayedDividends.length" class="etf-dividend-more">
            <span class="num">已顯示 {{ displayedDividends.length }} / {{ filteredDividends.length }} 筆</span>
            <button type="button" class="etf-expand-btn etf-expand-btn--inline" @click="dividendPageLimit += 120">
              載入更多（剩餘 {{ filteredDividends.length - displayedDividends.length }} 筆）
            </button>
            <button type="button" class="etf-secondary-btn" @click="dividendPageLimit = filteredDividends.length">
              顯示全部
            </button>
          </div>
        </template>
        <p class="etf-tool-note">倒數天數依台北今日即時計算；除息後價格會反映現金分配，單次配息比率僅於具最新收盤價時顯示，非年化殖利率。</p>
      </section>

      <section v-if="filteredDividendSummaryItems.length" class="etf-tool-card">
        <div class="etf-card-title">
          <h3>各 ETF 近 12 月配息摘要 <small class="etf-count-tag num">{{ filteredDividendSummaryItems.length }} 檔</small></h3>
          <span>區分「近 12 月無現金配息」與「配息資料待補」</span>
        </div>
        <div class="etf-table-wrap">
          <table>
            <thead>
              <tr>
                <th>ETF</th>
                <th>類型</th>
                <th>配息頻率</th>
                <th class="num-col">近 12 月次數</th>
                <th class="num-col">近 12 月累計現金</th>
                <th class="num-col">近 12 月現金配息率</th>
                <th>狀態</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in displayedDividendSummaryItems" :key="`ttm-${item.etf_id}`">
                <td>
                  <button type="button" class="etf-link-button" @click="emit('open-etf', item.etf_id)">
                    <strong class="num">{{ item.etf_id }}</strong>
                    <span>{{ item.name }}</span>
                  </button>
                </td>
                <td>{{ item.is_active ? "主動" : "被動" }}</td>
                <td>{{ formatDistributionFrequency(item.distribution_frequency, item) }}</td>
                <td class="num-col num">{{ item.dividendStatus.state === "missing" ? "—" : (item.distribution_events_365d ?? "—") }}</td>
                <td class="num-col num">{{ item.dividendStatus.cashTwd == null ? "—" : `${Number(item.dividendStatus.cashTwd).toFixed(4)} 元` }}</td>
                <td class="num-col num">{{ item.dividendStatus.yieldPct == null ? "—" : `${Number(item.dividendStatus.yieldPct).toFixed(2)}%` }}</td>
                <td>
                  <span class="etf-status" :class="item.dividendStatus.tone">
                    {{ item.dividendStatus.state === "paying" ? "已覆蓋" : item.dividendStatus.label }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <button
          v-if="filteredDividendSummaryItems.length > dividendSummaryLimit"
          type="button"
          class="etf-expand-btn"
          @click="showAllDividendSummary = !showAllDividendSummary"
        >
          {{ showAllDividendSummary ? "收合清單" : `展開更多（共 ${filteredDividendSummaryItems.length} 檔）` }}
        </button>
      </section>
    </template>

    <template v-else-if="mode === 'performance'">
      <header class="etf-tool-head">
        <div><h2>績效比較</h2><span>比較累積走勢、價格報酬、含息總報酬、波動與最大回撤</span></div>
        <span class="etf-tool-date num"><Clock3 :size="14" /> 週資料 · 最長 {{ toolkit.performance?.max_history_years ?? "—" }} 年<template v-if="toolkit.as_of"> · {{ toolkit.as_of }}</template></span>
      </header>
      <div class="etf-perf-controls">
        <div class="etf-perf-primary">
          <label class="etf-perf-horizon">
            <span>比較期間</span>
            <select v-model="performanceHorizon"><option v-for="item in performanceHorizons" :key="item.value" :value="item.value">{{ item.label }}</option></select>
          </label>
          <div class="etf-perf-basis">
            <span>報酬基礎</span>
            <div class="etf-segmented-control" role="group" aria-label="報酬基礎">
              <button type="button" :aria-pressed="performanceBasis === 'total_return'" @click="performanceBasis = 'total_return'">含息總報酬</button>
              <button type="button" :aria-pressed="performanceBasis === 'price'" @click="performanceBasis = 'price'">價格報酬（未含息）</button>
            </div>
          </div>
        </div>
        <div v-if="availablePerformancePresets.length" class="etf-perf-presets" aria-label="快速比較組合">
          <span>快速組合</span>
          <button
            v-for="preset in availablePerformancePresets"
            :key="preset.key"
            type="button"
            class="etf-preset-chip"
            @click="applyPerformancePreset(preset.ids)"
          >
            {{ preset.label }}
          </button>
          <button type="button" class="etf-preset-chip etf-preset-chip--reset" @click="resetPerformanceSelections">重設預設</button>
        </div>
        <div class="etf-perf-slots">
          <label v-for="slot in 5" :key="slot">
            比較 {{ slot }}
            <select v-model="performanceSelections[slot - 1]">
              <option value="">不選擇</option>
              <option
                v-for="item in performanceItems"
                :key="item.etf_id"
                :value="item.etf_id"
                :disabled="item.etf_id !== performanceSelections[slot - 1] && performanceSelections.includes(item.etf_id)"
              >
                {{ item.etf_id }} {{ item.name }}
              </option>
            </select>
          </label>
        </div>
      </div>

      <div v-if="discontinuousSelectedItems.length" class="etf-data-readiness is-warning" role="status">
        <TriangleAlert :size="17" aria-hidden="true" />
        <span>
          <strong>價格序列斷層／分割提醒</strong>
          <template v-for="(item, idx) in discontinuousSelectedItems" :key="`disc-${item.etf_id}`">
            <template v-if="idx > 0">；</template>
            {{ item.etf_id }}（自 {{ item.continuity_start || "最近連續區間" }} 起計算，原因：{{ formatDiscontinuityReasons(item.discontinuity_reasons) }}）
          </template>
          ——早於連續起點的期間會顯示「—」，避免跨分割失真。
        </span>
      </div>

      <div v-if="!selectedPerformanceItems.length" class="etf-empty-state etf-tool-card"><LineChart :size="30" /><strong>績效資料待補</strong><span>沒有足夠的官方價格歷史時，不以成分股動能冒充 ETF 報酬。</span></div>
      <template v-else>
        <EtfPerformanceChart
          :items="selectedPerformanceItems"
          :horizon="performanceHorizon"
          :basis="performanceBasis"
          @update:basis="performanceBasis = $event"
        />

        <section class="etf-tool-card etf-return-chart" aria-label="ETF 報酬比較長條圖">
          <div class="etf-card-title"><h3>{{ horizonLabel }}報酬</h3><span>{{ performanceBasis === "total_return" ? "含現金配息再投入" : "未含配息" }}</span></div>
          <div class="etf-return-row" v-for="item in selectedPerformanceItems" :key="item.etf_id">
            <span><strong class="num">{{ item.etf_id }}</strong>{{ item.name }}</span>
            <div class="etf-return-track etf-return-track--diverging">
              <i
                v-if="divergingBarFor(item).widthPct > 0"
                :class="divergingBarFor(item).direction"
                :style="{ left: `${divergingBarFor(item).leftPct}%`, width: `${divergingBarFor(item).widthPct}%` }"
              ></i>
            </div>
            <b class="num" :class="metricTone(performanceValue(item, performanceHorizon, performanceBasis))">{{ formatMetricPercent(performanceValue(item, performanceHorizon, performanceBasis)) }}</b>
          </div>
        </section>

        <section class="etf-tool-card">
          <div class="etf-table-wrap">
            <table>
              <thead>
                <tr>
                  <th>ETF</th>
                  <th class="num-col">最新收盤</th>
                  <th class="num-col">1 月</th>
                  <th class="num-col">3 月</th>
                  <th class="num-col">YTD</th>
                  <th class="num-col">1 年</th>
                  <th class="num-col">5 年</th>
                  <th class="num-col">年化報酬</th>
                  <th class="num-col">年化波動</th>
                  <th class="num-col">最大回撤</th>
                  <th class="num-col" title="年化報酬 ÷ 年化波動（未扣無風險利率）">報酬／波動</th>
                  <th class="num-col" title="年化報酬 ÷ |最大回撤|">Calmar</th>
                  <th class="num-col">近 12 月配息率</th>
                  <th class="num-col" title="發行單位數 × 最新收盤價（非官方 NAV／AUM）">估算規模代理</th>
                  <th class="num-col">盤面匹配</th>
                  <th class="num-col">前十集中</th>
                  <th>資料日</th>
                  <th>狀態</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="item in selectedPerformanceItems" :key="`metric-${item.etf_id}`">
                  <td>
                    <button type="button" class="etf-link-button" @click="emit('open-etf', item.etf_id)">
                      <strong class="num">{{ item.etf_id }}</strong>
                      <span>{{ item.name }}</span>
                    </button>
                  </td>
                  <td class="num-col num">{{ item.latest_close == null ? "—" : Number(item.latest_close).toFixed(2) }}</td>
                  <td class="num-col num" :class="metricTone(performanceValue(item, '1m', performanceBasis))">{{ formatMetricPercent(performanceValue(item, '1m', performanceBasis)) }}</td>
                  <td class="num-col num" :class="metricTone(performanceValue(item, '3m', performanceBasis))">{{ formatMetricPercent(performanceValue(item, '3m', performanceBasis)) }}</td>
                  <td class="num-col num" :class="metricTone(performanceValue(item, 'ytd', performanceBasis))">{{ formatMetricPercent(performanceValue(item, 'ytd', performanceBasis)) }}</td>
                  <td class="num-col num" :class="metricTone(performanceValue(item, '1y', performanceBasis))">{{ formatMetricPercent(performanceValue(item, '1y', performanceBasis)) }}</td>
                  <td class="num-col num" :class="metricTone(performanceValue(item, '5y', performanceBasis))">{{ formatMetricPercent(performanceValue(item, '5y', performanceBasis)) }}</td>
                  <td class="num-col num">{{ formatMetricPercent(annualizedReturn(item), 2) }}</td>
                  <td class="num-col num">{{ unsignedPercent(riskVolatility(item)) }}</td>
                  <td class="num-col num negative">{{ unsignedPercent(riskDrawdown(item)) }}</td>
                  <td class="num-col num">{{ formatRatio(computeReturnVolRatio(annualizedReturn(item), riskVolatility(item))) }}</td>
                  <td class="num-col num">{{ formatRatio(computeCalmarRatio(annualizedReturn(item), riskDrawdown(item))) }}</td>
                  <td class="num-col num" :title="classifyDividendStatus(item).label">
                    <template v-if="classifyDividendStatus(item).state === 'zero'">無配息</template>
                    <template v-else-if="classifyDividendStatus(item).state === 'paying'">
                      {{ unsignedPercent(classifyDividendStatus(item).yieldPct) }}
                      <small v-if="item.distribution_frequency" class="etf-freq-sub">· {{ formatDistributionFrequency(item.distribution_frequency, item) }}</small>
                    </template>
                    <template v-else>待補</template>
                  </td>
                  <td class="num-col num" title="發行單位數 × 最新收盤價（非官方 NAV／AUM）">{{ formatMoney(item.estimated_units_market_value_twd, { compact: true }) }}</td>
                  <td class="num-col num">{{ recommendationFor(item.etf_id)?.score ?? "—" }}</td>
                  <td class="num-col num">{{ unsignedPercent(recommendationFor(item.etf_id)?.top10_weight_pct) }}</td>
                  <td class="num">{{ item.last_date || item.latest_date || item.as_of || "—" }}</td>
                  <td>
                    <div class="etf-status-stack">
                      <span class="etf-status" :class="performanceStatus(item).tone">{{ performanceStatus(item).label }}</span>
                      <span v-if="item.discontinuity_detected" class="etf-status is-warn num">斷層自 {{ item.continuity_start }}</span>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="etf-tool-note">歷史績效不代表未來；總報酬僅於逐檔配息完整時顯示，波動、回撤與風險比隨上方報酬基礎連動。</p>
        </section>
      </template>
    </template>

    <template v-else-if="mode === 'similarity'">
      <header class="etf-tool-head">
        <div><h2>持股相似度</h2><span>檢視兩檔 ETF 的重疊權重、共同持股與各自獨有持股</span></div>
        <span class="etf-tool-date">{{ similarityQualityLabel }}</span>
      </header>
      <div class="etf-similarity-layout">
        <section class="etf-tool-card">
          <div class="etf-pair-selectors">
            <label>ETF A<select v-model="similarityLeft" @change="markSimilarityPairManual"><option v-for="item in similarityOptions" :key="`left-${item.etf_id}`" :value="item.etf_id" :disabled="item.etf_id === similarityRight">{{ item.etf_id }} {{ item.name }}</option></select></label>
            <button type="button" class="etf-swap-btn" aria-label="對調兩檔比較標的" title="對調兩檔比較標的" @click="swapSimilarityPair">
              <ArrowLeftRight :size="18" aria-hidden="true" />
            </button>
            <label>ETF B<select v-model="similarityRight" @change="markSimilarityPairManual"><option v-for="item in similarityOptions" :key="`right-${item.etf_id}`" :value="item.etf_id" :disabled="item.etf_id === similarityLeft">{{ item.etf_id }} {{ item.name }}</option></select></label>
          </div>

          <div v-if="bestSimilarityMatches.length" class="etf-best-matches" aria-label="重疊最高推薦標的">
            <span class="num">與 {{ similarityLeft }} 重疊最高：</span>
            <button
              v-for="match in bestSimilarityMatches"
              :key="`match-${match.etf_id}`"
              type="button"
              class="etf-match-chip num"
              :aria-pressed="similarityRight === match.etf_id"
              @click="selectSimilarityPartner(match.etf_id)"
            >
              <strong>{{ match.etf_id }}</strong>
              <span>{{ etfNameById.get(match.etf_id) || "" }}</span>
              <b>{{ unsignedPercent(match.weighted_overlap_pct, 1) }}</b>
            </button>
          </div>

          <p v-if="similarityPairMeta" class="etf-tool-note num">
            A（{{ similarityLeft }}）：{{ similarityPairMeta.leftDate || "日期待補" }}（覆蓋 {{ unsignedPercent(similarityPairMeta.leftCoverage) }}）
            · B（{{ similarityRight }}）：{{ similarityPairMeta.rightDate || "日期待補" }}（覆蓋 {{ unsignedPercent(similarityPairMeta.rightCoverage) }}）
          </p>

          <div v-if="similarityDiagnosis.status === 'cross_date_preview'" class="etf-data-readiness is-warning etf-cross-date-banner" role="status">
            <TriangleAlert :size="17" aria-hidden="true" />
            <span>
              <strong>跨日持股預覽</strong>
              A（{{ similarityDiagnosis.leftDate }}）與 B（{{ similarityDiagnosis.rightDate }}）揭露日相差 {{ similarityDiagnosis.dateLagDays ?? "—" }} 天，指標僅供參考。
            </span>
            <button type="button" @click="allowCrossDatePreview = false">返回嚴格同日模式</button>
          </div>

          <div v-if="similarityDiffError" class="etf-inline-alert" role="alert">
            <span>完整持股明細載入失敗（{{ similarityDiffError }}）</span>
            <button type="button" @click="retrySimilarityDiff">重試</button>
          </div>

          <div v-if="similarityLoading" class="etf-inline-state"><LoaderCircle :size="20" class="is-spinning" /> 正在讀取完整持股…</div>
          <div v-else-if="!similarityResult.available" class="etf-empty-state">
            <Layers3 :size="28" />
            <template v-if="similarityDiagnosis.status === 'date_mismatch'">
              <strong>兩檔持股揭露日不一致</strong>
              <span class="num">
                A（{{ similarityLeft }}）：{{ similarityDiagnosis.leftDate }} vs B（{{ similarityRight }}）：{{ similarityDiagnosis.rightDate }}（相差 {{ similarityDiagnosis.dateLagDays ?? "—" }} 天）。預設僅比較同日持股。
              </span>
              <button type="button" @click="allowCrossDatePreview = true">開啟跨日預覽（附日期落差警示）</button>
            </template>
            <template v-else-if="similarityDiagnosis.status === 'low_coverage'">
              <strong>持股權重覆蓋不足 60%</strong>
              <span class="num">
                目前覆蓋 A：{{ unsignedPercent(similarityDiagnosis.leftCoverage) }} · B：{{ unsignedPercent(similarityDiagnosis.rightCoverage) }}，任一檔低於 60% 時不顯示相似度分數。
              </span>
            </template>
            <template v-else>
              <strong>完整持股資料待補</strong>
              <span>完整持股明細尚未同步或無有效權重資料。</span>
            </template>
          </div>
          <template v-else>
            <div class="etf-similarity-scores">
              <article><span>權重重疊</span><strong class="num">{{ unsignedPercent(similarityResult.weightedOverlapPct) }}</strong><small>相同股票取較低權重加總</small></article>
              <article><span>配置方向相似</span><strong class="num">{{ unsignedPercent(similarityResult.cosineSimilarityPct) }}</strong><small>權重分布相似度</small></article>
              <article><span>成分股交集</span><strong class="num">{{ unsignedPercent(similarityResult.holdingJaccardPct) }}</strong><small class="num">共同持有 {{ similarityResult.commonHoldingCount }} 檔</small></article>
            </div>
            <div class="etf-table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>共同持股</th>
                    <th class="num-col">{{ similarityLeft }} (A) 權重</th>
                    <th class="num-col">{{ similarityRight }} (B) 權重</th>
                    <th class="num-col">重疊貢獻</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in visibleCommonHoldings" :key="item.stock_id">
                    <td>
                      <router-link :to="{ path: '/chart', query: { stock_id: item.stock_id } }" class="stock-link">
                        <strong class="num">{{ item.stock_id }}</strong>
                      </router-link>
                      <span>{{ item.stock_name }}</span>
                    </td>
                    <td class="num-col num">{{ unsignedPercent(item.left_weight_pct) }}</td>
                    <td class="num-col num">{{ unsignedPercent(item.right_weight_pct) }}</td>
                    <td class="num-col num">{{ unsignedPercent(item.shared_weight_pct) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <button
              v-if="hasBothSimilarityDiffs && similarityResult.topCommonHoldings.length > 12"
              type="button"
              class="etf-expand-btn"
              @click="showAllCommonHoldings = !showAllCommonHoldings"
            >
              {{ showAllCommonHoldings ? "收合清單" : `展開更多（共 ${similarityResult.topCommonHoldings.length} 檔）` }}
            </button>

            <div v-if="!hasBothSimilarityDiffs" class="etf-similarity-expand-bar">
              <span class="num">目前已顯示前 {{ visibleCommonHoldings.length }} 大共同持股（共 {{ similarityResult.commonHoldingCount }} 檔）</span>
              <button
                type="button"
                class="etf-expand-btn etf-expand-btn--inline"
                :disabled="similarityDetailLoading"
                @click="expandSimilarityDiff"
              >
                <LoaderCircle v-if="similarityDetailLoading" :size="15" class="is-spinning" aria-hidden="true" />
                {{ similarityDetailLoading ? "正在載入完整持股…" : "載入完整共同持股與兩檔獨有持股" }}
              </button>
            </div>

            <div v-if="hasBothSimilarityDiffs && (similarityResult.leftOnlyCount || similarityResult.rightOnlyCount)" class="etf-unique-holdings-grid">
              <section class="etf-unique-panel">
                <h4>{{ similarityLeft }} 獨有前十大持股 <small class="num">（共 {{ similarityResult.leftOnlyCount }} 檔）</small></h4>
                <div class="etf-table-wrap">
                  <table>
                    <thead><tr><th>股票</th><th class="num-col">正規化權重</th></tr></thead>
                    <tbody>
                      <tr v-for="row in similarityResult.leftOnlyHoldings.slice(0, 10)" :key="`lo-${row.stock_id}`">
                        <td>
                          <router-link :to="{ path: '/chart', query: { stock_id: row.stock_id } }" class="stock-link">
                            <strong class="num">{{ row.stock_id }}</strong>
                          </router-link>
                          <span>{{ row.stock_name }}</span>
                        </td>
                        <td class="num-col num">{{ unsignedPercent(row.weight_pct) }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </section>
              <section class="etf-unique-panel">
                <h4>{{ similarityRight }} 獨有前十大持股 <small class="num">（共 {{ similarityResult.rightOnlyCount }} 檔）</small></h4>
                <div class="etf-table-wrap">
                  <table>
                    <thead><tr><th>股票</th><th class="num-col">正規化權重</th></tr></thead>
                    <tbody>
                      <tr v-for="row in similarityResult.rightOnlyHoldings.slice(0, 10)" :key="`ro-${row.stock_id}`">
                        <td>
                          <router-link :to="{ path: '/chart', query: { stock_id: row.stock_id } }" class="stock-link">
                            <strong class="num">{{ row.stock_id }}</strong>
                          </router-link>
                          <span>{{ row.stock_name }}</span>
                        </td>
                        <td class="num-col num">{{ unsignedPercent(row.weight_pct) }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </section>
            </div>
          </template>
        </section>
      </div>
    </template>

    <template v-else-if="mode === 'stock-lookup'">
      <header class="etf-tool-head">
        <div><h2>股票反查 ETF 進出</h2><span>查 1 檔看各 ETF 持有與加減碼；選 2–3 檔找共同持有 ETF</span></div>
        <span class="etf-tool-date num"><SearchCheck :size="14" /> {{ selectedLookupIds.length }}/3 檔</span>
      </header>
      <div class="etf-stock-lookup-layout">
        <section class="etf-tool-card">
          <form class="etf-stock-lookup" @submit.prevent="submitLookupInput">
            <StockSearch ref="lookupSearch" v-model="lookupInput" clear-on-submit placeholder="輸入股票代號或名稱" @submit="addLookupStock" />
            <button type="submit" :disabled="selectedLookupIds.length >= 3">加入</button>
          </form>
          <p v-if="lookupValidation" class="etf-form-error" role="alert">{{ lookupValidation }}</p>
          <div v-if="selectedLookupIds.length" class="etf-stock-selected" aria-label="已選股票">
            <button
              v-for="stockId in selectedLookupIds"
              :key="stockId"
              type="button"
              class="etf-stock-chip num"
              :aria-label="`移除股票 ${stockId}`"
              @click="removeLookupStock(stockId)"
            >
              {{ stockId }}<template v-if="lookupNameFor(stockId)"> {{ lookupNameFor(stockId) }}</template>
              <X :size="14" aria-hidden="true" />
            </button>
          </div>
          <div v-if="stockLookupSummaries.length" class="etf-stock-summary-grid" :class="{ 'etf-stock-summary-grid--single': stockLookupSummaries.length === 1 }">
            <article v-for="item in stockLookupSummaries" :key="item.stock_id">
              <div class="etf-stock-summary-head">
                <router-link :to="{ path: '/chart', query: { stock_id: item.stock_id } }" class="stock-link etf-stock-summary-link">
                  <strong class="num">{{ item.stock_id }}</strong>
                  <span v-if="item.stock_name" class="etf-summary-stock-name">{{ item.stock_name }}</span>
                </router-link>
                <span
                  v-if="!item.loading && !item.error && item.trendBadge"
                  class="etf-status etf-trend-badge"
                  :class="trendBadgeClass(item.trendBadge.tone)"
                >
                  {{ item.trendBadge.label }}
                </span>
                <span
                  v-if="!item.loading && !item.error && item.exited_etf_count > 0"
                  class="etf-status is-warn num"
                  title="賣出家數已含清倉退場"
                >
                  {{ item.window_short_label }}清倉 {{ item.exited_etf_count }} 檔
                </span>
                <small v-if="!item.loading && !item.error" class="num">揭露 {{ item.latest_as_of || "待補" }}</small>
              </div>
              <small v-if="item.loading"><LoaderCircle :size="14" class="is-spinning" aria-hidden="true" /> 正在查詢…</small>
              <small v-else-if="item.error" class="negative">查詢失敗</small>
              <template v-else>
                <div class="etf-stock-summary-metrics">
                  <div><span>目前持有</span><b class="num">{{ item.holder_count }} 檔 ETF</b></div>
                  <div><span>跨 ETF 權重和</span><b class="num">{{ unsignedPercent(item.total_weight_pct) }}</b></div>
                  <div>
                    <span>{{ item.window_label }}淨增減</span>
                    <b
                      class="num"
                      :class="summaryNetChangeTone(item)"
                      :title="summaryNetChangeTooltip(item) || undefined"
                    >
                      {{ summaryNetChangeText(item) }}
                    </b>
                  </div>
                  <div>
                    <span>{{ item.window_short_label }}加減碼</span>
                    <b class="num">
                      <em class="positive">{{ item.buying_etf_count }} 買</em>／<em class="negative">{{ item.selling_etf_count }} 賣</em>
                    </b>
                  </div>
                </div>
                <div
                  v-if="item.windowSummaries.length"
                  class="etf-period-strip"
                  role="group"
                  :aria-label="`${item.stock_id} 多期持股淨變動`"
                >
                  <button
                    v-for="win in item.windowSummaries"
                    :key="`${item.stock_id}-${win.window}`"
                    type="button"
                    class="etf-period-pill num"
                    :class="{ 'is-active': activeLookupWindow === win.window }"
                    :aria-pressed="activeLookupWindow === win.window"
                    :title="periodPillTooltip(win) || undefined"
                    @click="selectLookupWindow(win.window)"
                  >
                    <span>{{ win.shortLabel }}</span>
                    <strong :class="periodPillTone(win)">{{ periodPillText(win) }}</strong>
                  </button>
                </div>
              </template>
              <button v-if="item.error" type="button" @click="emit('retry-lookup', item.stock_id)">重試</button>
            </article>
          </div>
          <div v-if="!selectedLookupIds.length" class="etf-empty-state etf-empty-state--compact"><SearchCheck :size="28" /><strong>加入股票開始反查</strong><span>可點右側熱門重倉股快速帶入。</span></div>
          <div v-else-if="stockLookupPending" class="etf-inline-state" role="status"><LoaderCircle :size="20" class="is-spinning" aria-hidden="true" /> 正在整理 ETF 資料…</div>
          <div v-else-if="stockLookupHasErrors" class="etf-inline-alert" role="alert"><span>部分股票查詢失敗，重試後即可顯示交集。</span></div>

          <template v-else-if="selectedLookupIds.length === 1">
            <div v-if="!singleStockFlowRows.length && !singleStockExitRows.length && !singleStockHasHistory" class="etf-empty-state etf-empty-state--compact">
              <Layers3 :size="28" />
              <strong>目前無追蹤 ETF 持有或近期清倉此股</strong>
              <span>追蹤 ETF 最新揭露名單中未持有此標的，近期亦無清倉紀錄。</span>
            </div>
            <template v-else>
              <section
                v-if="singleStockTrendChart"
                class="etf-trend-panel"
                aria-label="ETF 持股變動趨勢圖"
              >
                <div class="etf-trend-panel__head">
                  <div>
                    <h3><LineChart :size="16" aria-hidden="true" /> ETF 持股變動趨勢</h3>
                    <span class="num">
                      近 {{ singleStockTrendSeries.points.length }} 個揭露日（{{ singleStockTrendSeries.firstDate }} ～ {{ singleStockTrendSeries.lastDate }}）· 折線為總持股、柱狀為單日淨進出
                    </span>
                  </div>
                  <div class="etf-trend-panel__stats num">
                    <span :class="metricTone(singleStockTrendSeries.periodNetChange)">
                      區間淨變動 <b>{{ formatLots(singleStockTrendSeries.periodNetChange, { signed: true, emptyText: "—" }) }}</b>
                    </span>
                    <small>
                      <em class="positive">{{ singleStockTrendSeries.buySessions }} 買</em>／<em class="negative">{{ singleStockTrendSeries.sellSessions }} 賣</em>
                    </small>
                  </div>
                </div>

                <div v-if="activeTrendPoint" class="etf-trend-readout num">
                  <strong>{{ activeTrendPoint.date }}</strong>
                  <span>總持股 <b :title="formatExactSharesTooltip(activeTrendPoint.shares) || undefined">{{ formatLots(activeTrendPoint.shares) }}</b></span>
                  <span>
                    單日淨變動
                    <b
                      :class="metricTone(activeTrendPoint.netChangeShares)"
                      :title="formatExactSharesTooltip(activeTrendPoint.netChangeShares, { signed: true }) || undefined"
                    >
                      {{ activeTrendPoint.netChangeShares === null ? "首期基準" : formatLots(activeTrendPoint.netChangeShares, { signed: true }) }}
                    </b>
                  </span>
                  <span>持有 <b>{{ activeTrendPoint.holderCount }} 檔</b></span>
                  <span>權重和 <b>{{ unsignedPercent(activeTrendPoint.weightPct) }}</b></span>
                </div>

                <div class="etf-trend-svg-wrap" @mouseleave="hoveredTrendDate = ''">
                  <svg
                    class="etf-trend-svg"
                    viewBox="0 0 680 212"
                    role="img"
                    :aria-label="`${selectedLookupIds[0]} 近 ${singleStockTrendSeries.points.length} 個揭露日 ETF 持股變動趨勢`"
                  >
                    <defs>
                      <linearGradient id="etfTrendAreaGrad" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%" stop-color="var(--accent)" stop-opacity="0.22" />
                        <stop offset="100%" stop-color="var(--accent)" stop-opacity="0.02" />
                      </linearGradient>
                    </defs>

                    <g class="etf-trend-grid">
                      <line
                        v-for="tick in singleStockTrendChart.yTicks"
                        :key="`y-${tick.y}`"
                        :x1="singleStockTrendChart.left"
                        :x2="singleStockTrendChart.right"
                        :y1="tick.y"
                        :y2="tick.y"
                      />
                      <text
                        v-for="tick in singleStockTrendChart.yTicks"
                        :key="`yl-${tick.y}`"
                        :x="singleStockTrendChart.right + 6"
                        :y="tick.y + 3"
                        class="etf-trend-axis-text num"
                      >
                        {{ tick.label }}
                      </text>
                    </g>

                    <path
                      v-if="singleStockTrendChart.areaPath"
                      :d="singleStockTrendChart.areaPath"
                      fill="url(#etfTrendAreaGrad)"
                    />
                    <path
                      v-if="singleStockTrendChart.linePath"
                      :d="singleStockTrendChart.linePath"
                      class="etf-trend-line"
                      fill="none"
                    />

                    <line
                      :x1="singleStockTrendChart.left"
                      :x2="singleStockTrendChart.right"
                      :y1="singleStockTrendChart.barZeroY"
                      :y2="singleStockTrendChart.barZeroY"
                      class="etf-trend-zero-line"
                    />
                    <text
                      :x="singleStockTrendChart.right + 6"
                      :y="singleStockTrendChart.barZeroY + 3"
                      class="etf-trend-axis-text"
                    >
                      日進出
                    </text>

                    <g class="etf-trend-bars">
                      <rect
                        v-for="pt in singleStockTrendChart.coords"
                        :key="`bar-${pt.date}`"
                        :x="pt.barX"
                        :y="pt.barY"
                        :width="pt.barW"
                        :height="pt.barH"
                        :rx="2"
                        :class="[
                          'etf-trend-bar',
                          pt.barTone,
                          { 'is-active': activeTrendPoint && activeTrendPoint.date === pt.date },
                        ]"
                      />
                    </g>

                    <line
                      v-if="activeTrendCoord"
                      :x1="activeTrendCoord.x"
                      :x2="activeTrendCoord.x"
                      :y1="singleStockTrendChart.top"
                      :y2="singleStockTrendChart.barBottom"
                      class="etf-trend-crosshair"
                    />

                    <circle
                      v-if="activeTrendCoord && activeTrendCoord.y !== null"
                      :cx="activeTrendCoord.x"
                      :cy="activeTrendCoord.y"
                      r="4.2"
                      class="etf-trend-dot"
                    />

                    <g class="etf-trend-x-axis">
                      <text
                        v-for="tick in singleStockTrendChart.xTicks"
                        :key="`x-${tick.date}`"
                        :x="tick.x"
                        y="206"
                        text-anchor="middle"
                        class="etf-trend-axis-text num"
                      >
                        {{ tick.label }}
                      </text>
                    </g>

                    <g class="etf-trend-hits">
                      <rect
                        v-for="pt in singleStockTrendChart.coords"
                        :key="`hit-${pt.date}`"
                        :x="pt.hitX"
                        :y="singleStockTrendChart.top"
                        :width="pt.hitW"
                        :height="singleStockTrendChart.barBottom - singleStockTrendChart.top"
                        fill="transparent"
                        tabindex="0"
                        :aria-label="`${pt.date} 總持股 ${formatLots(pt.shares)}，單日淨變動 ${pt.netChangeShares === null ? '首期基準' : formatLots(pt.netChangeShares, { signed: true })}`"
                        @mouseenter="hoveredTrendDate = pt.date"
                        @focus="hoveredTrendDate = pt.date"
                        @click="hoveredTrendDate = pt.date"
                      />
                    </g>
                  </svg>
                </div>
              </section>
              <p v-else-if="singleStockFlowRows.length || singleStockExitRows.length" class="etf-trend-hint">
                目前此股僅累積 {{ singleStockTrendSeries?.points?.length || 1 }} 期揭露快照，待更多揭露日後將顯示多期持股趨勢圖。
              </p>

              <div class="etf-stock-flow-head etf-stock-flow-head--controls">
                <div>
                  <h3>ETF 進出紀錄</h3>
                  <span v-if="activeLookupWindow === '1d'">最新一期相對前一期揭露 · 有加減碼優先</span>
                  <span v-else class="num">{{ activeLookupWindowMeta.label }}累計變動{{ singleStockWindowRangeText }} · 依變動張數排序</span>
                </div>
                <div class="etf-flow-filter-bar">
                  <div class="etf-segmented-control etf-segmented-control--compact" role="group" aria-label="比較區間">
                    <button
                      v-for="opt in lookupWindowOptions"
                      :key="opt.key"
                      type="button"
                      :aria-pressed="activeLookupWindow === opt.key"
                      @click="selectLookupWindow(opt.key)"
                    >
                      {{ opt.label }}
                    </button>
                  </div>
                  <div class="etf-segmented-control etf-segmented-control--compact" role="group" aria-label="進出 ETF 類型">
                    <button type="button" :aria-pressed="flowTypeFilter === 'all'" @click="flowTypeFilter = 'all'">全部類型</button>
                    <button type="button" :aria-pressed="flowTypeFilter === 'active'" @click="flowTypeFilter = 'active'">主動</button>
                    <button type="button" :aria-pressed="flowTypeFilter === 'passive'" @click="flowTypeFilter = 'passive'">被動</button>
                  </div>
                  <div class="etf-segmented-control etf-segmented-control--compact" role="group" aria-label="進出動態篩選">
                    <button type="button" :aria-pressed="flowDirectionFilter === 'all'" @click="flowDirectionFilter = 'all'">全部動態</button>
                    <button type="button" :aria-pressed="flowDirectionFilter === 'buy'" @click="flowDirectionFilter = 'buy'">加碼</button>
                    <button type="button" :aria-pressed="flowDirectionFilter === 'sell'" @click="flowDirectionFilter = 'sell'">減碼</button>
                    <button type="button" :aria-pressed="flowDirectionFilter === 'flat'" @click="flowDirectionFilter = 'flat'">持平</button>
                    <button v-if="singleStockExitRows.length" type="button" :aria-pressed="flowDirectionFilter === 'exit'" @click="flowDirectionFilter = 'exit'">清倉</button>
                  </div>
                </div>
              </div>

              <div v-if="showSingleStockHoldingsTable" class="etf-table-wrap etf-stock-flow-table">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">ETF</th>
                      <th scope="col">類型</th>
                      <th scope="col" class="num-col">目前持有</th>
                      <th scope="col">{{ activeLookupWindowMeta.shortLabel }}進出</th>
                      <th scope="col">近期趨勢</th>
                      <th scope="col" class="num-col">權重</th>
                      <th scope="col">揭露日</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="item in filteredSingleStockFlowRows" :key="item.etf_id">
                      <td>
                        <button type="button" class="etf-link-button" @click="emit('open-etf', item.etf_id)">
                          <strong class="num">{{ item.etf_id }}</strong>
                          <span>{{ item.etf_name }}</span>
                        </button>
                      </td>
                      <td>{{ item.is_active ? "主動" : "被動" }}</td>
                      <td class="num-col num" :title="formatExactSharesTooltip(item.shares) || undefined">{{ formatLots(item.shares) }}</td>
                      <td>
                        <span
                          class="etf-stock-flow-change num"
                          :class="metricTone(item.window_change_shares)"
                          :title="formatExactSharesTooltip(item.window_change_shares, { signed: true }) || undefined"
                        >
                          <b>{{ flowStatusLabel(item) }}</b>
                          {{ formatShareChange(item.window_change_shares) }}
                          <small v-if="item.window_weight_change_pct !== null && item.window_weight_change_pct !== 0" class="etf-weight-delta">
                            ({{ formatWeightDelta(item.window_weight_change_pct) }})
                          </small>
                        </span>
                      </td>
                      <td>
                        <div class="etf-momentum-cell num">
                          <b :class="formatTrendMomentum(item).tone">{{ formatTrendMomentum(item).label }}</b>
                          <small v-if="item.comparable_days_20d > 0">
                            近 {{ item.comparable_days_20d }} 期 {{ item.buy_days_20d }} 買 {{ item.sell_days_20d }} 賣
                          </small>
                        </div>
                      </td>
                      <td class="num-col num">{{ unsignedPercent(item.weight_pct) }}</td>
                      <td class="num">{{ item.as_of || "—" }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <section
                v-if="showSingleStockExitsCallout"
                class="etf-exits-callout"
                :aria-label="`${activeLookupWindowMeta.label}清倉退場`"
              >
                <div class="etf-exits-callout__head">
                  <h4><TriangleAlert :size="15" aria-hidden="true" /> {{ activeLookupWindow === "1d" ? "近期清倉退場" : `${activeLookupWindowMeta.label}清倉退場` }} <small class="num">（{{ filteredSingleStockExitRows.length }} 檔）</small></h4>
                  <span v-if="activeLookupWindow === '1d'">前一期持有、最新一期已不在持股名單</span>
                  <span v-else>{{ activeLookupWindowMeta.label }}前持有、目前均已出清不在最新持股名單</span>
                </div>
                <div class="etf-table-wrap">
                  <table>
                    <thead><tr><th scope="col">ETF</th><th scope="col">類型</th><th scope="col" class="num-col">區間初持有</th><th scope="col">清倉變化</th><th scope="col" class="num-col">區間初權重</th><th scope="col">退場區間</th></tr></thead>
                    <tbody>
                      <tr v-for="exit in filteredSingleStockExitRows" :key="`exit-${exit.etf_id}`">
                        <td>
                          <button type="button" class="etf-link-button" @click="emit('open-etf', exit.etf_id)">
                            <strong class="num">{{ exit.etf_id }}</strong>
                            <span>{{ exit.etf_name }}</span>
                          </button>
                        </td>
                        <td>{{ exit.is_active ? "主動" : "被動" }}</td>
                        <td class="num-col num" :title="formatExactSharesTooltip(exit.prev_shares) || undefined">{{ formatLots(exit.prev_shares) }}</td>
                        <td>
                          <span
                            class="etf-stock-flow-change num negative"
                            :title="formatExactSharesTooltip(exit.change_shares, { signed: true }) || undefined"
                          >
                            <b>清倉</b>{{ formatLots(exit.change_shares, { signed: true }) }}
                          </span>
                        </td>
                        <td class="num-col num">{{ unsignedPercent(exit.prev_weight_pct) }} → 0%</td>
                        <td class="num">{{ exit.last_held_date || exit.prev_date || "—" }} → {{ exit.cur_date || "—" }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </section>

              <div v-if="isSingleStockFilterEmpty" class="etf-empty-inline">
                <p class="etf-empty-copy">目前篩選條件下沒有符合的持股或清倉紀錄。</p>
                <button type="button" class="etf-ghost-btn" @click="resetSingleStockFilters">重設篩選</button>
              </div>
            </template>
          </template>

          <template v-else>
            <div class="etf-stock-flow-head etf-stock-flow-head--controls">
              <div>
                <h3>共同持有 ETF 交集</h3>
                <span>目前顯示{{ activeLookupWindowMeta.label }}股數變動</span>
              </div>
              <div class="etf-segmented-control etf-segmented-control--compact" role="group" aria-label="比較區間">
                <button
                  v-for="opt in lookupWindowOptions"
                  :key="`multi-${opt.key}`"
                  type="button"
                  :aria-pressed="activeLookupWindow === opt.key"
                  @click="selectLookupWindow(opt.key)"
                >
                  {{ opt.label }}
                </button>
              </div>
            </div>
            <div v-if="!stockLookupRows.length" class="etf-empty-state etf-empty-state--compact"><Layers3 :size="28" /><strong>沒有共同持有的 ETF</strong><span>目前沒有 ETF 同時持有全部所選股票。</span></div>
            <div v-else class="etf-table-wrap etf-stock-flow-table">
              <table>
                <thead><tr><th scope="col">ETF</th><th scope="col">類型</th><th scope="col">各股票權重與揭露日</th><th scope="col" class="num-col">合計權重</th><th scope="col">最新揭露</th></tr></thead>
                <tbody>
                  <tr v-for="item in stockLookupRows" :key="item.etf_id">
                    <td>
                      <button type="button" class="etf-link-button" @click="emit('open-etf', item.etf_id)">
                        <strong class="num">{{ item.etf_id }}</strong>
                        <span>{{ item.etf_name }}</span>
                      </button>
                    </td>
                    <td>{{ item.is_active ? "主動" : "被動" }}</td>
                    <td>
                      <div class="etf-holding-stack">
                        <span v-for="holding in item.holdings" :key="`${item.etf_id}-${holding.stock_id}`" class="etf-holding-line num">
                          <strong>{{ holding.stock_id }}</strong>
                          <span>{{ unsignedPercent(holding.weight_pct) }}</span>
                          <span class="etf-holding-dim" :title="formatExactSharesTooltip(holding.shares) || undefined">{{ formatLots(holding.shares) }}</span>
                          <em :class="metricTone(holding.window_change_shares)" :title="formatExactSharesTooltip(holding.window_change_shares, { signed: true }) || undefined">
                            <template v-if="holding.window_status === 'new_entry'">新進 </template>{{ formatShareChange(holding.window_change_shares) }}
                          </em>
                          <small>{{ holding.as_of || "日期待補" }}</small>
                        </span>
                      </div>
                    </td>
                    <td class="num-col num">{{ unsignedPercent(item.combined_weight_pct) }}</td>
                    <td class="num">{{ item.latest_as_of || "—" }}</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <section v-if="multiStockExitHighlights.length" class="etf-exits-callout" aria-label="所選股票清倉退場">
              <div class="etf-exits-callout__head">
                <h4><TriangleAlert :size="15" aria-hidden="true" /> 所選股票{{ activeLookupWindow === "1d" ? "近期" : activeLookupWindowMeta.label }}清倉退場</h4>
                <span>以下標的於{{ activeLookupWindowMeta.label }}遭追蹤 ETF 全數出清</span>
              </div>
              <ul class="etf-multi-exit-list num">
                <li v-for="entry in multiStockExitHighlights" :key="`${entry.stock_id}-${entry.etf_id}`">
                  <strong>{{ entry.stock_id }} {{ entry.stock_name }}</strong>
                  <span>
                    <button type="button" class="etf-inline-code-btn" @click="emit('open-etf', entry.etf_id)">{{ entry.etf_id }} {{ entry.etf_name }}</button>
                  </span>
                  <b class="negative" :title="formatExactSharesTooltip(entry.change_shares, { signed: true }) || undefined">{{ formatLots(entry.change_shares, { signed: true }) }}</b>
                  <small>{{ entry.cur_date || "—" }}</small>
                </li>
              </ul>
            </section>
          </template>

          <p class="etf-tool-note">
            依各 ETF 持股揭露計算，非即時成交；跨 ETF 權重加總可超過 100%（滑鼠停駐張數可檢視精確股數）。趨勢圖依各 ETF 各自揭露日結轉，避免揭露日錯位造成假斷層。
            <template v-if="singleStockFlowRows.length && selectedLookupIds.length === 1">持平代表區間前後揭露股數相同。</template>
            <template v-else-if="stockLookupRows.length && selectedLookupIds.length > 1">同列內各股揭露日可能不同。</template>
          </p>
        </section>

        <aside class="etf-tool-card etf-stock-ideas">
          <div class="etf-card-title etf-card-title--wrap">
            <div>
              <h3><Layers3 :size="17" /> 熱門重倉股</h3>
              <span class="etf-scope-meta"><em class="etf-scope-badge">{{ topHoldingsScopeLabel }}</em> · 點一下加入</span>
            </div>
            <div class="etf-segmented-control etf-segmented-control--compact" role="group" aria-label="熱門重倉股範圍">
              <button type="button" :aria-pressed="effectiveTopHoldingsScope === 'all'" @click="emit('top-holdings-scope-change', 'all')">全部 ETF</button>
              <button type="button" :aria-pressed="effectiveTopHoldingsScope === 'active'" @click="emit('top-holdings-scope-change', 'active')">僅主動式</button>
            </div>
          </div>
          <div v-if="topHoldingsLoading" class="etf-inline-state"><LoaderCircle :size="20" class="is-spinning" aria-hidden="true" /> 正在載入…</div>
          <div v-else-if="topHoldingsError" class="etf-inline-alert" role="alert"><span>重倉排行暫時無法載入。</span><button type="button" @click="emit('retry-top-holdings')">重試</button></div>
          <div v-else-if="!topHoldingIdeas.length" class="etf-empty-state etf-empty-state--compact"><Layers3 :size="26" /><strong>排行資料待補</strong></div>
          <div v-else class="etf-stock-idea-list">
            <button
              v-for="item in topHoldingIdeas"
              :key="item.stock_id"
              type="button"
              :disabled="selectedLookupIds.includes(String(item.stock_id)) || selectedLookupIds.length >= 3"
              @click="addLookupStock(item)"
            >
              <span><strong class="num">{{ item.stock_id }}</strong>{{ item.stock_name }}</span>
              <small class="num">{{ item.etf_count }} 檔 ETF · 合計 {{ unsignedPercent(item.total_weight_pct) }}</small>
            </button>
          </div>
        </aside>
      </div>
    </template>

    <template v-else-if="mode === 'retirement'">
      <header class="etf-tool-head">
        <div><h2>退休試算</h2><span>調整投入頻率、報酬、費用與通膨假設，檢視名目與實質購買力結果</span></div>
      </header>
      <div class="etf-retirement-layout">
        <section class="etf-tool-card etf-retirement-form">
          <div class="etf-card-title"><h3><SlidersHorizontal :size="17" /> 試算條件</h3><span>數字皆可自訂</span></div>
          <label>參考 ETF<select v-model="retirementEtfId"><option value="">自訂報酬率</option><option v-for="item in retirementItems" :key="item.etf_id" :value="item.etf_id">{{ item.etf_id }} {{ item.name }}</option></select></label>
          <div v-if="retirementReferenceInfo" class="etf-ref-box">
            <div class="etf-ref-row">
              <span>{{ retirementReferenceInfo.basis }}</span>
              <strong class="num">{{ retirementReferenceInfo.returnText }}</strong>
            </div>
            <div class="etf-ref-row">
              <span>近 12 月現金配息／收盤價</span>
              <strong class="num">{{ retirementReferenceInfo.dividendText }}</strong>
            </div>
            <p class="etf-ref-status" :class="{ 'is-warn': !retirementReferenceInfo.autoFilled }">{{ retirementReferenceInfo.historyText }}</p>
          </div>
          <div class="etf-input-grid">
            <label>初始本金（元）<input v-model.number="retirementInput.initialCapital" type="number" min="0" step="10000" /></label>
            <label>
              定期投入頻率
              <select v-model="retirementInput.contributionFrequency">
                <option value="monthly">每月</option>
                <option value="quarterly">每季</option>
                <option value="annual">每年</option>
              </select>
            </label>
            <label>
              {{ contributionInputLabel }}
              <input v-model.number="retirementInput.periodicContribution" type="number" min="0" step="1000" />
              <small class="etf-input-helper num">相當於每年投入 {{ formatMoney(retirementResult.annualContribution) }} 元</small>
            </label>
            <label>投資年數<input v-model.number="retirementInput.years" type="number" min="1" max="60" /></label>
            <label>年化報酬率（%）<input v-model.number="retirementInput.annualReturnPct" type="number" min="-95" max="100" step="0.1" @input="retirementReturnAutoFilled = false" /></label>
            <label>年費用率（%）<input v-model.number="retirementInput.annualFeePct" type="number" min="0" max="10" step="0.01" /></label>
            <label>通膨率（%）<input v-model.number="retirementInput.inflationPct" type="number" min="-5" max="20" step="0.1" /></label>
            <label>退休提領率（%）<input v-model.number="retirementInput.withdrawalRatePct" type="number" min="0" max="20" step="0.1" /></label>
          </div>
          <p class="etf-tool-note">預設 0.30% 年費用率為一般 ETF 假設值（後端不含各檔實際內扣費用，請依各基金公開說明書自行調整）。</p>
        </section>

        <section class="etf-tool-card etf-retirement-result">
          <span class="num">{{ retirementResult.years }} 年後預估資產（名目）</span>
          <strong class="num">{{ formatMoney(retirementResult.projectedValue) }} 元</strong>
          <div class="etf-kpi-grid etf-kpi-grid--result">
            <article><span>累計投入本金</span><strong class="num">{{ formatMoney(retirementResult.totalContribution, { compact: true }) }}</strong></article>
            <article><span>預估複利增值</span><strong class="num" :class="metricTone(retirementResult.projectedGain)">{{ formatMoney(retirementResult.projectedGain, { compact: true }) }}</strong></article>
            <article><span>通膨後實質資產</span><strong class="num">{{ formatMoney(retirementResult.realValue, { compact: true }) }}</strong><small>折算今日購買力</small></article>
            <article><span>名目試算月提領</span><strong class="num">{{ formatMoney(retirementResult.monthlyWithdrawal, { compact: true }) }}</strong><small>依未來名目資產</small></article>
            <article class="etf-kpi-result--wide"><span>實質購買力月提領</span><strong class="num">{{ formatMoney(retirementResult.realMonthlyWithdrawal, { compact: true }) }}</strong><small>扣除通膨後折算今日物價之每月提領力</small></article>
          </div>

          <div class="etf-projection-meta">
            <div class="etf-projection-legend">
              <span><i class="etf-legend-swatch etf-legend-swatch--principal"></i>累計本金</span>
              <span><i class="etf-legend-swatch etf-legend-swatch--gain"></i>複利增值</span>
            </div>
            <div v-if="activeRetirementPoint" class="etf-projection-readout num">
              第 {{ activeRetirementPoint.year }} 年 · 名目 {{ formatMoney(activeRetirementPoint.balance, { compact: true }) }} · 本金 {{ formatMoney(activeRetirementPoint.contributed, { compact: true }) }} · 增值 {{ formatMoney(activeRetirementPoint.gain, { compact: true }) }} · 實質 {{ formatMoney(activeRetirementPoint.realBalance, { compact: true }) }}
            </div>
          </div>

          <div class="etf-projection-chart" aria-label="退休資產逐年試算">
            <span
              v-for="point in retirementChartPoints"
              :key="point.year"
              tabindex="0"
              role="img"
              class="etf-proj-col"
              :class="{ 'is-active': activeRetirementPoint?.year === point.year }"
              :aria-label="`第 ${point.year} 年，名目資產 ${formatMoney(point.balance)} 元，累計本金 ${formatMoney(point.contributed)} 元`"
              @mouseenter="hoveredRetirementYear = point.year"
              @focus="hoveredRetirementYear = point.year"
              @mouseleave="hoveredRetirementYear = null"
              @blur="hoveredRetirementYear = null"
            >
              <span class="etf-proj-stack" :style="{ height: `${retirementBarFor(point).totalPct}%` }">
                <i v-if="retirementBarFor(point).gainPct > 0" class="etf-proj-gain" :style="{ flexGrow: retirementBarFor(point).gainPct }"></i>
                <i
                  class="etf-proj-principal"
                  :class="{ 'is-loss': retirementBarFor(point).isLoss }"
                  :style="{ flexGrow: Math.max(0.01, retirementBarFor(point).principalPct) }"
                ></i>
              </span>
              <small class="num">{{ point.year }}</small>
            </span>
          </div>

          <div class="etf-sensitivity-block" aria-label="年化報酬率 ±2% 敏感度分析">
            <h4>報酬率 ±2% 敏感度比較</h4>
            <div class="etf-sensitivity-grid">
              <article
                v-for="scenario in retirementSensitivity"
                :key="scenario.key"
                :class="{ 'is-base': scenario.key === 'base' }"
              >
                <span class="num">{{ scenario.label }}（{{ scenario.annualReturnPct.toFixed(1) }}%）</span>
                <strong class="num">{{ formatMoney(scenario.projectedValue, { compact: true }) }}</strong>
                <small class="num">實質 {{ formatMoney(scenario.realValue, { compact: true }) }} · 實質月領 {{ formatMoney(scenario.realMonthlyWithdrawal, { compact: true }) }}</small>
              </article>
            </div>
          </div>

          <p class="etf-warning-note"><TriangleAlert :size="15" /> 情境試算非收益保證或投資建議，歷史資料不代表未來。</p>
        </section>
      </div>
    </template>
  </section>
</template>

<script setup>
import { computed, reactive, ref, watch } from "vue";
import {
  ArrowLeftRight,
  CalendarDays,
  Clock3,
  Database,
  ExternalLink,
  Layers3,
  LineChart,
  LoaderCircle,
  Search,
  SearchCheck,
  ShieldCheck,
  SlidersHorizontal,
  Star,
  TriangleAlert,
  X,
} from "@lucide/vue";
import StockSearch from "../StockSearch.vue";
import EtfPerformanceChart from "./EtfPerformanceChart.vue";
import {
  STOCK_TREND_WINDOWS,
  alignSimilarityPair,
  buildStockEtfExitRows,
  buildStockEtfFlowRows,
  buildStockEtfIntersection,
  buildStockTrendSeries,
  calculateHoldingSimilarity,
  calculateRetirementProjection,
  calculateRetirementSensitivity,
  canAutoFillRetirementReturn,
  classifyDividendStatus,
  computeCalmarRatio,
  computeReturnVolRatio,
  defaultPerformanceSelectionIds,
  diagnoseSimilarityPair,
  divergingBarLayout,
  dividendCountdownStatus,
  filterAndSortDividends,
  formatDistributionFrequency,
  formatExactSharesTooltip,
  formatLots,
  formatMetricPercent,
  formatMoney,
  getStockTrendWindowSummary,
  isSameEtfPair,
  isToolkitPairReady,
  isToolkitPairSameDate,
  performanceValue,
  resolveNormalizedHoldingWeight,
  resolvePerformancePreset,
  resolveStockTrendWindow,
  retirementBarSegments,
  similarityPairRank,
  stockTrendWindowMeta,
  summarizeStockTrendBadge,
} from "./etfToolModel.js";

const props = defineProps({
  mode: { type: String, required: true },
  toolkit: { type: Object, default: () => ({}) },
  recommendations: { type: Object, default: () => ({ items: [] }) },
  overview: { type: Array, default: () => [] },
  ranking: { type: Object, default: () => ({ buys: [], sells: [] }) },
  rankingDays: { type: Number, default: 1 },
  rankingOnlyActive: { type: Boolean, default: false },
  rankingError: { type: String, default: "" },
  topHoldings: { type: Object, default: () => ({ items: [] }) },
  topHoldingsScope: { type: String, default: "all" },
  topHoldingsFallbackActive: { type: Boolean, default: false },
  topHoldingsLoading: { type: Boolean, default: false },
  topHoldingsError: { type: String, default: "" },
  diffs: { type: Object, default: () => ({}) },
  diffErrors: { type: Object, default: () => ({}) },
  comparisonIds: { type: Array, default: () => [] },
  maxCompare: { type: Number, default: 5 },
  toolkitLoaded: { type: Boolean, default: null },
  toolkitLoading: { type: Boolean, default: false },
  toolkitError: { type: String, default: "" },
  stockLookups: { type: Object, default: () => ({}) },
  stockLookupErrors: { type: Object, default: () => ({}) },
  loadingLookupIds: { type: Array, default: () => [] },
  loadingDetail: { type: Boolean, default: false },
  loadingDiffIds: { type: Array, default: null },
  initialLookupIds: { type: Array, default: () => [] },
  focusRequest: { type: Object, default: null },
});

const emit = defineEmits([
  "consume-focus",
  "lookup-ids-change",
  "lookup-stock",
  "open-etf",
  "open-stock-lookup",
  "ranking-change",
  "request-diff",
  "retry-lookup",
  "retry-ranking",
  "retry-toolkit",
  "retry-top-holdings",
  "toggle-compare",
  "top-holdings-scope-change",
]);

const overviewQuery = ref("");
const overviewTypeFilter = ref("all");
const overviewSortKey = ref("etf_id");
const overviewSortDir = ref("asc");
const showAllOverview = ref(false);
const overviewLimit = 24;
const showAllTopHoldings = ref(false);
const topHoldingsLimit = 12;
const expandedFlowKey = ref("");

const dividendQuery = ref("");
const dividendRange = ref("upcoming");
const dividendTypeFilter = ref("all");
const dividendFreqFilter = ref("all");
const dividendPageLimit = ref(120);
const showAllDividendSummary = ref(false);
const dividendSummaryLimit = 16;

const performanceHorizon = ref("1y");
const performanceBasis = ref("total_return");
const performanceSelections = reactive(["", "", "", "", ""]);

const similarityLeft = ref("");
const similarityRight = ref("");
let similarityPairUserSelected = false;
const similarityExpandedDiff = ref(false);
const allowCrossDatePreview = ref(false);
const showAllCommonHoldings = ref(false);

const lookupInput = ref("");
const lookupSearch = ref(null);
const lookupValidation = ref("");
const selectedLookupIds = ref([]);
const lookupStockNames = reactive({});
const flowTypeFilter = ref("all");
const flowDirectionFilter = ref("all");
const lookupWindowUser = ref("");
const hoveredTrendDate = ref("");

const retirementEtfId = ref("");
const lastHydratedRetirementEtfId = ref("");
const retirementReturnAutoFilled = ref(false);
const hoveredRetirementYear = ref(null);
let lastConsumedFocusSeq = 0;
const rankingDaysLocal = ref(props.rankingDays);
const rankingOnlyActiveLocal = ref(props.rankingOnlyActive);
const retirementInput = reactive({
  initialCapital: 300_000,
  contributionFrequency: "monthly",
  periodicContribution: 10_000,
  years: 20,
  annualReturnPct: 6,
  annualFeePct: 0.3,
  inflationPct: 2,
  withdrawalRatePct: 4,
});

const performanceHorizons = [
  { value: "1m", label: "近 1 月" },
  { value: "3m", label: "近 3 月" },
  { value: "6m", label: "近 6 月" },
  { value: "ytd", label: "今年以來 (YTD)" },
  { value: "1y", label: "近 1 年" },
  { value: "3y", label: "近 3 年" },
  { value: "5y", label: "近 5 年" },
  { value: "available_history", label: "可用全期間" },
];
const dividendRanges = [
  { value: "upcoming", label: "即將除息" },
  { value: "recent", label: "近 90 天" },
  { value: "year", label: "近 1 年" },
  { value: "all", label: "全部" },
];

const recommendationDate = computed(() => props.recommendations?.as_of || props.recommendations?.holdings_latest_date);
const performanceItems = computed(() => props.toolkit?.performance?.items || []);
const retirementItems = computed(() => props.toolkit?.retirement_calculator?.items || []);
const dividendItems = computed(() => props.toolkit?.dividend_calendar?.items || []);
const isCompareFull = computed(() => (props.comparisonIds || []).length >= props.maxCompare);
const effectiveTopHoldingsScope = computed(() => (
  props.topHoldingsFallbackActive ? "active" : (props.topHoldingsScope === "active" ? "active" : "all")
));
const topHoldingsScopeLabel = computed(() => (
  effectiveTopHoldingsScope.value === "active" ? "僅主動式 ETF" : "全部追蹤 ETF"
));

const performanceById = computed(() => new Map(
  performanceItems.value
    .filter((item) => String(item?.etf_id || "").trim())
    .map((item) => [String(item.etf_id).trim(), item]),
));
const recommendationById = computed(() => new Map(
  (props.recommendations?.items || [])
    .filter((item) => String(item?.etf_id || "").trim())
    .map((item) => [String(item.etf_id).trim(), item]),
));
const etfOptions = computed(() => {
  const result = new Map();
  for (const source of [props.recommendations?.items || [], props.overview, performanceItems.value]) {
    for (const item of source) {
      const etfId = String(item?.etf_id || "").trim();
      if (!etfId) continue;
      result.set(etfId, { ...(result.get(etfId) || {}), ...item, etf_id: etfId, name: item.name || result.get(etfId)?.name || "名稱待補" });
    }
  }
  return [...result.values()].sort((a, b) => a.etf_id.localeCompare(b.etf_id, "zh-Hant", { numeric: true }));
});
const etfNameById = computed(() => new Map(etfOptions.value.map((item) => [item.etf_id, item.name])));
const etfActiveById = computed(() => new Map(etfOptions.value.map((item) => [item.etf_id, Boolean(item.is_active)])));
const etfFrequencyById = computed(() => new Map(
  performanceItems.value
    .filter((item) => String(item?.etf_id || "").trim() && item.distribution_frequency)
    .map((item) => [String(item.etf_id).trim(), item.distribution_frequency]),
));
const topHoldingNameById = computed(() => new Map(
  (props.topHoldings?.items || [])
    .filter((item) => String(item?.stock_id || "").trim() && item?.stock_name)
    .map((item) => [String(item.stock_id).trim(), String(item.stock_name).trim()]),
));

const activeCount = computed(() => etfOptions.value.filter((item) => item.is_active).length);
const passiveCount = computed(() => etfOptions.value.length - activeCount.value);
const comparableCount = computed(() => props.overview.filter((item) => !item.is_baseline).length);
const performanceAvailableCount = computed(() => performanceItems.value.filter((item) => item.latest_close != null && !["stale", "unavailable"].includes(item.status)).length);
const dividendCoverage = computed(() => {
  const start = props.toolkit?.dividend_calendar?.coverage_start;
  const end = props.toolkit?.dividend_calendar?.coverage_end;
  return start && end ? `${start}～${end}` : "官方資料待同步";
});
const dividendSource = computed(() => {
  const direct = props.toolkit?.dividend_calendar?.source_url;
  if (direct) return direct;
  const sources = Array.isArray(props.toolkit?.sources) ? props.toolkit.sources : [];
  return sources.find((source) => String(source?.name || "").includes("e添富"))?.url
    || dividendItems.value.find((item) => item?.source_url)?.source_url;
});

const modeNeedsToolkit = computed(() => ["overview", "dividends", "performance", "similarity", "retirement"].includes(props.mode));
const toolkitPending = computed(() => (
  props.toolkitLoading || (props.toolkitLoaded === false && !props.toolkitError)
));
const toolkitReadiness = computed(() => {
  if (props.toolkitLoading) return { label: "正在載入功能資料", detail: "請稍候。", tone: "loading" };
  if (props.toolkitError) return { label: "功能資料載入失敗", detail: "目前保留已載入內容；可重新載入。", tone: "error" };
  const availability = props.toolkit?.availability || {};
  const statusLabels = { ready: "資料就緒", limited: "資料有限", partial: "部分就緒", stale: "資料落後", unavailable: "資料待補" };
  const statusTones = { ready: "ready", limited: "warning", partial: "warning", stale: "warning", unavailable: "warning" };
  if (props.toolkitLoaded === false && !props.toolkit?.as_of) return { label: "功能資料待載入", detail: "切換到這個工具時才會下載。", tone: "loading" };
  const asOfLabel = props.toolkit?.as_of || "待補";
  if (props.mode === "dividends") {
    const status = availability.dividend_calendar || "unavailable";
    return { label: statusLabels[status] || "資料狀態待確認", detail: `已涵蓋 ${availability.dividend_covered_etf_count ?? 0}/${availability.dividend_tracked_etf_count ?? 0} 檔 ETF；資料日 ${asOfLabel}。`, tone: statusTones[status] || "warning" };
  }
  if (props.mode === "performance") {
    const status = availability.performance || "unavailable";
    const current = availability.performance_current_etf_count ?? 0;
    const eligible = availability.performance_eligible_etf_count ?? 0;
    return { label: statusLabels[status] || "資料狀態待確認", detail: `價格資料 ${current}/${eligible} 檔符合預期日 ${availability.performance_expected_date || asOfLabel}。`, tone: statusTones[status] || "warning" };
  }
  if (props.mode === "similarity") {
    const status = availability.similarity || "unavailable";
    return { label: statusLabels[status] || "資料狀態待確認", detail: `可用配對 ${availability.similarity_ready_pair_count ?? 0} 組；每組仍需同日且持股覆蓋達門檻。`, tone: statusTones[status] || "warning" };
  }
  if (props.mode === "retirement") {
    const status = availability.retirement_calculator || "unavailable";
    return { label: statusLabels[status] || "資料狀態待確認", detail: `${availability.retirement_auto_fill_etf_count ?? 0} 檔符合歷史報酬自動帶入條件；其餘保留使用者輸入。`, tone: statusTones[status] || "warning" };
  }
  return { label: "ETF 工具資料已載入", detail: `資料日 ${asOfLabel}；各 ETF 揭露日可能不同。`, tone: "ready" };
});
const showReadinessBanner = computed(() =>
  modeNeedsToolkit.value && (props.toolkitLoading || Boolean(props.toolkitError) || toolkitReadiness.value.tone !== "ready")
);

// Overview joined, filtered & sorted rows (ETF-F11)
const enrichedOverview = computed(() => props.overview.map((item) => {
  const etfId = String(item?.etf_id || "").trim();
  const perf = performanceById.value.get(etfId) || {};
  const rec = recommendationById.value.get(etfId) || {};
  const divStatus = classifyDividendStatus(perf);
  return {
    ...item,
    etf_id: etfId,
    name: item?.name || rec?.name || perf?.name || "名稱待補",
    issuer: item?.issuer || rec?.issuer || "",
    theme: rec?.theme || "",
    latest_close: perf.latest_close ?? null,
    estimated_units_market_value_twd: perf.estimated_units_market_value_twd ?? null,
    trailing_cash_distribution_yield_pct: divStatus.yieldPct,
    dividendStatus: divStatus,
    freshnessBadge: overviewFreshnessBadge(item, rec, perf),
  };
}));
const filteredOverview = computed(() => {
  const query = overviewQuery.value.toLocaleLowerCase("zh-Hant");
  const filtered = enrichedOverview.value.filter((item) => {
    if (overviewTypeFilter.value === "active" && !item.is_active) return false;
    if (overviewTypeFilter.value === "passive" && item.is_active) return false;
    if (!query) return true;
    return [item.etf_id, item.name, item.issuer, item.theme]
      .some((value) => String(value || "").toLocaleLowerCase("zh-Hant").includes(query));
  });
  const key = overviewSortKey.value;
  const dir = overviewSortDir.value === "desc" ? -1 : 1;
  return [...filtered].sort((a, b) => {
    if (key === "etf_id") return dir * a.etf_id.localeCompare(b.etf_id, "zh-Hant", { numeric: true });
    if (key === "as_of") {
      const av = String(a.as_of || "");
      const bv = String(b.as_of || "");
      if (!av && !bv) return a.etf_id.localeCompare(b.etf_id, "zh-Hant", { numeric: true });
      if (!av) return 1;
      if (!bv) return -1;
      return dir * av.localeCompare(bv) || a.etf_id.localeCompare(b.etf_id, "zh-Hant", { numeric: true });
    }
    const av = parseStrictFinite(a[key]);
    const bv = parseStrictFinite(b[key]);
    if (av === null && bv === null) return a.etf_id.localeCompare(b.etf_id, "zh-Hant", { numeric: true });
    if (av === null) return 1;
    if (bv === null) return -1;
    return dir * (av - bv) || a.etf_id.localeCompare(b.etf_id, "zh-Hant", { numeric: true });
  });
});
const displayedOverview = computed(() => showAllOverview.value ? filteredOverview.value : filteredOverview.value.slice(0, overviewLimit));
const displayedTopHoldings = computed(() => {
  const list = props.topHoldings?.items || [];
  return showAllTopHoldings.value ? list : list.slice(0, topHoldingsLimit);
});

// Stock-lookup (ETF-F4, ETF-F9, ETF-F11)
const topHoldingIdeas = computed(() => (props.topHoldings?.items || []).slice(0, 16));
const lookupWindowOptions = STOCK_TREND_WINDOWS.map((key) => stockTrendWindowMeta(key));
const selectedLookupPayloads = computed(() => selectedLookupIds.value.map((stockId) => props.stockLookups?.[stockId]).filter(Boolean));
const activeLookupWindow = computed(() => {
  if (STOCK_TREND_WINDOWS.includes(lookupWindowUser.value)) {
    return lookupWindowUser.value;
  }
  for (const payload of selectedLookupPayloads.value) {
    const preferred = resolveStockTrendWindow(payload);
    if (preferred !== "1d") return preferred;
  }
  return "1d";
});
const activeLookupWindowMeta = computed(() => stockTrendWindowMeta(activeLookupWindow.value));

const stockLookupSummaries = computed(() => selectedLookupIds.value.map((stockId) => {
  const payload = props.stockLookups?.[stockId];
  const items = Array.isArray(payload?.items) ? payload.items : [];
  const recentExits = Array.isArray(payload?.recent_exits) ? payload.recent_exits : [];
  const activeType = selectedLookupIds.value.length === 1 ? flowTypeFilter.value : "all";
  const winSummary = getStockTrendWindowSummary(payload, activeLookupWindow.value, { typeFilter: activeType });
  const windowSummaries = STOCK_TREND_WINDOWS.map((key) => (
    getStockTrendWindowSummary(payload, key, { typeFilter: activeType })
  ));
  const trendBadge = payload ? summarizeStockTrendBadge(payload, { window: activeLookupWindow.value, typeFilter: activeType }) : null;

  const filteredHoldings = activeType === "active"
    ? items.filter((it) => Boolean(it?.is_active))
    : (activeType === "passive" ? items.filter((it) => !it?.is_active) : items);
  const parsedWeight = activeType === "all"
    ? (parseStrictFinite(payload?.total_weight_pct) ?? items.reduce((sum, item) => sum + (parseStrictFinite(item?.weight_pct) ?? 0), 0))
    : filteredHoldings.reduce((sum, item) => sum + (parseStrictFinite(item?.weight_pct) ?? 0), 0);
  const holderCount = activeType === "all"
    ? (parseStrictFinite(payload?.holder_count) ?? items.length)
    : filteredHoldings.length;

  const dates = [
    ...items.map((item) => String(item?.as_of || "")),
    ...recentExits.map((item) => String(item?.cur_date || "")),
    String(payload?.trend?.last_date || ""),
  ].filter(Boolean).sort();

  return {
    stock_id: stockId,
    stock_name: lookupNameFor(stockId),
    signal: winSummary.signal,
    holder_count: holderCount,
    exited_etf_count: winSummary.exited_etf_count,
    total_weight_pct: parsedWeight,
    net_change_shares: winSummary.net_change_shares,
    buying_etf_count: winSummary.buying_etf_count,
    selling_etf_count: winSummary.selling_etf_count,
    new_entry_count: winSummary.new_entry_count,
    window_label: winSummary.label,
    window_short_label: winSummary.shortLabel,
    window_start_date: winSummary.start_date,
    window_end_date: winSummary.end_date,
    trendBadge,
    windowSummaries,
    latest_as_of: dates.slice(-1)[0] || null,
    loading: props.loadingLookupIds.includes(stockId),
    error: props.stockLookupErrors?.[stockId] || "",
  };
}));
const stockLookupPending = computed(() => selectedLookupIds.value.some((stockId) => props.loadingLookupIds.includes(stockId) || (!props.stockLookups?.[stockId] && !props.stockLookupErrors?.[stockId])));
const stockLookupHasErrors = computed(() => selectedLookupIds.value.some((stockId) => Boolean(props.stockLookupErrors?.[stockId])));
const stockLookupRows = computed(() => selectedLookupPayloads.value.length === selectedLookupIds.value.length && !stockLookupHasErrors.value
  ? buildStockEtfIntersection(selectedLookupPayloads.value, { window: activeLookupWindow.value })
  : []);
const singleStockPayload = computed(() => (
  selectedLookupIds.value.length === 1 ? (props.stockLookups?.[selectedLookupIds.value[0]] || null) : null
));
const singleStockTrendSeries = computed(() => (
  singleStockPayload.value
    ? buildStockTrendSeries(singleStockPayload.value, { typeFilter: flowTypeFilter.value })
    : null
));
const singleStockHasHistory = computed(() => Boolean(singleStockTrendSeries.value?.points?.length));
const singleStockWindowRangeText = computed(() => {
  const summary = stockLookupSummaries.value[0];
  if (summary?.window_start_date && summary?.window_end_date) {
    return `（${summary.window_start_date} ～ ${summary.window_end_date}）`;
  }
  return "";
});
const singleStockTrendChart = computed(() => {
  const series = singleStockTrendSeries.value;
  if (!series || !series.hasEnoughPoints) return null;
  const pts = series.points;
  const left = 14;
  const right = 594;
  const top = 14;
  const lineBottom = 114;
  const barTop = 128;
  const barBottom = 186;
  const barZeroY = (barTop + barBottom) / 2;
  const barHalfH = (barBottom - barTop) / 2 - 2;
  const plotW = right - left;
  const stepX = pts.length > 1 ? plotW / (pts.length - 1) : 0;
  const barW = Math.max(4, Math.min(16, (plotW / Math.max(pts.length, 1)) * 0.62));
  const hitW = Math.max(12, plotW / Math.max(pts.length, 1));
  const sharesRange = Math.max(1, series.maxShares - series.minShares);
  const maxAbsDelta = Math.max(1, series.maxAbsDelta);

  const yForShares = (val) => {
    if (val === null || !Number.isFinite(val)) return null;
    const ratio = (val - series.minShares) / sharesRange;
    return Number((lineBottom - ratio * (lineBottom - top)).toFixed(2));
  };

  const coords = pts.map((pt, idx) => {
    const x = Number((pts.length > 1 ? left + idx * stepX : left + plotW / 2).toFixed(2));
    const y = yForShares(pt.shares);
    const delta = pt.netChangeShares;
    let barY = barZeroY - 1;
    let barH = 2;
    let barTone = "is-flat";
    if (delta !== null && delta !== 0) {
      const scaled = Math.max(2.5, (Math.abs(delta) / maxAbsDelta) * barHalfH);
      if (delta > 0) {
        barY = Number((barZeroY - scaled).toFixed(2));
        barH = Number(scaled.toFixed(2));
        barTone = "is-buy";
      } else {
        barY = Number(barZeroY.toFixed(2));
        barH = Number(scaled.toFixed(2));
        barTone = "is-sell";
      }
    }
    return {
      ...pt,
      x,
      y,
      barX: Number((x - barW / 2).toFixed(2)),
      barY,
      barW: Number(barW.toFixed(2)),
      barH,
      barTone,
      hitX: Number((x - hitW / 2).toFixed(2)),
      hitW: Number(hitW.toFixed(2)),
    };
  });

  const validCoords = coords.filter((pt) => pt.y !== null);
  const linePath = validCoords.length >= 2
    ? validCoords.map((pt, idx) => `${idx === 0 ? "M" : "L"}${pt.x} ${pt.y}`).join(" ")
    : "";
  const areaPath = validCoords.length >= 2
    ? `${linePath} L${validCoords[validCoords.length - 1].x} ${lineBottom} L${validCoords[0].x} ${lineBottom} Z`
    : "";

  const midShares = (series.minShares + series.maxShares) / 2;
  const formatAxisLots = (sharesVal) => {
    const lots = sharesVal / 1_000;
    if (!Number.isFinite(lots)) return "—";
    if (Math.abs(lots) >= 10_000) return `${(lots / 10_000).toFixed(1)}萬張`;
    if (Math.abs(lots) >= 100) return `${Math.round(lots).toLocaleString("zh-TW")}張`;
    return `${Number(lots.toFixed(1)).toLocaleString("zh-TW")}張`;
  };
  const yTicks = [
    { y: top, label: formatAxisLots(series.maxShares) },
    { y: Number(((top + lineBottom) / 2).toFixed(2)), label: formatAxisLots(midShares) },
    { y: lineBottom, label: formatAxisLots(series.minShares) },
  ];

  const tickIndices = new Set([0, pts.length - 1]);
  if (pts.length >= 5) {
    tickIndices.add(Math.floor((pts.length - 1) * 0.25));
    tickIndices.add(Math.floor((pts.length - 1) * 0.5));
    tickIndices.add(Math.floor((pts.length - 1) * 0.75));
  } else if (pts.length >= 3) {
    tickIndices.add(Math.floor((pts.length - 1) / 2));
  }
  const xTicks = [...tickIndices]
    .sort((a, b) => a - b)
    .map((idx) => ({ date: coords[idx].date, x: coords[idx].x, label: coords[idx].shortDate }));

  return {
    left,
    right,
    top,
    lineBottom,
    barTop,
    barBottom,
    barZeroY,
    coords,
    linePath,
    areaPath,
    yTicks,
    xTicks,
  };
});
const activeTrendCoord = computed(() => {
  const chart = singleStockTrendChart.value;
  if (!chart || !chart.coords.length) return null;
  if (hoveredTrendDate.value) {
    const match = chart.coords.find((pt) => pt.date === hoveredTrendDate.value);
    if (match) return match;
  }
  return chart.coords[chart.coords.length - 1];
});
const activeTrendPoint = computed(() => activeTrendCoord.value || null);

const singleStockFlowRows = computed(() => selectedLookupIds.value.length === 1
  ? buildStockEtfFlowRows(props.stockLookups?.[selectedLookupIds.value[0]], { window: activeLookupWindow.value })
  : []);
const singleStockExitRows = computed(() => selectedLookupIds.value.length === 1
  ? buildStockEtfExitRows(props.stockLookups?.[selectedLookupIds.value[0]], { window: activeLookupWindow.value })
  : []);
const filteredSingleStockFlowRows = computed(() => singleStockFlowRows.value.filter((item) => {
  if (flowTypeFilter.value === "active" && !item.is_active) return false;
  if (flowTypeFilter.value === "passive" && item.is_active) return false;
  if (flowDirectionFilter.value === "buy") return item.window_change_shares !== null && item.window_change_shares > 0;
  if (flowDirectionFilter.value === "sell") return item.window_change_shares !== null && item.window_change_shares < 0;
  if (flowDirectionFilter.value === "flat") return item.window_change_shares === 0;
  return true;
}));
const filteredSingleStockExitRows = computed(() => singleStockExitRows.value.filter((item) => {
  if (flowTypeFilter.value === "active" && !item.is_active) return false;
  if (flowTypeFilter.value === "passive" && item.is_active) return false;
  return true;
}));
const showSingleStockHoldingsTable = computed(() => (
  flowDirectionFilter.value !== "exit" && filteredSingleStockFlowRows.value.length > 0
));
const showSingleStockExitsCallout = computed(() => (
  (flowDirectionFilter.value === "all" || flowDirectionFilter.value === "exit")
  && filteredSingleStockExitRows.value.length > 0
));
const isSingleStockFilterEmpty = computed(() => (
  selectedLookupIds.value.length === 1
  && (singleStockFlowRows.value.length > 0 || singleStockExitRows.value.length > 0)
  && !showSingleStockHoldingsTable.value
  && !showSingleStockExitsCallout.value
));
const multiStockExitHighlights = computed(() => {
  if (selectedLookupIds.value.length < 2) return [];
  const list = [];
  for (const stockId of selectedLookupIds.value) {
    const payload = props.stockLookups?.[stockId];
    const exits = buildStockEtfExitRows(payload, { window: activeLookupWindow.value });
    const stockName = lookupNameFor(stockId);
    for (const exit of exits) {
      list.push({ stock_id: stockId, stock_name: stockName, ...exit });
    }
  }
  return list;
});

// Dividends (ETF-F5, ETF-F12)
const upcomingDividendsAll = computed(() => filterAndSortDividends(dividendItems.value, { range: "upcoming" }));
const upcomingDividendCount = computed(() => upcomingDividendsAll.value.length);
const nextUpcomingDividend = computed(() => upcomingDividendsAll.value[0] || null);
const dividendSummaryItems = computed(() => performanceItems.value.map((item) => {
  const etfId = String(item?.etf_id || "").trim();
  const status = classifyDividendStatus(item);
  return {
    ...item,
    etf_id: etfId,
    name: item?.name || etfNameById.value.get(etfId) || "名稱待補",
    is_active: typeof item?.is_active === "boolean" ? item.is_active : Boolean(etfActiveById.value.get(etfId)),
    dividendStatus: status,
  };
}));
const ttmDividendStats = computed(() => {
  let paying = 0;
  let zero = 0;
  let missing = 0;
  for (const item of dividendSummaryItems.value) {
    if (item.dividendStatus.state === "paying") paying += 1;
    else if (item.dividendStatus.state === "zero") zero += 1;
    else missing += 1;
  }
  return { paying, zero, missing };
});
const filteredDividends = computed(() => filterAndSortDividends(dividendItems.value, {
  query: dividendQuery.value,
  range: dividendRange.value,
  type: dividendTypeFilter.value,
  frequency: dividendFreqFilter.value,
  frequencyByEtf: etfFrequencyById.value,
  activeByEtf: etfActiveById.value,
}));
const displayedDividends = computed(() => filteredDividends.value.slice(0, dividendPageLimit.value));
const hasDividendSubFilters = computed(() => Boolean(
  dividendQuery.value || dividendTypeFilter.value !== "all" || dividendFreqFilter.value !== "all",
));
const dividendEmptyFallback = computed(() => {
  if (dividendRange.value !== "upcoming" || !dividendItems.value.length) return null;
  const opts = {
    query: dividendQuery.value,
    type: dividendTypeFilter.value,
    frequency: dividendFreqFilter.value,
    frequencyByEtf: etfFrequencyById.value,
    activeByEtf: etfActiveById.value,
  };
  const recentCount = filterAndSortDividends(dividendItems.value, { ...opts, range: "recent" }).length;
  if (recentCount > 0) return { range: "recent", label: `切換查看近 90 天（${recentCount} 筆）` };
  const yearCount = filterAndSortDividends(dividendItems.value, { ...opts, range: "year" }).length;
  if (yearCount > 0) return { range: "year", label: `切換查看近 1 年（${yearCount} 筆）` };
  const allCount = filterAndSortDividends(dividendItems.value, { ...opts, range: "all" }).length;
  if (allCount > 0) return { range: "all", label: `切換查看全部歷史（${allCount} 筆）` };
  return null;
});
const filteredDividendSummaryItems = computed(() => {
  const query = dividendQuery.value.toLocaleLowerCase("zh-Hant");
  return dividendSummaryItems.value
    .filter((item) => {
      if (dividendTypeFilter.value === "active" && !item.is_active) return false;
      if (dividendTypeFilter.value === "passive" && item.is_active) return false;
      if (dividendFreqFilter.value !== "all") {
        const freq = String(item.distribution_frequency || "");
        if (dividendFreqFilter.value === "irregular") {
          if (freq !== "irregular" && freq !== "bimonthly_or_irregular") return false;
        } else if (freq !== dividendFreqFilter.value) {
          return false;
        }
      }
      if (!query) return true;
      return [item.etf_id, item.name].some((v) => String(v || "").toLocaleLowerCase("zh-Hant").includes(query));
    })
    .sort((a, b) => {
      const ay = a.dividendStatus.yieldPct;
      const by = b.dividendStatus.yieldPct;
      if (ay === null && by === null) return a.etf_id.localeCompare(b.etf_id, "zh-Hant", { numeric: true });
      if (ay === null) return 1;
      if (by === null) return -1;
      return by - ay || a.etf_id.localeCompare(b.etf_id, "zh-Hant", { numeric: true });
    });
});
const displayedDividendSummaryItems = computed(() => (
  showAllDividendSummary.value ? filteredDividendSummaryItems.value : filteredDividendSummaryItems.value.slice(0, dividendSummaryLimit)
));

// Performance (ETF-F8)
const selectedPerformanceItems = computed(() => {
  const seen = new Set();
  const selected = [];
  for (const id of performanceSelections) {
    const item = performanceItems.value.find((candidate) => candidate.etf_id === id);
    if (!item || seen.has(item.etf_id)) continue;
    seen.add(item.etf_id);
    selected.push(item);
  }
  return selected;
});
const performanceValues = computed(() => selectedPerformanceItems.value.map((item) => performanceValue(item, performanceHorizon.value, performanceBasis.value)));
const horizonLabel = computed(() => performanceHorizons.find((item) => item.value === performanceHorizon.value)?.label || "所選期間");
const discontinuousSelectedItems = computed(() => selectedPerformanceItems.value.filter((item) => Boolean(item?.discontinuity_detected)));
const availablePerformancePresets = computed(() => {
  const defs = [
    { key: "top_score", label: "盤面適配 Top 3" },
    { key: "high_dividend", label: "高股息代表" },
    { key: "market_cap", label: "市值／科技代表" },
    { key: "active_top", label: "主動式焦點" },
  ];
  return defs
    .map((def) => ({
      ...def,
      ids: resolvePerformancePreset(def.key, performanceItems.value, props.recommendations?.items || []),
    }))
    .filter((preset) => preset.ids.length >= 2);
});

// Similarity (ETF-F1, ETF-F13)
const similarityOptions = computed(() => {
  const ids = new Set(props.overview.map((item) => String(item?.etf_id || "")).filter(Boolean));
  if (!ids.size) {
    for (const pair of props.toolkit?.similarity?.pairs || []) {
      ids.add(String(pair.left_etf_id || pair.etf_id_a || pair.etf_a || ""));
      ids.add(String(pair.right_etf_id || pair.etf_id_b || pair.etf_b || ""));
    }
  }
  return etfOptions.value.filter((item) => ids.has(item.etf_id));
});
const alignedSimilarityPair = computed(() => {
  const raw = (props.toolkit?.similarity?.pairs || [])
    .find((item) => isSameEtfPair(item, similarityLeft.value, similarityRight.value));
  return alignSimilarityPair(raw, similarityLeft.value, similarityRight.value);
});
const hasBothSimilarityDiffs = computed(() => Boolean(
  similarityLeft.value
  && similarityRight.value
  && similarityLeft.value !== similarityRight.value
  && props.diffs[similarityLeft.value]
  && props.diffs[similarityRight.value],
));
const diffSimilarityResult = computed(() => {
  if (!hasBothSimilarityDiffs.value) return null;
  return calculateHoldingSimilarity(
    props.diffs[similarityLeft.value],
    props.diffs[similarityRight.value],
    { allowDateMismatch: allowCrossDatePreview.value },
  );
});
const similarityDiagnosis = computed(() => diagnoseSimilarityPair(
  alignedSimilarityPair.value,
  diffSimilarityResult.value,
  { allowDateMismatch: allowCrossDatePreview.value },
));
const similarityPairMeta = computed(() => {
  const diag = similarityDiagnosis.value;
  if (!diag.leftDate && !diag.rightDate && diag.leftCoverage === null && diag.rightCoverage === null) return null;
  return {
    leftDate: diag.leftDate,
    rightDate: diag.rightDate,
    leftCoverage: diag.leftCoverage,
    rightCoverage: diag.rightCoverage,
  };
});
const similarityQualityLabel = computed(() => {
  if (!similarityLeft.value || !similarityRight.value) return "完整持股明細待選擇";
  const status = similarityDiagnosis.value.status;
  if (status === "ready") return "同日完整持股 · 已正規化";
  if (status === "cross_date_preview") return "跨日預覽模式（僅供參考）";
  if (status === "date_mismatch") return "揭露日不一致";
  if (status === "low_coverage") return "權重覆蓋不足 60%";
  return "資料待補";
});
const similarityDiffPending = computed(() => {
  if (Array.isArray(props.loadingDiffIds)) {
    return props.loadingDiffIds.includes(similarityLeft.value) || props.loadingDiffIds.includes(similarityRight.value);
  }
  return Boolean(props.loadingDetail && !hasBothSimilarityDiffs.value);
});
const similarityLoading = computed(() => (
  props.mode === "similarity"
  && !alignedSimilarityPair.value
  && !hasBothSimilarityDiffs.value
  && (toolkitPending.value || similarityDiffPending.value)
));
const similarityDetailLoading = computed(() => (
  similarityExpandedDiff.value && !hasBothSimilarityDiffs.value && similarityDiffPending.value
));
const similarityDiffError = computed(() => {
  if (props.mode !== "similarity") return "";
  const leftErr = similarityLeft.value ? props.diffErrors?.[similarityLeft.value] : "";
  const rightErr = similarityRight.value ? props.diffErrors?.[similarityRight.value] : "";
  return [leftErr, rightErr].filter(Boolean).join("；");
});
function getToolkitPair(leftId, rightId) {
  return (props.toolkit?.similarity?.pairs || [])
    .find((pair) => isSameEtfPair(pair, leftId, rightId)) || null;
}
function markSimilarityPairManual() {
  similarityPairUserSelected = true;
}
function selectSimilarityPartner(etfId) {
  const next = String(etfId || "").trim();
  if (!next || next === similarityLeft.value) return;
  similarityPairUserSelected = true;
  similarityRight.value = next;
}
function maybeUpgradeSimilarityPartner(leftId, { forceDistinct = false } = {}) {
  const left = String(leftId || "").trim();
  if (!left) return;
  const validIds = new Set(similarityOptions.value.map((item) => item.etf_id));
  const currentRight = String(similarityRight.value || "").trim();
  const rightValid = Boolean(
    currentRight
    && currentRight !== left
    && (!validIds.size || validIds.has(currentRight)),
  );
  if (!rightValid) {
    if (forceDistinct || !currentRight || currentRight === left || (validIds.size && !validIds.has(currentRight))) {
      similarityRight.value = pickDistinctSimilarityPartner(left);
    }
    return;
  }
  const currentPair = getToolkitPair(left, currentRight);
  const currentRank = similarityPairRank(currentPair);
  if (currentRank >= 3) return;
  const better = pickDistinctSimilarityPartner(left);
  if (!better || better === currentRight) return;
  const betterPair = getToolkitPair(left, better);
  const betterRank = similarityPairRank(betterPair);
  if (betterRank >= 2 && betterRank > currentRank) {
    similarityRight.value = better;
  }
}
const bestSimilarityMatches = computed(() => {
  const leftItem = performanceById.value.get(similarityLeft.value);
  const raw = Array.isArray(leftItem?.best_similarity_matches) ? leftItem.best_similarity_matches : [];
  const validIds = new Set(similarityOptions.value.map((opt) => opt.etf_id));
  const pairs = props.toolkit?.similarity?.pairs || [];
  const filtered = raw
    .filter((entry) => {
      const id = String(entry?.etf_id || "").trim();
      if (!id || id === similarityLeft.value || (validIds.size && !validIds.has(id))) return false;
      const pair = pairs.find((candidate) => isSameEtfPair(candidate, similarityLeft.value, id));
      return !pair || isToolkitPairReady(pair);
    })
    .sort((a, b) => {
      const pairA = pairs.find((candidate) => isSameEtfPair(candidate, similarityLeft.value, a.etf_id));
      const pairB = pairs.find((candidate) => isSameEtfPair(candidate, similarityLeft.value, b.etf_id));
      const sameA = isToolkitPairSameDate(pairA) ? 0 : 1;
      const sameB = isToolkitPairSameDate(pairB) ? 0 : 1;
      if (sameA !== sameB) return sameA - sameB;
      return (Number(b?.weighted_overlap_pct) || 0) - (Number(a?.weighted_overlap_pct) || 0);
    });
  if (filtered.length) return filtered.slice(0, 3);
  const derived = [];
  for (const pair of pairs) {
    if (!isToolkitPairReady(pair)) continue;
    const a = String(pair?.left_etf_id || pair?.etf_id_a || pair?.etf_a || "").trim();
    const b = String(pair?.right_etf_id || pair?.etf_id_b || pair?.etf_b || "").trim();
    const partner = a === similarityLeft.value ? b : (b === similarityLeft.value ? a : "");
    if (!partner || partner === similarityLeft.value || (validIds.size && !validIds.has(partner))) continue;
    const overlap = Number(pair?.weighted_overlap_pct);
    if (!Number.isFinite(overlap)) continue;
    derived.push({
      etf_id: partner,
      weighted_overlap_pct: overlap,
      _sameDate: isToolkitPairSameDate(pair),
    });
  }
  return derived
    .sort((a, b) => (a._sameDate === b._sameDate ? 0 : (a._sameDate ? -1 : 1))
      || (b.weighted_overlap_pct - a.weighted_overlap_pct)
      || a.etf_id.localeCompare(b.etf_id))
    .slice(0, 3)
    .map(({ _sameDate, ...rest }) => rest);
});
const similarityResult = computed(() => {
  const diag = similarityDiagnosis.value;
  if (diag.status !== "ready" && diag.status !== "cross_date_preview") {
    return { available: false, topCommonHoldings: [], leftOnlyHoldings: [], rightOnlyHoldings: [], leftOnlyCount: 0, rightOnlyCount: 0 };
  }
  if (hasBothSimilarityDiffs.value && diffSimilarityResult.value?.available) {
    return diffSimilarityResult.value;
  }
  const pair = alignedSimilarityPair.value;
  if (pair) {
    return {
      available: true,
      weightedOverlapPct: pair.weighted_overlap_pct,
      cosineSimilarityPct: pair.cosine_similarity_pct,
      holdingJaccardPct: pair.holding_jaccard_pct,
      commonHoldingCount: pair.common_holding_count,
      topCommonHoldings: (pair.top_common_holdings || []).map((item) => ({
        ...item,
        left_weight_pct: resolveNormalizedHoldingWeight({
          normalized: item.left_normalized_weight_pct,
          weight: item.left_weight_pct ?? item.weight_a_pct,
          raw: item.raw_left_weight_pct,
          coverage: pair.left_weight_coverage_pct,
        }),
        right_weight_pct: resolveNormalizedHoldingWeight({
          normalized: item.right_normalized_weight_pct,
          weight: item.right_weight_pct ?? item.weight_b_pct,
          raw: item.raw_right_weight_pct,
          coverage: pair.right_weight_coverage_pct,
        }),
        shared_weight_pct: item.shared_weight_pct ?? item.overlap_weight_pct,
      })),
      leftOnlyHoldings: [],
      rightOnlyHoldings: [],
      leftOnlyCount: 0,
      rightOnlyCount: 0,
    };
  }
  return { available: false, topCommonHoldings: [], leftOnlyHoldings: [], rightOnlyHoldings: [], leftOnlyCount: 0, rightOnlyCount: 0 };
});
const visibleCommonHoldings = computed(() => {
  const rows = similarityResult.value.topCommonHoldings || [];
  if (hasBothSimilarityDiffs.value && showAllCommonHoldings.value) return rows;
  return rows.slice(0, 12);
});

// Retirement (ETF-F5, ETF-F14)
const contributionInputLabel = computed(() => ({
  monthly: "每月投入（元）",
  quarterly: "每季投入（元）",
  annual: "每年投入（元）",
}[retirementInput.contributionFrequency] || "每期投入（元）"));
const retirementResult = computed(() => calculateRetirementProjection(retirementInput));
const retirementSensitivity = computed(() => calculateRetirementSensitivity(retirementInput, 2));
const retirementSelectedItem = computed(() => retirementItems.value.find((item) => item.etf_id === retirementEtfId.value));
const retirementReferenceInfo = computed(() => {
  const item = retirementSelectedItem.value;
  if (!item) return null;
  const basis = suggestionBasisLabel(item.suggestion_basis || item.reference_basis || item.return_basis || item.basis);
  const referenceReturn = item.reference_annual_return_pct ?? item.suggested_annual_return_pct;
  const divStatus = classifyDividendStatus(item);
  const freqLabel = item.distribution_frequency ? formatDistributionFrequency(item.distribution_frequency, item) : "";
  const dividendText = divStatus.state === "zero"
    ? "近 12 月無現金配息"
    : divStatus.state === "paying"
      ? `${divStatus.label}${freqLabel && freqLabel !== "—" ? `（${freqLabel}）` : ""}`
      : "配息資料待補";
  const parsedReferenceReturn = parseStrictFinite(referenceReturn);
  const autoFilled = canAutoFillRetirementReturn(item) && parsedReferenceReturn !== null;
  return {
    basis,
    returnText: parsedReferenceReturn === null ? "年化參考待補" : formatMetricPercent(parsedReferenceReturn),
    dividendText,
    autoFilled,
    historyText: autoFilled
      ? "歷史滿三年：已帶入歷史年化報酬作為可修改起點"
      : "歷史未滿三年：僅供參考、不自動帶入（保留自訂報酬率）",
  };
});
const retirementChartPoints = computed(() => {
  const points = retirementResult.value.yearly;
  if (points.length <= 12) return points;
  const interval = Math.max(1, Math.ceil((points.length - 1) / 10));
  return points.filter((point, index) => index === 0 || index === points.length - 1 || index % interval === 0);
});
const retirementChartMaxBalance = computed(() => Math.max(1, ...retirementChartPoints.value.map((pt) => pt.balance)));
const activeRetirementPoint = computed(() => {
  const points = retirementChartPoints.value;
  if (!points.length) return null;
  if (hoveredRetirementYear.value !== null) {
    return points.find((pt) => pt.year === hoveredRetirementYear.value) || points[points.length - 1];
  }
  return points[points.length - 1];
});

// Watchers
watch([dividendRange, dividendQuery, dividendTypeFilter, dividendFreqFilter], () => {
  dividendPageLimit.value = 120;
});
watch(() => props.initialLookupIds, (ids) => {
  const normalized = [...new Set((ids || []).map((id) => normalizeLookupStock(id)).filter(Boolean))].slice(0, 3);
  if (JSON.stringify(normalized) !== JSON.stringify(selectedLookupIds.value)) {
    selectedLookupIds.value = normalized;
  }
}, { immediate: true, deep: true });
watch(() => selectedLookupIds.value[0], () => {
  flowTypeFilter.value = "all";
  flowDirectionFilter.value = "all";
});
watch(performanceItems, (items) => {
  if (!items.length) return;
  const validIds = new Set(
    items.map((item) => String(item?.etf_id || "").trim()).filter(Boolean),
  );
  const pruned = [];
  const seen = new Set();
  for (const rawId of performanceSelections) {
    const id = String(rawId || "").trim();
    if (!id || !validIds.has(id) || seen.has(id)) continue;
    seen.add(id);
    pruned.push(id);
  }
  const next = pruned.length ? pruned : defaultPerformanceSelectionIds(items);
  const padded = Array.from({ length: performanceSelections.length }, (_, index) => next[index] || "");
  if (padded.some((id, index) => performanceSelections[index] !== id)) {
    padded.forEach((id, index) => { performanceSelections[index] = id; });
  }
}, { immediate: true });
function pickDistinctSimilarityPartner(leftId) {
  const left = String(leftId || "").trim();
  const validIds = new Set(similarityOptions.value.map((opt) => opt.etf_id));
  const pairs = props.toolkit?.similarity?.pairs || [];
  const isCandidateValid = (id) => Boolean(id && id !== left && (!validIds.size || validIds.has(id)));

  const bestMatches = performanceById.value.get(left)?.best_similarity_matches;
  const readySameDateMatches = [];
  const readyCrossDateMatches = [];
  if (Array.isArray(bestMatches)) {
    for (const entry of bestMatches) {
      const candidate = String(entry?.etf_id || "").trim();
      if (!isCandidateValid(candidate)) continue;
      const pair = getToolkitPair(left, candidate);
      if (pair ? !isToolkitPairReady(pair) : pairs.length > 0) continue;
      if (isToolkitPairSameDate(pair)) {
        readySameDateMatches.push(candidate);
      } else {
        readyCrossDateMatches.push(candidate);
      }
    }
  }
  if (readySameDateMatches.length) return readySameDateMatches[0];

  const pairCandidates = [];
  for (const pair of pairs) {
    const a = String(pair?.left_etf_id || pair?.etf_id_a || pair?.etf_a || "").trim();
    const b = String(pair?.right_etf_id || pair?.etf_id_b || pair?.etf_b || "").trim();
    const partner = a === left ? b : (b === left ? a : "");
    if (!isCandidateValid(partner)) continue;
    pairCandidates.push({
      partner,
      ready: isToolkitPairReady(pair),
      sameDate: isToolkitPairSameDate(pair),
      overlap: parseStrictFinite(pair?.weighted_overlap_pct) ?? -1,
    });
  }
  pairCandidates.sort((x, y) => (
    (x.ready === y.ready ? 0 : (x.ready ? -1 : 1))
    || (x.sameDate === y.sameDate ? 0 : (x.sameDate ? -1 : 1))
    || (y.overlap - x.overlap)
    || x.partner.localeCompare(y.partner)
  ));
  if (pairCandidates.length && pairCandidates[0].ready && pairCandidates[0].sameDate) {
    return pairCandidates[0].partner;
  }
  if (readyCrossDateMatches.length) return readyCrossDateMatches[0];
  if (pairCandidates.length) return pairCandidates[0].partner;
  return similarityOptions.value.find((opt) => opt.etf_id !== left)?.etf_id || "";
}

watch(similarityOptions, (items) => {
  if (!items.length) return;
  const validIds = new Set(items.map((item) => item.etf_id));
  if (!similarityLeft.value || !validIds.has(similarityLeft.value)) {
    similarityLeft.value = items[0].etf_id;
    similarityPairUserSelected = false;
  }
  if (
    !similarityRight.value
    || !validIds.has(similarityRight.value)
    || similarityRight.value === similarityLeft.value
  ) {
    similarityRight.value = pickDistinctSimilarityPartner(similarityLeft.value);
    similarityPairUserSelected = false;
  }
}, { immediate: true });
watch(() => props.toolkit?.similarity?.pairs, (pairs) => {
  if ((props.comparisonIds || []).length >= 2 || !Array.isArray(pairs) || !pairs.length) return;
  const validIds = new Set(similarityOptions.value.map((item) => item.etf_id));
  const leftValid = Boolean(similarityLeft.value && (!validIds.size || validIds.has(similarityLeft.value)));
  const rightValid = Boolean(similarityRight.value && (!validIds.size || validIds.has(similarityRight.value)));
  if (leftValid && rightValid && similarityLeft.value !== similarityRight.value) {
    if (similarityPairUserSelected) return;
    maybeUpgradeSimilarityPartner(similarityLeft.value);
    return;
  }
  similarityPairUserSelected = false;
  if (leftValid) {
    similarityRight.value = pickDistinctSimilarityPartner(similarityLeft.value);
    return;
  }
  const pair = pairs.find((p) => isToolkitPairReady(p) && isToolkitPairSameDate(p))
    || pairs.find((p) => isToolkitPairReady(p))
    || pairs[0];
  similarityLeft.value = String(pair.left_etf_id || pair.etf_id_a || pair.etf_a || "");
  similarityRight.value = String(pair.right_etf_id || pair.etf_id_b || pair.etf_b || "");
}, { deep: true, immediate: true });
watch(() => props.comparisonIds, (ids) => {
  const normalized = [...new Set((ids || []).map(String).filter(Boolean))];
  if (normalized.length) {
    performanceSelections.fill("");
    normalized.slice(0, performanceSelections.length).forEach((id, index) => { performanceSelections[index] = id; });
  }
  if (normalized[0]) {
    similarityLeft.value = normalized[0];
    if (normalized[1] && normalized[1] !== normalized[0]) {
      similarityRight.value = normalized[1];
    } else {
      similarityPairUserSelected = false;
      maybeUpgradeSimilarityPartner(normalized[0], { forceDistinct: true });
    }
  }
}, { deep: true, immediate: true });
watch([() => props.focusRequest, () => props.mode], ([req, mode]) => {
  if (!req?.etfId || !req?.tab || mode !== req.tab) return;
  if (req.seq != null && req.seq === lastConsumedFocusSeq) return;
  const etfId = String(req.etfId).trim();
  if (!etfId) return;
  if (req.seq != null) lastConsumedFocusSeq = req.seq;
  if (req.tab === "performance") {
    const canValidatePerf = performanceItems.value.length > 0;
    const isKnownPerf = !canValidatePerf || performanceItems.value.some((item) => String(item?.etf_id || "").trim() === etfId);
    if (isKnownPerf && !performanceSelections.includes(etfId)) {
      const rest = performanceSelections.filter((id) => id && id !== etfId);
      const next = [etfId, ...rest].slice(0, performanceSelections.length);
      performanceSelections.fill("");
      next.forEach((id, idx) => { performanceSelections[idx] = id; });
    }
  } else if (req.tab === "dividends") {
    dividendQuery.value = etfId;
  } else if (req.tab === "similarity") {
    const canValidateSim = similarityOptions.value.length > 0;
    const isKnownSim = !canValidateSim || similarityOptions.value.some((opt) => opt.etf_id === etfId);
    if (isKnownSim) {
      similarityLeft.value = etfId;
      similarityPairUserSelected = false;
      maybeUpgradeSimilarityPartner(etfId, { forceDistinct: true });
    }
  } else if (req.tab === "retirement") {
    retirementEtfId.value = etfId;
  }
  emit("consume-focus", req.seq);
}, { deep: true, immediate: true });
watch(() => props.rankingDays, (value) => { rankingDaysLocal.value = value; });
watch(() => props.rankingOnlyActive, (value) => { rankingOnlyActiveLocal.value = value; });

// Lazy diff loading for similarity (ETF-F1): NEVER auto-emit when alignedSimilarityPair is ready!
watch([similarityLeft, similarityRight], () => {
  similarityExpandedDiff.value = false;
  allowCrossDatePreview.value = false;
  showAllCommonHoldings.value = false;
});
watch(
  [
    () => props.mode,
    similarityLeft,
    similarityRight,
    toolkitPending,
    alignedSimilarityPair,
  ],
  () => {
    requestSimilarityDiffsIfNeeded({ forceExpand: false });
  },
  { immediate: true },
);

function parseStrictFinite(value) {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return null;
    const parsed = Number(trimmed);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

watch([retirementEtfId, retirementSelectedItem], ([etfId, item]) => {
  const normalizedId = String(etfId || "").trim();
  if (!normalizedId) {
    if (retirementReturnAutoFilled.value) {
      retirementInput.annualReturnPct = 6;
    }
    retirementReturnAutoFilled.value = false;
    lastHydratedRetirementEtfId.value = "";
    return;
  }
  if (!item) return;
  if (lastHydratedRetirementEtfId.value === normalizedId) return;

  lastHydratedRetirementEtfId.value = normalizedId;
  const suggested = parseStrictFinite(item.suggested_annual_return_pct ?? item.recommended_annual_return_pct);
  if (canAutoFillRetirementReturn(item) && suggested !== null) {
    retirementInput.annualReturnPct = Number(suggested.toFixed(1));
    retirementReturnAutoFilled.value = true;
  } else if (retirementReturnAutoFilled.value) {
    // Switching from an auto-filled >=3y ETF to a <3y ETF restores the editable 6% default.
    retirementInput.annualReturnPct = 6;
    retirementReturnAutoFilled.value = false;
  }
  const fee = parseStrictFinite(item.fee_pct ?? item.annual_fee_pct);
  if (fee !== null) retirementInput.annualFeePct = fee;
}, { immediate: true });

function requestSimilarityDiffsIfNeeded({ forceExpand = false } = {}) {
  if (props.mode !== "similarity") return;
  const left = similarityLeft.value;
  const right = similarityRight.value;
  if (!left || !right || left === right) return;
  if (!forceExpand && !similarityExpandedDiff.value) {
    if (toolkitPending.value || alignedSimilarityPair.value) return;
  }
  if (!props.diffs[left]) emit("request-diff", left);
  if (!props.diffs[right]) emit("request-diff", right);
}

function expandSimilarityDiff() {
  similarityExpandedDiff.value = true;
  requestSimilarityDiffsIfNeeded({ forceExpand: true });
}

function retrySimilarityDiff() {
  const left = similarityLeft.value;
  const right = similarityRight.value;
  if (left && !props.diffs[left]) emit("request-diff", left, true);
  if (right && right !== left && !props.diffs[right]) emit("request-diff", right, true);
}

function swapSimilarityPair() {
  const left = similarityLeft.value;
  const right = similarityRight.value;
  if (!left || !right) return;
  similarityPairUserSelected = true;
  similarityLeft.value = right;
  similarityRight.value = left;
}

function toggleOverviewSort(key) {
  if (overviewSortKey.value === key) {
    overviewSortDir.value = overviewSortDir.value === "asc" ? "desc" : "asc";
  } else {
    overviewSortKey.value = key;
    overviewSortDir.value = key === "etf_id" ? "asc" : "desc";
  }
}
function overviewAriaSort(key) {
  if (overviewSortKey.value !== key) return "none";
  return overviewSortDir.value === "asc" ? "ascending" : "descending";
}
function overviewSortGlyph(key) {
  if (overviewSortKey.value !== key) return "";
  return overviewSortDir.value === "asc" ? "▲" : "▼";
}
function overviewCompareTitle(etfId) {
  if ((props.comparisonIds || []).includes(etfId)) return `從比較清單移除 ${etfId}`;
  if (isCompareFull.value) return `比較清單已滿（最多 ${props.maxCompare} 檔）`;
  return `將 ${etfId} 加入比較清單`;
}
function overviewFreshnessBadge(item, rec, perf) {
  const holdFresh = String(rec?.freshness || "");
  const lag = rec?.holding_lag_sessions;
  if (holdFresh === "stale") {
    return {
      label: "持股落後",
      tone: "is-warn",
      title: typeof lag === "number" ? `持股揭露落後盤面 ${lag} 個交易日` : "持股揭露落後盤面",
    };
  }
  if (perf?.freshness?.status === "stale" || perf?.status === "stale") {
    return { label: "價格落後", tone: "is-warn", title: perf?.freshness?.label || "價格資料落後" };
  }
  if (item?.is_baseline) {
    return { label: "首日快照", tone: "is-warn", title: "僅有一期持股快照，尚無前期可比較" };
  }
  if (holdFresh === "recent") {
    const label = typeof lag === "number" && lag > 0 ? `近 ${lag} 日更新` : "近期更新";
    return { label, tone: "is-ok", title: typeof lag === "number" ? `持股揭露落後 ${lag} 個交易日（正常範圍）` : "" };
  }
  return { label: "最新可比較", tone: "is-ok", title: "" };
}
function toggleFlowBreakdown(key) {
  expandedFlowKey.value = expandedFlowKey.value === key ? "" : key;
}

function metricTone(value) {
  const parsed = parseStrictFinite(value);
  if (parsed === null || parsed === 0) return "neutral";
  return parsed > 0 ? "positive" : "negative";
}
function unsignedPercent(value, digits = 2) {
  const parsed = parseStrictFinite(value);
  if (parsed === null) return "—";
  const fixed = parsed.toFixed(digits);
  return `${Number(fixed) === 0 ? (0).toFixed(digits) : fixed}%`;
}
function formatRatio(value) {
  const parsed = parseStrictFinite(value);
  if (parsed === null) return "—";
  const fixed = parsed.toFixed(2);
  return Number(fixed) === 0 ? (0).toFixed(2) : fixed;
}
function dividendStatus(item) {
  return dividendCountdownStatus(item?.ex_date);
}
function resetDividendSubFilters() {
  dividendQuery.value = "";
  dividendTypeFilter.value = "all";
  dividendFreqFilter.value = "all";
}
function resetSingleStockFilters() {
  flowTypeFilter.value = "all";
  flowDirectionFilter.value = "all";
}
function annualizedReturn(item) {
  return performanceBasis.value === "total_return" ? item.annualized_total_return_pct : item.annualized_price_return_pct;
}
function riskVolatility(item) {
  return performanceBasis.value === "total_return"
    ? item.total_return_annualized_volatility_pct
    : item.price_annualized_volatility_pct;
}
function riskDrawdown(item) {
  return performanceBasis.value === "total_return"
    ? item.total_return_max_drawdown_pct
    : item.price_max_drawdown_pct;
}
function performanceStatus(item) {
  return {
    ready: { label: "最新", tone: "is-ok" },
    limited: { label: "樣本有限", tone: "is-warn" },
    stale: { label: "價格落後", tone: "is-warn" },
    unavailable: { label: "資料待補", tone: "is-muted" },
  }[item?.status] || { label: "待確認", tone: "is-muted" };
}
function formatDiscontinuityReasons(reasons) {
  const labels = {
    raw_price_discontinuity: "未還原價格跳動（如分割）",
    calendar_gap: "交易日斷層",
  };
  const list = Array.isArray(reasons) ? reasons : [];
  if (!list.length) return "價格序列不連續";
  return list.map((r) => labels[r] || r).join("、");
}
function divergingBarFor(item) {
  return divergingBarLayout(performanceValue(item, performanceHorizon.value, performanceBasis.value), performanceValues.value);
}
function applyPerformancePreset(ids) {
  performanceSelections.fill("");
  (ids || []).slice(0, performanceSelections.length).forEach((id, idx) => {
    performanceSelections[idx] = id;
  });
}
function resetPerformanceSelections() {
  applyPerformancePreset(defaultPerformanceSelectionIds(performanceItems.value));
}
function recommendationFor(etfId) {
  return recommendationById.value.get(String(etfId || ""));
}
function suggestionBasisLabel(value) {
  return {
    cash_distribution_total_return_cagr: "現金配息再投入年化報酬",
    price_cagr_plus_trailing_cash_yield_approximation: "價格年化加近 12 月現金配息率的近似值",
    unadjusted_price_cagr: "未調整價格年化報酬",
  }[value] || value || "歷史資料";
}
function retirementBarFor(point) {
  return retirementBarSegments(point, retirementChartMaxBalance.value);
}
function normalizeLookupStock(value) {
  return String(value?.stock_id || value || "").trim().match(/^\d{4}$/)?.[0] || "";
}
function lookupNameFor(stockId) {
  const id = String(stockId || "").trim();
  const payload = props.stockLookups?.[id];
  return String(payload?.stock_name || payload?.name || lookupStockNames[id] || topHoldingNameById.value.get(id) || "").trim();
}
function formatShareChange(value) {
  return formatLots(value, { signed: true, emptyText: "歷史待補" });
}
function selectLookupWindow(windowKey) {
  if (STOCK_TREND_WINDOWS.includes(windowKey)) {
    lookupWindowUser.value = windowKey;
  }
}
function trendBadgeClass(tone) {
  if (tone === "positive") return "is-ok";
  if (tone === "negative") return "is-neg";
  if (tone === "warn") return "is-warn";
  return "is-muted";
}
function periodPillText(win) {
  if (!win) return "—";
  if (win.signal === "insufficient_history") return "不足";
  if (win.signal === "none") return "—";
  return formatLots(win.net_change_shares, { signed: true, emptyText: "不足" });
}
function periodPillTone(win) {
  if (!win || win.signal === "insufficient_history" || win.signal === "none") return "neutral";
  return metricTone(win.net_change_shares);
}
function periodPillTooltip(win) {
  if (!win) return "";
  if (win.signal === "insufficient_history") return `${win.label}尚無足夠歷史快照可比較`;
  if (win.signal === "none") return `${win.label}無追蹤 ETF 持有或清倉異動`;
  const range = win.start_date && win.end_date ? `（${win.start_date} ～ ${win.end_date}）` : "";
  const exact = formatExactSharesTooltip(win.net_change_shares, { signed: true });
  return `${win.label}${range}：${exact}（${win.buying_etf_count} 買／${win.selling_etf_count} 賣）`;
}
function summaryNetChangeText(item) {
  if (item.signal === "insufficient_history") return "歷史不足";
  if (item.signal === "none") return "—";
  return formatLots(item.net_change_shares, { signed: true, emptyText: "歷史不足" });
}
function summaryNetChangeTone(item) {
  if (item.signal === "insufficient_history" || item.signal === "none") return "neutral";
  return metricTone(item.net_change_shares);
}
function summaryNetChangeTooltip(item) {
  if (item.signal === "insufficient_history") return `${item.window_label || "此區間"}尚無足夠歷史快照可比較`;
  if (item.signal === "none") return "";
  return formatExactSharesTooltip(item.net_change_shares, { signed: true });
}
function flowLabel(value) {
  const parsed = parseStrictFinite(value);
  if (parsed === null) return "待比較";
  if (parsed > 0) return "加碼";
  if (parsed < 0) return "減碼";
  return "持平";
}
function flowStatusLabel(item) {
  if (item?.window_status === "new_entry") return "新進";
  return flowLabel(item?.window_change_shares);
}
function formatWeightDelta(value) {
  const parsed = parseStrictFinite(value);
  if (parsed === null) return "";
  const fixed = Math.abs(parsed).toFixed(2);
  if (Number(fixed) === 0) return "";
  return `${parsed > 0 ? "+" : "-"}${fixed}%`;
}
function formatTrendMomentum(item) {
  const streak = Math.trunc(parseStrictFinite(item?.streak_days) ?? 0);
  if (streak >= 2) return { label: `連買 ${streak} 期`, tone: "positive" };
  if (streak <= -2) return { label: `連賣 ${Math.abs(streak)} 期`, tone: "negative" };
  if (streak === 1) return { label: "最新買超", tone: "positive" };
  if (streak === -1) return { label: "最新賣超", tone: "negative" };
  if (item?.window_status === "new_entry") return { label: "區間新進", tone: "positive" };
  const buyDays = Math.trunc(parseStrictFinite(item?.buy_days_20d) ?? 0);
  const sellDays = Math.trunc(parseStrictFinite(item?.sell_days_20d) ?? 0);
  if (buyDays > 0 && sellDays === 0) return { label: "偏多累計", tone: "positive" };
  if (sellDays > 0 && buyDays === 0) return { label: "偏空調節", tone: "negative" };
  if (buyDays === 0 && sellDays === 0 && (item?.comparable_days_20d || 0) > 0) return { label: "穩定持有", tone: "neutral" };
  return { label: "近期持平", tone: "neutral" };
}
watch([selectedLookupIds, flowTypeFilter], () => {
  hoveredTrendDate.value = "";
});
function addLookupStock(value) {
  const stockId = normalizeLookupStock(value);
  if (!stockId) {
    lookupValidation.value = "請輸入四位數股票代號，或從搜尋結果選擇股票。";
    return;
  }
  const incomingName = typeof value === "object" && value !== null
    ? String(value.stock_name || value.name || "").trim()
    : "";
  if (incomingName) lookupStockNames[stockId] = incomingName;
  if (selectedLookupIds.value.includes(stockId)) {
    lookupValidation.value = `${stockId} 已在反查清單中。`;
    lookupInput.value = "";
    return;
  }
  if (selectedLookupIds.value.length >= 3) {
    lookupValidation.value = "最多可同時反查 3 檔股票。";
    lookupInput.value = "";
    return;
  }
  lookupValidation.value = "";
  selectedLookupIds.value = [...selectedLookupIds.value, stockId];
  lookupInput.value = "";
  emit("lookup-stock", stockId);
  emit("lookup-ids-change", [...selectedLookupIds.value]);
}
function submitLookupInput() {
  lookupValidation.value = "";
  if (lookupSearch.value?.submit() === false) {
    lookupValidation.value = "請輸入完整代號或名稱，或從搜尋結果選擇股票。";
  }
}
function removeLookupStock(stockId) {
  lookupValidation.value = "";
  selectedLookupIds.value = selectedLookupIds.value.filter((item) => item !== stockId);
  emit("lookup-ids-change", [...selectedLookupIds.value]);
}
function openTopHoldingLookup(item) {
  addLookupStock(item);
  emit("open-stock-lookup");
}
function applyRankingFilters() {
  emit("ranking-change", { days: rankingDaysLocal.value, onlyActive: rankingOnlyActiveLocal.value });
}
</script>

<style src="./etf-tool-suite.css" scoped></style>

