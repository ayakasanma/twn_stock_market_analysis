<template>
  <section class="etf-tool-suite">
    <div
      v-if="modeNeedsToolkit"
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
        <div><p>ETF OVERVIEW</p><h2>市場總覽</h2><span>把 ETF 規模代理、揭露狀態與經理人持股調整集中在一頁。</span></div>
        <span class="etf-tool-date"><Database :size="15" /> {{ toolkit.as_of || recommendationDate || "資料整理中" }}</span>
      </header>
      <div class="etf-kpi-grid">
        <article><span>追蹤 ETF</span><strong>{{ etfOptions.length }}</strong><small>主動 {{ activeCount }} · 被動 {{ passiveCount }}</small></article>
        <article><span>持股可比較</span><strong>{{ comparableCount }}</strong><small>至少兩個有效快照日</small></article>
        <article><span>價格績效可用</span><strong>{{ performanceAvailableCount }}</strong><small>官方未調整收盤價</small></article>
        <article><span>配息紀錄</span><strong>{{ dividendItems.length }}</strong><small>{{ dividendCoverage }}</small></article>
      </div>
      <div class="etf-overview-grid">
        <section class="etf-tool-card">
          <div class="etf-card-title"><h3>ETF 狀態一覽</h3><label><Search :size="15" /><input v-model.trim="overviewQuery" type="search" placeholder="搜尋代號或名稱" /></label></div>
          <div class="etf-table-wrap">
            <table>
              <thead><tr><th>ETF</th><th>類型</th><th>持股日</th><th>持股數</th><th>當期調整估值</th><th>資料狀態</th></tr></thead>
              <tbody>
                <tr v-for="item in filteredOverview.slice(0, 24)" :key="item.etf_id">
                  <td><strong>{{ item.etf_id }}</strong><span>{{ item.name }}</span></td>
                  <td>{{ item.is_active ? "主動" : "被動" }}</td>
                  <td>{{ item.as_of || "—" }}</td>
                  <td>{{ item.holdings_count ?? "—" }}</td>
                  <td :class="metricTone(item.net_buy_value)">{{ formatMoney(item.net_buy_value, { compact: true }) }}</td>
                  <td><span class="etf-status" :class="item.is_baseline ? 'is-warn' : 'is-ok'">{{ item.is_baseline ? "首日快照" : "可比較" }}</span></td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="filteredOverview.length > 24" class="etf-tool-note">為保持頁面精簡，僅顯示前 24 檔；可用搜尋快速定位。</p>
        </section>
        <aside class="etf-tool-card etf-policy-card">
          <h3><ShieldCheck :size="18" /> 資料怎麼看</h3>
          <dl>
            <div><dt>持股調整估值</dt><dd>經理人持股增減股數乘收盤價，不是申購／贖回資金流。</dd></div>
            <div><dt>價格績效</dt><dd>未含配息時會明確標為價格報酬；沒有總報酬資料就維持未知。</dd></div>
            <div><dt>持股日期</dt><dd>每檔揭露時間可能不同，判讀時以該 ETF 自己的資料日為準。</dd></div>
            <div><dt>單位數</dt><dd>只能當追蹤規模代理，沒有 NAV 時不標示為基金規模。</dd></div>
          </dl>
        </aside>
      </div>
      <div class="etf-overview-analytics">
        <section class="etf-tool-card">
          <div class="etf-card-title etf-card-title--wrap">
            <div><h3><ArrowLeftRight :size="18" /> 跨 ETF 經理人持股調整</h3><span>加減碼估值，不是投資人申購／贖回</span></div>
            <div class="etf-ranking-controls">
              <label>回看<select v-model.number="rankingDaysLocal" @change="applyRankingFilters"><option :value="1">當日</option><option :value="5">5 日</option><option :value="20">20 日</option><option :value="60">60 日</option></select></label>
              <label class="etf-check-control"><input v-model="rankingOnlyActiveLocal" type="checkbox" @change="applyRankingFilters" /> 只看主動式</label>
            </div>
          </div>
          <div class="etf-ranking-columns">
            <div><h4 class="positive">調整增加</h4><p v-for="item in ranking?.buys?.slice(0, 8) || []" :key="`overview-buy-${item.stock_id}`"><span><strong>{{ item.stock_id }}</strong> {{ item.stock_name }}</span><b class="positive">{{ formatMoney(item.total_value, { compact: true }) }}</b></p></div>
            <div><h4 class="negative">調整減少</h4><p v-for="item in ranking?.sells?.slice(0, 8) || []" :key="`overview-sell-${item.stock_id}`"><span><strong>{{ item.stock_id }}</strong> {{ item.stock_name }}</span><b class="negative">{{ formatMoney(item.total_value, { compact: true }) }}</b></p></div>
          </div>
          <p class="etf-tool-note">基準日 {{ ranking?.as_of || "—" }}；數值為持股增減股數 × 收盤價的配置調整估值。</p>
        </section>
        <section class="etf-tool-card">
          <div class="etf-card-title"><h3><Layers3 :size="18" /> ETF 重倉持有排行</h3><span>被最多追蹤 ETF 持有</span></div>
          <div v-if="topHoldingsLoading" class="etf-inline-state"><LoaderCircle :size="20" class="is-spinning" aria-hidden="true" /> 正在載入重倉排行…</div>
          <div v-else-if="topHoldingsError" class="etf-inline-alert" role="alert"><span>重倉排行暫時無法載入。</span><button type="button" @click="emit('retry-top-holdings')">重試</button></div>
          <div v-else class="etf-table-wrap"><table><thead><tr><th scope="col">#</th><th scope="col">股票</th><th scope="col">ETF 檔數</th><th scope="col">合計權重</th><th scope="col">平均權重</th></tr></thead><tbody><tr v-for="(item, index) in topHoldings?.items?.slice(0, 12) || []" :key="item.stock_id"><td>{{ index + 1 }}</td><td><button type="button" class="etf-link-button" :aria-label="`將 ${item.stock_id} ${item.stock_name || ''} 加入股票反查`" @click="openTopHoldingLookup(item)"><strong>{{ item.stock_id }}</strong><span>{{ item.stock_name }}</span></button></td><td>{{ item.etf_count }}</td><td>{{ unsignedPercent(item.total_weight_pct) }}</td><td>{{ unsignedPercent(item.avg_weight_pct) }}</td></tr></tbody></table></div>
        </section>
      </div>
    </template>

    <template v-else-if="mode === 'dividends'">
      <header class="etf-tool-head">
        <div><p>DIVIDEND CALENDAR</p><h2>配息日曆</h2><span>依官方除息、基準日與發放日安排現金流，不用猜日期。</span></div>
        <a v-if="dividendSource" :href="dividendSource" target="_blank" rel="noreferrer" class="etf-source-link">官方來源 <ExternalLink :size="14" /></a>
      </header>
      <div class="etf-tool-toolbar">
        <label class="etf-tool-search"><Search :size="17" /><input v-model.trim="dividendQuery" type="search" placeholder="搜尋 ETF 代號或名稱" /></label>
        <div class="etf-segmented-control" aria-label="配息日期範圍">
          <button v-for="option in dividendRanges" :key="option.value" type="button" :aria-pressed="dividendRange === option.value" @click="dividendRange = option.value">{{ option.label }}</button>
        </div>
      </div>
      <section class="etf-tool-card">
        <div v-if="!filteredDividends.length" class="etf-empty-state"><CalendarDays :size="30" /><strong>{{ dividendItems.length ? "沒有符合篩選的配息事件" : "配息資料待補" }}</strong><span>{{ dividendItems.length ? "請調整日期範圍或搜尋條件。" : "官方來源尚未同步完成；系統不會用估算日期代替。" }}</span></div>
        <div v-else class="etf-table-wrap etf-dividend-scroll">
          <table class="etf-dividend-table">
            <thead><tr><th>除息日</th><th>ETF</th><th>現金配息</th><th>基準日</th><th>發放日</th><th>單次配息／最新收盤</th><th>狀態</th></tr></thead>
            <tbody>
              <tr v-for="item in displayedDividends" :key="`${item.etf_id}-${item.ex_date}`">
                <td><strong>{{ item.ex_date }}</strong></td>
                <td><strong>{{ item.etf_id }}</strong><span>{{ item.etf_name || item.name }}</span></td>
                <td>{{ item.cash_distribution == null ? "—" : `${Number(item.cash_distribution).toFixed(4)} 元` }}</td>
                <td>{{ item.record_date || "—" }}</td>
                <td>{{ item.payment_date || "—" }}</td>
                <td>{{ unsignedPercent(item.cash_distribution_to_latest_close_pct) }}</td>
                <td><span class="etf-status" :class="dividendStatus(item).tone">{{ dividendStatus(item).label }}</span></td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="filteredDividends.length > displayedDividends.length" class="etf-tool-note">目前顯示最近 {{ displayedDividends.length }} 筆；可用 ETF 搜尋縮小範圍。</p>
        <p class="etf-tool-note">配息不等於額外報酬；除息後價格會反映現金分配。殖利率欄位僅在有最新收盤價時顯示。</p>
      </section>
    </template>

    <template v-else-if="mode === 'performance'">
      <header class="etf-tool-head">
        <div><p>PERFORMANCE COMPARE</p><h2>績效比較</h2><span>同時比較價格報酬、含息總報酬、波動與回撤；缺值維持未知。</span></div>
        <span class="etf-tool-date"><Clock3 :size="15" /> 週資料 · 最長 {{ toolkit.performance?.max_history_years ?? "—" }} 年</span>
      </header>
      <div class="etf-tool-toolbar etf-tool-toolbar--wrap">
        <label>期間<select v-model="performanceHorizon"><option v-for="item in performanceHorizons" :key="item.value" :value="item.value">{{ item.label }}</option></select></label>
        <label>報酬基礎<select v-model="performanceBasis"><option value="total_return">含息總報酬</option><option value="price">價格報酬（未含息）</option></select></label>
        <label v-for="slot in 5" :key="slot">比較 {{ slot }}<select v-model="performanceSelections[slot - 1]"><option value="">不選擇</option><option v-for="item in performanceItems" :key="item.etf_id" :value="item.etf_id">{{ item.etf_id }} {{ item.name }}</option></select></label>
      </div>
      <div v-if="!selectedPerformanceItems.length" class="etf-empty-state etf-tool-card"><LineChart :size="30" /><strong>績效資料待補</strong><span>沒有足夠的官方價格歷史時，不以成分股動能冒充 ETF 報酬。</span></div>
      <template v-else>
        <section class="etf-tool-card etf-return-chart" aria-label="ETF 報酬比較長條圖">
          <div class="etf-card-title"><h3>{{ horizonLabel }}報酬</h3><span>{{ performanceBasis === "total_return" ? "含現金配息再投入" : "未含配息" }}</span></div>
          <div class="etf-return-row" v-for="item in selectedPerformanceItems" :key="item.etf_id">
            <span><strong>{{ item.etf_id }}</strong>{{ item.name }}</span>
            <div class="etf-return-track"><i :class="metricTone(performanceValue(item, performanceHorizon, performanceBasis))" :style="{ width: `${normalizedBarWidth(performanceValue(item, performanceHorizon, performanceBasis), performanceValues)}%` }"></i></div>
            <b :class="metricTone(performanceValue(item, performanceHorizon, performanceBasis))">{{ formatMetricPercent(performanceValue(item, performanceHorizon, performanceBasis)) }}</b>
          </div>
        </section>
        <section class="etf-tool-card">
          <div class="etf-table-wrap">
            <table>
              <thead><tr><th>ETF</th><th>最新收盤</th><th>1 月</th><th>3 月</th><th>1 年</th><th>年化報酬</th><th>年化波動</th><th>最大回撤</th><th>盤面匹配</th><th>前十集中</th><th>資料日</th><th>狀態</th></tr></thead>
              <tbody><tr v-for="item in selectedPerformanceItems" :key="`metric-${item.etf_id}`">
                <td><strong>{{ item.etf_id }}</strong><span>{{ item.name }}</span></td>
                <td>{{ item.latest_close == null ? "—" : Number(item.latest_close).toFixed(2) }}</td>
                <td :class="metricTone(performanceValue(item, '1m', performanceBasis))">{{ formatMetricPercent(performanceValue(item, '1m', performanceBasis)) }}</td>
                <td :class="metricTone(performanceValue(item, '3m', performanceBasis))">{{ formatMetricPercent(performanceValue(item, '3m', performanceBasis)) }}</td>
                <td :class="metricTone(performanceValue(item, '1y', performanceBasis))">{{ formatMetricPercent(performanceValue(item, '1y', performanceBasis)) }}</td>
                <td>{{ formatMetricPercent(annualizedReturn(item), 2) }}</td>
                <td>{{ unsignedPercent(riskVolatility(item)) }}</td>
                <td class="negative">{{ unsignedPercent(riskDrawdown(item)) }}</td>
                <td>{{ recommendationFor(item.etf_id)?.score ?? "—" }}</td>
                <td>{{ unsignedPercent(recommendationFor(item.etf_id)?.top10_weight_pct) }}</td>
                <td>{{ item.last_date || item.latest_date || item.as_of || "—" }}</td>
                <td><span class="etf-status" :class="performanceStatus(item).tone">{{ performanceStatus(item).label }}</span></td>
              </tr></tbody>
            </table>
          </div>
          <p class="etf-tool-note">歷史績效不代表未來；總報酬只有在逐檔配息紀錄完整時才顯示，年化報酬、波動與回撤都會跟著上方報酬基礎切換。</p>
        </section>
      </template>
    </template>

    <template v-else-if="mode === 'similarity'">
      <header class="etf-tool-head">
        <div><p>HOLDING OVERLAP</p><h2>持股相似度</h2><span>避免表面上買了多檔 ETF，實際上仍重複集中在同一批股票。</span></div>
      </header>
      <div class="etf-similarity-layout">
        <section class="etf-tool-card">
          <div class="etf-card-title"><h3><GitCompareArrows :size="18" /> 兩檔 ETF 重疊分析</h3><span>{{ similarityQualityLabel }}</span></div>
          <div class="etf-pair-selectors">
            <label>ETF A<select v-model="similarityLeft"><option v-for="item in similarityOptions" :key="`left-${item.etf_id}`" :value="item.etf_id" :disabled="item.etf_id === similarityRight">{{ item.etf_id }} {{ item.name }}</option></select></label>
            <ArrowLeftRight :size="20" aria-hidden="true" />
            <label>ETF B<select v-model="similarityRight"><option v-for="item in similarityOptions" :key="`right-${item.etf_id}`" :value="item.etf_id" :disabled="item.etf_id === similarityLeft">{{ item.etf_id }} {{ item.name }}</option></select></label>
          </div>
          <p v-if="similarityPairMeta" class="etf-tool-note">A：{{ similarityPairMeta.leftDate || "日期待補" }}（覆蓋 {{ unsignedPercent(similarityPairMeta.leftCoverage) }}） · B：{{ similarityPairMeta.rightDate || "日期待補" }}（覆蓋 {{ unsignedPercent(similarityPairMeta.rightCoverage) }}）</p>
          <div v-if="similarityLoading" class="etf-inline-state"><LoaderCircle :size="20" class="is-spinning" /> 正在讀取完整持股…</div>
          <div v-else-if="!similarityResult.available" class="etf-empty-state"><Layers3 :size="28" /><strong>完整持股資料待補</strong><span>持股覆蓋低於 60%、日期不一致或完整明細尚未同步時，不顯示精確分數。</span></div>
          <template v-else>
            <div class="etf-similarity-scores">
              <article><span>權重重疊</span><strong>{{ unsignedPercent(similarityResult.weightedOverlapPct) }}</strong><small>相同股票的較低權重加總</small></article>
              <article><span>配置方向相似</span><strong>{{ unsignedPercent(similarityResult.cosineSimilarityPct) }}</strong><small>權重向量餘弦相似度</small></article>
              <article><span>成分股交集</span><strong>{{ unsignedPercent(similarityResult.holdingJaccardPct) }}</strong><small>共同 {{ similarityResult.commonHoldingCount }} 檔</small></article>
            </div>
            <div class="etf-table-wrap">
              <table><thead><tr><th>共同持股</th><th>ETF A 正規化權重</th><th>ETF B 正規化權重</th><th>重疊貢獻</th></tr></thead>
                <tbody><tr v-for="item in similarityResult.topCommonHoldings.slice(0, 12)" :key="item.stock_id"><td><strong>{{ item.stock_id }}</strong><span>{{ item.stock_name }}</span></td><td>{{ unsignedPercent(item.left_weight_pct) }}</td><td>{{ unsignedPercent(item.right_weight_pct) }}</td><td>{{ unsignedPercent(item.shared_weight_pct) }}</td></tr></tbody>
              </table>
            </div>
          </template>
        </section>
      </div>
    </template>

    <template v-else-if="mode === 'stock-lookup'">
      <header class="etf-tool-head">
        <div><p>STOCK REVERSE LOOKUP</p><h2>股票反查 ETF 進出</h2><span>查 1 檔可看各 ETF 的持有股數與最新加減碼；加入 2–3 檔則找出共同持有的 ETF。</span></div>
        <span class="etf-tool-date"><SearchCheck :size="15" /> 最多 3 檔股票</span>
      </header>
      <div class="etf-stock-lookup-layout">
        <section class="etf-tool-card">
          <div class="etf-card-title"><h3><SearchCheck :size="18" /> 選擇股票</h3><span>{{ selectedLookupIds.length }}/3</span></div>
          <form class="etf-stock-lookup" @submit.prevent="submitLookupInput">
            <StockSearch ref="lookupSearch" v-model="lookupInput" clear-on-submit placeholder="輸入股票代號或名稱" @submit="addLookupStock" />
            <button type="submit" :disabled="selectedLookupIds.length >= 3">加入</button>
          </form>
          <p v-if="lookupValidation" class="etf-form-error" role="alert">{{ lookupValidation }}</p>
          <p class="etf-tool-note">依各 ETF 最新持股揭露反查，並非即時成交紀錄。跨 ETF 權重加總可超過 100%，不代表單一基金或全市場持股占比。</p>
          <div v-if="selectedLookupIds.length" class="etf-stock-selected" aria-label="已選股票">
            <button v-for="stockId in selectedLookupIds" :key="stockId" type="button" class="etf-stock-chip" :aria-label="`移除股票 ${stockId}`" @click="removeLookupStock(stockId)">{{ stockId }} <X :size="14" aria-hidden="true" /></button>
          </div>
          <div v-if="stockLookupSummaries.length" class="etf-stock-summary-grid" :class="{ 'etf-stock-summary-grid--single': stockLookupSummaries.length === 1 }">
            <article v-for="item in stockLookupSummaries" :key="item.stock_id">
              <div class="etf-stock-summary-head"><span>股票</span><strong>{{ item.stock_id }}</strong><small v-if="!item.loading && !item.error">最新揭露 {{ item.latest_as_of || "待補" }}</small></div>
              <small v-if="item.loading"><LoaderCircle :size="14" class="is-spinning" aria-hidden="true" /> 正在查詢…</small>
              <small v-else-if="item.error" class="negative">查詢失敗</small>
              <div v-else class="etf-stock-summary-metrics">
                <div><span>目前持有</span><b>{{ item.holder_count }} 檔 ETF</b></div>
                <div><span>跨 ETF 權重加總</span><b>{{ unsignedPercent(item.total_weight_pct) }}</b></div>
                <div><span>本次淨增減</span><b :class="metricTone(item.net_change_shares)">{{ formatShareChange(item.net_change_shares) }}</b></div>
                <div><span>有動作</span><b><em class="positive">{{ item.buying_etf_count }} 買</em>／<em class="negative">{{ item.selling_etf_count }} 賣</em></b></div>
              </div>
              <button v-if="item.error" type="button" @click="emit('retry-lookup', item.stock_id)">重試</button>
            </article>
          </div>
          <div v-if="!selectedLookupIds.length" class="etf-empty-state etf-empty-state--compact"><SearchCheck :size="28" /><strong>加入股票開始反查</strong><span>選 1 檔可看 ETF 持有人；選 2–3 檔可找共同持有的 ETF。</span></div>
          <div v-else-if="stockLookupPending" class="etf-inline-state" role="status"><LoaderCircle :size="20" class="is-spinning" aria-hidden="true" /> 正在整理 ETF 交集…</div>
          <div v-else-if="stockLookupHasErrors" class="etf-inline-alert" role="alert"><span>部分股票查詢失敗，修復後才會計算交集。</span></div>
          <div v-else-if="!stockLookupRows.length" class="etf-empty-state etf-empty-state--compact"><Layers3 :size="28" /><strong>沒有共同持有的 ETF</strong><span>目前沒有 ETF 同時持有全部所選股票；各股票仍可在上方看到持有人數與最新揭露日。</span></div>
          <div v-else-if="selectedLookupIds.length === 1" class="etf-table-wrap etf-stock-flow-table">
            <div class="etf-stock-flow-head"><h3>ETF 進出紀錄</h3><span>最新一期相對前一期揭露；先列出有加減碼的 ETF</span></div>
            <table>
              <thead><tr><th scope="col">ETF</th><th scope="col">類型</th><th scope="col">目前持有</th><th scope="col">最新進出</th><th scope="col">權重</th><th scope="col">揭露日</th></tr></thead>
              <tbody><tr v-for="item in singleStockFlowRows" :key="item.etf_id">
                <td><strong>{{ item.etf_id }}</strong><span>{{ item.etf_name }}</span></td>
                <td>{{ item.is_active ? "主動" : "被動" }}</td>
                <td>{{ formatShareCount(item.shares) }} 股</td>
                <td><span class="etf-stock-flow-change" :class="metricTone(item.change_shares)"><b>{{ flowLabel(item.change_shares) }}</b>{{ formatShareChange(item.change_shares) }}</span></td>
                <td>{{ unsignedPercent(item.weight_pct) }}</td>
                <td>{{ item.as_of || "—" }}</td>
              </tr></tbody>
            </table>
          </div>
          <div v-else class="etf-table-wrap">
            <table>
              <thead><tr><th scope="col">ETF</th><th scope="col">類型</th><th scope="col">各股票權重與揭露日</th><th scope="col">合計權重</th><th scope="col">ETF 最新揭露</th></tr></thead>
              <tbody><tr v-for="item in stockLookupRows" :key="item.etf_id">
                <td><strong>{{ item.etf_id }}</strong><span>{{ item.etf_name }}</span></td>
                <td>{{ item.is_active ? "主動" : "被動" }}</td>
                <td><span v-for="holding in item.holdings" :key="`${item.etf_id}-${holding.stock_id}`" class="etf-holding-line"><strong>{{ holding.stock_id }}</strong> {{ unsignedPercent(holding.weight_pct) }} · {{ formatShareCount(holding.shares) }} 股 · <em :class="metricTone(holding.change_shares)">{{ formatShareChange(holding.change_shares) }}</em> · {{ holding.as_of || "日期待補" }}</span></td>
                <td>{{ unsignedPercent(item.combined_weight_pct) }}</td>
                <td>{{ item.latest_as_of || "—" }}</td>
              </tr></tbody>
            </table>
          </div>
          <p v-if="stockLookupRows.length && selectedLookupIds.length === 1" class="etf-tool-note">進出股數是各 ETF 最新一期相對前一期的持股揭露差；持平代表兩期揭露股數相同，不代表當天完全沒有交易。</p>
          <p v-else-if="stockLookupRows.length" class="etf-tool-note">同一列內的日期可能不同，代表各 ETF 對各股票各自的最新揭露；這不是共同歷史快照。</p>
        </section>
        <aside class="etf-tool-card etf-stock-ideas">
          <div class="etf-card-title"><h3><Layers3 :size="18" /> 熱門重倉股票</h3><span>點一下加入</span></div>
          <div v-if="topHoldingsLoading" class="etf-inline-state"><LoaderCircle :size="20" class="is-spinning" aria-hidden="true" /> 正在載入…</div>
          <div v-else-if="topHoldingsError" class="etf-inline-alert" role="alert"><span>重倉排行暫時無法載入。</span><button type="button" @click="emit('retry-top-holdings')">重試</button></div>
          <div v-else-if="!topHoldingIdeas.length" class="etf-empty-state etf-empty-state--compact"><Layers3 :size="26" /><strong>排行資料待補</strong></div>
          <div v-else class="etf-stock-idea-list">
            <button v-for="item in topHoldingIdeas" :key="item.stock_id" type="button" :disabled="selectedLookupIds.includes(String(item.stock_id)) || selectedLookupIds.length >= 3" @click="addLookupStock(item.stock_id)"><span><strong>{{ item.stock_id }}</strong>{{ item.stock_name }}</span><small>{{ item.etf_count }} 檔 ETF · 合計 {{ unsignedPercent(item.total_weight_pct) }}</small></button>
          </div>
        </aside>
      </div>
    </template>

    <template v-else-if="mode === 'retirement'">
      <header class="etf-tool-head">
        <div><p>RETIREMENT PLANNER</p><h2>退休試算</h2><span>把投入、報酬、費用與通膨拆開，看看假設改變會如何影響結果。</span></div>
      </header>
      <div class="etf-retirement-layout">
        <section class="etf-tool-card etf-retirement-form">
          <div class="etf-card-title"><h3><SlidersHorizontal :size="18" /> 試算條件</h3><span>所有數字都可修改</span></div>
          <label>參考 ETF<select v-model="retirementEtfId"><option value="">自訂報酬率</option><option v-for="item in retirementItems" :key="item.etf_id" :value="item.etf_id">{{ item.etf_id }} {{ item.name }}</option></select></label>
          <div class="etf-input-grid">
            <label>初始本金（元）<input v-model.number="retirementInput.initialCapital" type="number" min="0" step="10000" /></label>
            <label>每月投入（元）<input v-model.number="retirementInput.monthlyContribution" type="number" min="0" step="1000" /></label>
            <label>投資年數<input v-model.number="retirementInput.years" type="number" min="1" max="60" /></label>
            <label>年化報酬率（%）<input v-model.number="retirementInput.annualReturnPct" type="number" min="-95" max="100" step="0.1" /></label>
            <label>年費用率（%）<input v-model.number="retirementInput.annualFeePct" type="number" min="0" max="10" step="0.01" /></label>
            <label>通膨率（%）<input v-model.number="retirementInput.inflationPct" type="number" min="-5" max="20" step="0.1" /></label>
            <label>退休提領率（%）<input v-model.number="retirementInput.withdrawalRatePct" type="number" min="0" max="20" step="0.1" /></label>
          </div>
          <p class="etf-tool-note">{{ retirementReferenceNote }}</p>
        </section>
        <section class="etf-tool-card etf-retirement-result">
          <span>{{ retirementResult.years }} 年後預估資產</span>
          <strong>{{ formatMoney(retirementResult.projectedValue) }} 元</strong>
          <div class="etf-kpi-grid etf-kpi-grid--result">
            <article><span>累計投入</span><strong>{{ formatMoney(retirementResult.totalContribution, { compact: true }) }}</strong></article>
            <article><span>預估增值</span><strong :class="metricTone(retirementResult.projectedGain)">{{ formatMoney(retirementResult.projectedGain, { compact: true }) }}</strong></article>
            <article><span>通膨後購買力</span><strong>{{ formatMoney(retirementResult.realValue, { compact: true }) }}</strong></article>
            <article><span>試算月提領</span><strong>{{ formatMoney(retirementResult.monthlyWithdrawal, { compact: true }) }}</strong></article>
          </div>
          <div class="etf-projection-chart" aria-label="退休資產逐年試算">
            <span v-for="point in retirementChartPoints" :key="point.year" role="img" :aria-label="`第 ${point.year} 年，預估資產 ${formatMoney(point.balance)} 元`"><i :style="{ height: `${projectionHeight(point.balance)}%` }"></i><small>{{ point.year }}</small></span>
          </div>
          <p class="etf-warning-note"><TriangleAlert :size="16" /> 這是情境試算，不是保證收益或個人化投資建議；報酬、費用與通膨都可能改變。</p>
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
  GitCompareArrows,
  Layers3,
  LineChart,
  LoaderCircle,
  Search,
  SearchCheck,
  ShieldCheck,
  SlidersHorizontal,
  TriangleAlert,
  X,
} from "@lucide/vue";
import StockSearch from "../StockSearch.vue";
import {
  canAutoFillRetirementReturn,
  buildStockEtfIntersection,
  buildStockEtfFlowRows,
  calculateHoldingSimilarity,
  calculateRetirementProjection,
  defaultPerformanceSelectionIds,
  filterAndSortDividends,
  formatMetricPercent,
  formatMoney,
  isSameEtfPair,
  normalizedBarWidth,
  performanceValue,
  resolveNormalizedHoldingWeight,
} from "./etfToolModel.js";

const props = defineProps({
  mode: { type: String, required: true },
  toolkit: { type: Object, default: () => ({}) },
  recommendations: { type: Object, default: () => ({ items: [] }) },
  overview: { type: Array, default: () => [] },
  ranking: { type: Object, default: () => ({ buys: [], sells: [] }) },
  rankingDays: { type: Number, default: 1 },
  rankingOnlyActive: { type: Boolean, default: false },
  topHoldings: { type: Object, default: () => ({ items: [] }) },
  topHoldingsLoading: { type: Boolean, default: false },
  topHoldingsError: { type: String, default: "" },
  diffs: { type: Object, default: () => ({}) },
  comparisonIds: { type: Array, default: () => [] },
  toolkitLoading: { type: Boolean, default: false },
  toolkitError: { type: String, default: "" },
  stockLookups: { type: Object, default: () => ({}) },
  stockLookupErrors: { type: Object, default: () => ({}) },
  loadingLookupIds: { type: Array, default: () => [] },
  loadingDetail: { type: Boolean, default: false },
});

const emit = defineEmits(["lookup-stock", "open-stock-lookup", "ranking-change", "request-diff", "retry-lookup", "retry-toolkit", "retry-top-holdings"]);
const overviewQuery = ref("");
const dividendQuery = ref("");
const dividendRange = ref("upcoming");
const performanceHorizon = ref("1y");
const performanceBasis = ref("total_return");
const performanceSelections = reactive(["", "", "", "", ""]);
const similarityLeft = ref("");
const similarityRight = ref("");
const lookupInput = ref("");
const lookupSearch = ref(null);
const lookupValidation = ref("");
const selectedLookupIds = ref([]);
const retirementEtfId = ref("");
const lastAutoFilledReturn = ref(null);
const rankingDaysLocal = ref(props.rankingDays);
const rankingOnlyActiveLocal = ref(props.rankingOnlyActive);
const retirementInput = reactive({
  initialCapital: 300_000,
  monthlyContribution: 10_000,
  years: 20,
  annualReturnPct: 6,
  annualFeePct: 0.3,
  inflationPct: 2,
  withdrawalRatePct: 4,
});

const performanceHorizons = [
  { value: "1m", label: "近 1 月" }, { value: "3m", label: "近 3 月" },
  { value: "6m", label: "近 6 月" }, { value: "1y", label: "近 1 年" },
  { value: "3y", label: "近 3 年" }, { value: "5y", label: "近 5 年" },
  { value: "available_history", label: "可用全期間" },
];
const dividendRanges = [
  { value: "upcoming", label: "即將除息" }, { value: "recent", label: "近 90 天" }, { value: "all", label: "全部" },
];

const recommendationDate = computed(() => props.recommendations?.as_of || props.recommendations?.holdings_latest_date);
const performanceItems = computed(() => props.toolkit?.performance?.items || []);
const retirementItems = computed(() => props.toolkit?.retirement_calculator?.items || []);
const dividendItems = computed(() => props.toolkit?.dividend_calendar?.items || []);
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
const toolkitReadiness = computed(() => {
  if (props.toolkitLoading) return { label: "正在載入功能資料", detail: "請稍候。", tone: "loading" };
  if (props.toolkitError) return { label: "功能資料載入失敗", detail: "目前保留已載入內容；可重新載入。", tone: "error" };
  const availability = props.toolkit?.availability || {};
  const statusLabels = { ready: "資料就緒", limited: "資料有限", partial: "部分就緒", stale: "資料落後", unavailable: "資料待補" };
  const statusTones = { ready: "ready", limited: "warning", partial: "warning", stale: "warning", unavailable: "warning" };
  if (!props.toolkit?.as_of) return { label: "功能資料待載入", detail: "切換到這個工具時才會下載。", tone: "loading" };
  if (props.mode === "dividends") {
    const status = availability.dividend_calendar || "unavailable";
    return { label: statusLabels[status] || "資料狀態待確認", detail: `已涵蓋 ${availability.dividend_covered_etf_count ?? 0}/${availability.dividend_tracked_etf_count ?? 0} 檔 ETF；資料日 ${props.toolkit.as_of}。`, tone: statusTones[status] || "warning" };
  }
  if (props.mode === "performance") {
    const status = availability.performance || "unavailable";
    const current = availability.performance_current_etf_count ?? 0;
    const eligible = availability.performance_eligible_etf_count ?? 0;
    return { label: statusLabels[status] || "資料狀態待確認", detail: `價格資料 ${current}/${eligible} 檔符合預期日 ${availability.performance_expected_date || props.toolkit.as_of}。`, tone: statusTones[status] || "warning" };
  }
  if (props.mode === "similarity") {
    const status = availability.similarity || "unavailable";
    return { label: statusLabels[status] || "資料狀態待確認", detail: `可用配對 ${availability.similarity_ready_pair_count ?? 0} 組；每組仍需同日且持股覆蓋達門檻。`, tone: statusTones[status] || "warning" };
  }
  if (props.mode === "retirement") {
    const status = availability.retirement_calculator || "unavailable";
    return { label: statusLabels[status] || "資料狀態待確認", detail: `${availability.retirement_auto_fill_etf_count ?? 0} 檔符合歷史報酬自動帶入條件；其餘保留使用者輸入。`, tone: statusTones[status] || "warning" };
  }
  return { label: "ETF 工具資料已載入", detail: `資料日 ${props.toolkit.as_of}；各 ETF 揭露日可能不同。`, tone: "ready" };
});
const topHoldingIdeas = computed(() => (props.topHoldings?.items || []).slice(0, 16));
const stockLookupSummaries = computed(() => selectedLookupIds.value.map((stockId) => {
  const payload = props.stockLookups?.[stockId];
  const items = Array.isArray(payload?.items) ? payload.items : [];
  const comparable = items.filter((item) => item?.change_shares !== null && item?.change_shares !== undefined && item?.change_shares !== "" && Number.isFinite(Number(item.change_shares)));
  const rawNetChange = payload?.net_change_shares;
  const parsedNetChange = rawNetChange !== null && rawNetChange !== undefined && rawNetChange !== "" && Number.isFinite(Number(rawNetChange))
    ? Number(rawNetChange)
    : null;
  const rawWeight = payload?.total_weight_pct;
  const parsedWeight = rawWeight !== null && rawWeight !== undefined && rawWeight !== "" && Number.isFinite(Number(rawWeight))
    ? Number(rawWeight)
    : items.reduce((sum, item) => sum + (item?.weight_pct != null && Number.isFinite(Number(item.weight_pct)) ? Number(item.weight_pct) : 0), 0);
  const rawHolderCount = payload?.holder_count ?? items.length;
  const holderCount = Number.isFinite(Number(rawHolderCount)) ? Number(rawHolderCount) : items.length;
  const buyingCount = payload?.buying_etf_count != null && Number.isFinite(Number(payload.buying_etf_count))
    ? Number(payload.buying_etf_count)
    : comparable.filter((item) => Number(item.change_shares) > 0).length;
  const sellingCount = payload?.selling_etf_count != null && Number.isFinite(Number(payload.selling_etf_count))
    ? Number(payload.selling_etf_count)
    : comparable.filter((item) => Number(item.change_shares) < 0).length;
  return {
    stock_id: stockId,
    holder_count: holderCount,
    total_weight_pct: parsedWeight,
    net_change_shares: comparable.length
      ? (parsedNetChange ?? comparable.reduce((sum, item) => sum + Number(item.change_shares), 0))
      : null,
    buying_etf_count: buyingCount,
    selling_etf_count: sellingCount,
    latest_as_of: items.map((item) => String(item?.as_of || "")).filter(Boolean).sort().slice(-1)[0] || null,
    loading: props.loadingLookupIds.includes(stockId),
    error: props.stockLookupErrors?.[stockId] || "",
  };
}));
const selectedLookupPayloads = computed(() => selectedLookupIds.value.map((stockId) => props.stockLookups?.[stockId]).filter(Boolean));
const stockLookupPending = computed(() => selectedLookupIds.value.some((stockId) => props.loadingLookupIds.includes(stockId) || !props.stockLookups?.[stockId] && !props.stockLookupErrors?.[stockId]));
const stockLookupHasErrors = computed(() => selectedLookupIds.value.some((stockId) => Boolean(props.stockLookupErrors?.[stockId])));
const stockLookupRows = computed(() => selectedLookupPayloads.value.length === selectedLookupIds.value.length && !stockLookupHasErrors.value
  ? buildStockEtfIntersection(selectedLookupPayloads.value)
  : []);
const singleStockFlowRows = computed(() => selectedLookupIds.value.length === 1
  ? buildStockEtfFlowRows(props.stockLookups?.[selectedLookupIds.value[0]])
  : []);
const filteredOverview = computed(() => {
  const query = overviewQuery.value.toLocaleLowerCase("zh-Hant");
  return props.overview.filter((item) => !query || [item.etf_id, item.name].some((value) => String(value || "").toLocaleLowerCase("zh-Hant").includes(query)));
});
const filteredDividends = computed(() => filterAndSortDividends(dividendItems.value, {
  query: dividendQuery.value,
  range: dividendRange.value,
}));
const displayedDividends = computed(() => filteredDividends.value.slice(0, 120));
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
const selectedSimilarityPair = computed(() => (props.toolkit?.similarity?.pairs || [])
  .find((item) => isSameEtfPair(item, similarityLeft.value, similarityRight.value)));
const similarityPairMeta = computed(() => {
  const pair = selectedSimilarityPair.value;
  if (!pair) return null;
  return {
    leftDate: pair.left_holding_date,
    rightDate: pair.right_holding_date,
    leftCoverage: pair.left_weight_coverage_pct,
    rightCoverage: pair.right_weight_coverage_pct,
  };
});
const similarityPairReady = computed(() => {
  const pair = selectedSimilarityPair.value;
  if (!pair) return false;
  if (pair.left_weight_coverage_pct == null || pair.right_weight_coverage_pct == null) return false;
  const leftCoverage = Number(pair.left_weight_coverage_pct);
  const rightCoverage = Number(pair.right_weight_coverage_pct);
  return pair.quality === "ready"
    && Boolean(pair.left_holding_date)
    && pair.left_holding_date === pair.right_holding_date
    && Number.isFinite(leftCoverage)
    && Number.isFinite(rightCoverage)
    && leftCoverage >= 60
    && rightCoverage >= 60;
});
const similarityQualityLabel = computed(() => {
  if (!selectedSimilarityPair.value) return "完整持股明細待選擇";
  return similarityPairReady.value ? "同日完整持股 · 已正規化" : "資料待補";
});
const similarityResult = computed(() => {
  const pair = selectedSimilarityPair.value;
  if (pair && !similarityPairReady.value) return { available: false };
  if (pair) return {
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
  };
  return calculateHoldingSimilarity(props.diffs[similarityLeft.value], props.diffs[similarityRight.value]);
});
const similarityLoading = computed(() => props.mode === "similarity" && props.loadingDetail && (!props.diffs[similarityLeft.value] || !props.diffs[similarityRight.value]));
const retirementResult = computed(() => calculateRetirementProjection(retirementInput));
const retirementSelectedItem = computed(() => retirementItems.value.find((item) => item.etf_id === retirementEtfId.value));
const retirementReferenceNote = computed(() => {
  const item = retirementSelectedItem.value;
  if (!item) return "自訂假設：請依自己的風險承受度調整，系統不預測未來報酬。";
  const basis = suggestionBasisLabel(item.suggestion_basis || item.reference_basis || item.return_basis || item.basis);
  const referenceReturn = item.reference_annual_return_pct ?? item.suggested_annual_return_pct;
  const returnNote = referenceReturn == null ? "年化參考待補" : `歷史年化參考 ${formatMetricPercent(referenceReturn)}`;
  const trailingYield = item.trailing_cash_distribution_yield_pct ?? item.ttm_dividend_yield_pct;
  const dividend = trailingYield == null ? "配息資料不足" : `近 12 月現金配息／最新收盤 ${unsignedPercent(trailingYield)}`;
  const historyNote = canAutoFillRetirementReturn(item)
    ? "已帶入可修改的歷史情境值"
    : "歷史未滿三年，只顯示參考、不自動帶入；目前保留自訂報酬率";
  return `${item.etf_id} 參考採 ${basis}（${returnNote}）；${historyNote}；${dividend}。歷史資料不代表未來。`;
});
const retirementChartPoints = computed(() => {
  const points = retirementResult.value.yearly;
  if (points.length <= 12) return points;
  const interval = Math.max(1, Math.ceil((points.length - 1) / 10));
  return points.filter((point, index) => index === 0 || index === points.length - 1 || index % interval === 0);
});

watch(performanceItems, (items) => {
  if (!performanceSelections.some(Boolean) && items.length) {
    defaultPerformanceSelectionIds(items).forEach((id, index) => { performanceSelections[index] = id; });
  }
}, { immediate: true });
watch(similarityOptions, (items) => {
  if (!similarityLeft.value && items[0]) similarityLeft.value = items[0].etf_id;
  if (!similarityRight.value && items[1]) similarityRight.value = items[1].etf_id;
}, { immediate: true });
watch(() => props.toolkit?.similarity?.pairs, (pairs) => {
  if ((props.comparisonIds || []).length >= 2 || !Array.isArray(pairs) || !pairs.length) return;
  const validIds = new Set(similarityOptions.value.map((item) => item.etf_id));
  const hasValidSelection = similarityLeft.value && similarityRight.value
    && similarityLeft.value !== similarityRight.value
    && (!validIds.size || (validIds.has(similarityLeft.value) && validIds.has(similarityRight.value)));
  if (hasValidSelection) return;
  const pair = pairs[0];
  similarityLeft.value = String(pair.left_etf_id || pair.etf_id_a || pair.etf_a || "");
  similarityRight.value = String(pair.right_etf_id || pair.etf_id_b || pair.etf_b || "");
}, { deep: true, immediate: true });
watch(() => props.comparisonIds, (ids) => {
  const normalized = [...new Set((ids || []).map(String).filter(Boolean))];
  if (normalized.length) {
    performanceSelections.fill("");
    normalized.slice(0, performanceSelections.length).forEach((id, index) => { performanceSelections[index] = id; });
  }
  if (normalized[0]) similarityLeft.value = normalized[0];
  if (normalized[1]) similarityRight.value = normalized[1];
}, { deep: true, immediate: true });
watch(() => props.rankingDays, (value) => { rankingDaysLocal.value = value; });
watch(() => props.rankingOnlyActive, (value) => { rankingOnlyActiveLocal.value = value; });
watch([similarityLeft, similarityRight], ([left, right]) => {
  if (props.mode !== "similarity") return;
  if (left) emit("request-diff", left);
  if (right) emit("request-diff", right);
});
watch(() => props.mode, (mode) => {
  if (mode !== "similarity") return;
  if (similarityLeft.value) emit("request-diff", similarityLeft.value);
  if (similarityRight.value) emit("request-diff", similarityRight.value);
}, { immediate: true });
watch(retirementEtfId, () => {
  const item = retirementSelectedItem.value;
  if (!item) {
    if (lastAutoFilledReturn.value !== null && retirementInput.annualReturnPct === lastAutoFilledReturn.value) {
      retirementInput.annualReturnPct = 6;
    }
    lastAutoFilledReturn.value = null;
    return;
  }
  const suggested = item.suggested_annual_return_pct ?? item.recommended_annual_return_pct;
  if (canAutoFillRetirementReturn(item) && suggested !== null && suggested !== undefined && suggested !== "" && Number.isFinite(Number(suggested))) {
    const nextReturn = Number(suggested);
    retirementInput.annualReturnPct = nextReturn;
    lastAutoFilledReturn.value = nextReturn;
  } else if (lastAutoFilledReturn.value !== null && retirementInput.annualReturnPct === lastAutoFilledReturn.value) {
    // Switching from an auto-filled >=3y ETF to a <3y ETF restores the editable 6% default.
    retirementInput.annualReturnPct = 6;
    lastAutoFilledReturn.value = null;
  }
  const fee = item.fee_pct ?? item.annual_fee_pct;
  if (fee !== null && fee !== undefined && fee !== "" && Number.isFinite(Number(fee))) retirementInput.annualFeePct = Number(fee);
});

function metricTone(value) {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return "neutral";
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed === 0) return "neutral";
  return parsed > 0 ? "positive" : "negative";
}
function unsignedPercent(value, digits = 2) {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return "—";
  const parsed = Number(value);
  return Number.isFinite(parsed) ? `${parsed.toFixed(digits)}%` : "—";
}
function dividendStatus(item) {
  if (item?.days_until_ex_date === null || item?.days_until_ex_date === undefined || item?.days_until_ex_date === "") {
    return { label: "日期待確認", tone: "is-warn" };
  }
  const days = Number(item.days_until_ex_date);
  if (!Number.isFinite(days)) return { label: "日期待確認", tone: "is-warn" };
  if (days < 0) return { label: "已除息", tone: "is-muted" };
  if (days === 0) return { label: "今日除息", tone: "is-warn" };
  return { label: `${days} 天後`, tone: "is-ok" };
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
function recommendationFor(etfId) {
  return (props.recommendations?.items || []).find((item) => String(item?.etf_id || "") === String(etfId || ""));
}
function suggestionBasisLabel(value) {
  return {
    cash_distribution_total_return_cagr: "現金配息再投入年化報酬",
    price_cagr_plus_trailing_cash_yield_approximation: "價格年化加近 12 月現金配息率的近似值",
    unadjusted_price_cagr: "未調整價格年化報酬",
  }[value] || value || "歷史資料";
}
function projectionHeight(value) {
  const max = Math.max(1, ...retirementChartPoints.value.map((point) => point.balance));
  return Math.max(3, Number(value) / max * 100);
}
function normalizeLookupStock(value) {
  return String(value?.stock_id || value || "").trim().match(/^\d{4}$/)?.[0] || "";
}
function formatShareCount(value) {
  if (value === null || value === undefined || value === "") return "—";
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.round(parsed).toLocaleString("zh-TW") : "—";
}
function formatShareChange(value) {
  if (value === null || value === undefined || value === "") return "歷史待補";
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return "歷史待補";
  return `${parsed > 0 ? "+" : ""}${Math.round(parsed).toLocaleString("zh-TW")} 股`;
}
function flowLabel(value) {
  if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) return "待比較";
  if (Number(value) > 0) return "加碼";
  if (Number(value) < 0) return "減碼";
  return "持平";
}
function addLookupStock(value) {
  const stockId = normalizeLookupStock(value);
  if (!stockId) {
    lookupValidation.value = "請輸入四位數股票代號，或從搜尋結果選擇股票。";
    return;
  }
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
}
function openTopHoldingLookup(item) {
  addLookupStock(item?.stock_id);
  emit("open-stock-lookup");
}
function applyRankingFilters() {
  emit("ranking-change", { days: rankingDaysLocal.value, onlyActive: rankingOnlyActiveLocal.value });
}
</script>

<style src="./etf-tool-suite.css" scoped></style>
