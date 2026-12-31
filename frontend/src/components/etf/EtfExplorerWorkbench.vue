<template>
  <section class="etf-workbench" :aria-labelledby="showHeader ? 'etf-workbench-title' : undefined" :aria-label="showHeader ? undefined : title">
    <header v-if="showHeader" class="etf-workbench__header">
      <div>
        <h1 id="etf-workbench-title">{{ title }}</h1>
      </div>
      <div class="etf-workbench__meta">
        <span class="num"><Database :size="15" aria-hidden="true" /> 資料日 {{ dataDate }}</span>
        <button type="button" class="etf-icon-button" :disabled="loading" aria-label="重新整理 ETF 資料" @click="$emit('refresh')">
          <RefreshCw :size="17" :class="{ 'is-spinning': loading }" aria-hidden="true" />
        </button>
      </div>
    </header>

    <div v-if="error" class="etf-workbench__alert" role="alert">
      <CircleAlert :size="18" aria-hidden="true" />
      <span>{{ error }}</span>
      <button type="button" @click="$emit('refresh')">重試</button>
    </div>

    <div class="etf-workbench__toolbar" aria-label="ETF 篩選工具">
      <label class="etf-search">
        <Search :size="17" aria-hidden="true" />
        <span class="sr-only">搜尋 ETF</span>
        <input ref="searchInput" v-model.trim="query" type="search" placeholder="搜尋代號、名稱、主題或投信" />
        <button v-if="query" type="button" aria-label="清除搜尋" @click="query = ''"><X :size="16" aria-hidden="true" /></button>
      </label>

      <label class="etf-control">
        <span>排序</span>
        <select v-model="sortKey">
          <option value="match">盤面適配度</option>
          <option value="momentum">成分股 20 日動能</option>
          <option value="flow">持股調整估值</option>
          <option value="diversification">分散度</option>
          <option value="code">ETF 代碼</option>
        </select>
      </label>

      <div class="etf-view-toggle" aria-label="版面模式">
        <button type="button" :aria-pressed="viewMode === 'list'" aria-label="清單模式" @click="viewMode = 'list'">
          <List :size="18" aria-hidden="true" />
        </button>
        <button type="button" :aria-pressed="viewMode === 'grid'" aria-label="卡片模式" @click="viewMode = 'grid'">
          <LayoutGrid :size="18" aria-hidden="true" />
        </button>
      </div>

      <label class="etf-control etf-control--compact">
        <span>主題</span>
        <select v-model="themeFilter">
          <option value="all">全部主題</option>
          <option v-for="theme in themes" :key="theme" :value="theme">{{ theme }}</option>
        </select>
      </label>

      <label class="etf-control etf-control--compact">
        <span>建議</span>
        <select v-model="actionFilter">
          <option value="all">全部建議</option>
          <option v-for="action in actions" :key="action" :value="action">{{ action }}</option>
        </select>
      </label>

      <div class="etf-toolbar-end">
        <div class="etf-segmented" aria-label="ETF 類型">
          <button v-for="option in typeOptions" :key="option.value" type="button" :aria-pressed="typeFilter === option.value" @click="typeFilter = option.value">
            {{ option.label }}
          </button>
        </div>
        <button v-if="hasActiveFilters" type="button" class="etf-reset-btn" @click="resetFilters">重設</button>
      </div>
    </div>

    <div v-if="loading && !items.length" class="etf-workbench__state" role="status">
      <LoaderCircle :size="28" class="is-spinning" aria-hidden="true" />
      <strong>正在整理 ETF 資料</strong>
      <span>載入完成後將顯示盤面排序。</span>
    </div>

    <div v-else-if="!filteredItems.length" class="etf-workbench__state">
      <SearchX :size="30" aria-hidden="true" />
      <strong>沒有符合條件的 ETF</strong>
      <span>換一個主題或清除篩選再試。</span>
      <button type="button" @click="resetFilters">清除篩選</button>
    </div>

    <div v-else class="etf-workbench__body">
      <section class="etf-list-panel" aria-label="ETF 排序清單">
        <div v-if="viewMode === 'list'" class="etf-list-head" aria-hidden="true">
          <span>#</span>
          <span>ETF / 主題</span>
          <span>適配</span>
          <span>{{ activeSortMetricHeader }}</span>
          <span>風險</span>
          <span class="etf-list-head__cmp">比較</span>
        </div>

        <div :class="viewMode === 'grid' ? 'etf-grid' : 'etf-list'">
          <div
            v-for="item in pagedItems"
            :key="item.etfId"
            class="etf-result"
            :class="[{ 'is-selected': item.etfId === selectedId }, `etf-result--${viewMode}`]"
          >
            <button
              type="button"
              class="etf-result__select"
              :aria-pressed="item.etfId === selectedId"
              @click="selectItem(item.etfId, { explicit: true })"
            >
              <span class="etf-result__rank num">{{ item.rank }}</span>
              <span class="etf-result__identity">
                <span><strong class="num">{{ item.etfId }}</strong></span>
                <b>{{ item.name }}</b>
                <small>{{ item.theme }} · {{ item.isActive ? "主動式" : "被動式" }}</small>
              </span>
              <span class="etf-result__score num">
                <strong>{{ item.score ?? "—" }}</strong>
                <progress
                  v-if="item.score != null"
                  :value="item.score"
                  max="100"
                  :aria-label="`${item.etfId} 匹配分 ${item.score}`"
                ></progress>
              </span>
              <span class="etf-result__momentum num" :class="`is-${sortMetricDisplay(item).tone}`">
                <small v-if="viewMode === 'grid'" class="etf-result__metric-label">{{ activeSortMetricHeader }}</small>
                <span class="etf-result__metric-value">
                  <component :is="sortMetricDisplay(item).icon" v-if="sortMetricDisplay(item).icon" :size="14" aria-hidden="true" />
                  {{ sortMetricDisplay(item).text }}
                </span>
              </span>
              <span class="etf-result__risk" :class="riskTone(item)">
                <TriangleAlert v-if="item.riskFlags.length" :size="15" aria-hidden="true" />
                <CircleCheck v-else :size="15" aria-hidden="true" />
                {{ riskLabel(item) }}
              </span>
            </button>
            <button
              type="button"
              class="etf-result__compare"
              :class="{ 'is-added': compareIds.includes(item.etfId) }"
              :aria-pressed="compareIds.includes(item.etfId)"
              :aria-label="compareIds.includes(item.etfId) ? `從比較清單移除 ${item.etfId}` : `將 ${item.etfId} 加入比較清單`"
              :disabled="isCompareFull && !compareIds.includes(item.etfId)"
              :title="compareToggleTitle(item.etfId)"
              @click="toggleCompare(item.etfId)"
            >
              <Star :size="15" :fill="compareIds.includes(item.etfId) ? 'currentColor' : 'none'" aria-hidden="true" />
            </button>
          </div>
        </div>

        <footer class="etf-list-footer">
          <span class="num">顯示 {{ pageStart }}–{{ pageEnd }} / {{ filteredItems.length }} 檔</span>
          <div class="etf-pagination">
            <button type="button" :disabled="page === 1" aria-label="上一頁" @click="page -= 1"><ChevronLeft :size="16" /></button>
            <span class="num">第 {{ page }} / {{ totalPages }} 頁</span>
            <button type="button" :disabled="page === totalPages" aria-label="下一頁" @click="page += 1"><ChevronRight :size="16" /></button>
          </div>
        </footer>
      </section>

      <aside class="etf-detail-panel" aria-live="polite">
        <template v-if="selectedItem">
          <header class="etf-detail-head">
            <div class="etf-detail-head__title">
              <div class="etf-detail-head__name-row">
                <span class="etf-detail-head__code num">{{ selectedItem.etfId }}</span>
                <h2>{{ selectedItem.name }}</h2>
              </div>
              <p class="etf-detail-meta num">
                <span class="etf-badge">{{ selectedItem.theme }}</span>
                <span>{{ selectedItem.isActive ? "主動式" : "被動式" }}</span>
                <span v-if="selectedItem.holdingsCount != null">持股 {{ selectedItem.holdingsCount }} 檔</span>
                <span>信心 {{ confidenceLabel(selectedItem.confidence) }}</span>
                <span v-if="selectedItem.asOf">{{ selectedItem.asOf }}</span>
              </p>
            </div>
            <div class="etf-detail-head__actions">
              <button
                type="button"
                class="etf-compare-button"
                :class="{ 'is-added': compareIds.includes(selectedItem.etfId) }"
                :disabled="isCompareFull && !compareIds.includes(selectedItem.etfId)"
                :title="compareToggleTitle(selectedItem.etfId)"
                @click="toggleCompare(selectedItem.etfId)"
              >
                <component :is="compareIds.includes(selectedItem.etfId) ? Check : Plus" :size="16" aria-hidden="true" />
                {{ detailCompareLabel(selectedItem.etfId) }}
              </button>
              <button type="button" class="etf-icon-button" aria-label="關閉詳細資料" @click="clearSelection"><X :size="18" /></button>
            </div>
          </header>

          <div class="etf-detail-jumps" aria-label="前往其他 ETF 工具">
            <button type="button" @click="emitJumpTool('performance')">
              <ChartNoAxesCombined :size="14" aria-hidden="true" />
              績效比較
            </button>
            <button type="button" @click="emitJumpTool('dividends')">
              <CalendarDays :size="14" aria-hidden="true" />
              配息日曆
            </button>
            <button type="button" @click="emitJumpTool('similarity')">
              <GitCompareArrows :size="14" aria-hidden="true" />
              持股相似度
            </button>
            <button type="button" @click="emitJumpTool('retirement')">
              <PiggyBank :size="14" aria-hidden="true" />
              退休試算
            </button>
          </div>

          <div class="etf-detail-summary">
            <section class="etf-score-card">
              <span>盤面適配度</span>
              <strong class="num">{{ selectedItem.score ?? "—" }}<small>/100</small></strong>
              <progress v-if="selectedItem.score != null" :value="selectedItem.score" max="100"></progress>
              <b>{{ selectedItem.action }}</b>
            </section>
            <section class="etf-verdict-card">
              <h3>重點判讀</h3>
              <ul v-if="selectedItem.reasons.length" class="etf-reason-list">
                <li v-for="reason in selectedItem.reasons.slice(0, 3)" :key="reason">
                  <CircleCheck :size="15" aria-hidden="true" />
                  <span>{{ reason }}</span>
                </li>
              </ul>
              <p v-else class="etf-empty-inline">資料整理中，先依盤面分數與持股結構判讀。</p>

              <div v-if="selectedItem.riskFlags.length" class="etf-risk-box">
                <strong><TriangleAlert :size="14" aria-hidden="true" /> 風險留意</strong>
                <ul>
                  <li v-for="risk in selectedItem.riskFlags.slice(0, 3)" :key="risk">{{ risk }}</li>
                </ul>
              </div>
              <p v-else class="etf-risk-clear"><CircleCheck :size="14" aria-hidden="true" /> 無顯著集中度或資料警示</p>
            </section>
          </div>

          <div class="etf-detail-grid">
            <section class="etf-factor-card">
              <div class="etf-factor-card__head">
                <h3>盤面適配因子</h3>
                <span v-if="selectedBreakdown" class="etf-factor-card__total num">總分 {{ selectedBreakdown.total ?? selectedItem.score ?? "—" }}</span>
              </div>
              <template v-if="selectedBreakdown">
                <dl class="etf-factor-list">
                  <div class="etf-factor-item">
                    <dt>成分股觀點 <small class="num">{{ weightPctLabel(selectedBreakdown.view.weight, 35) }}</small></dt>
                    <dd class="num">
                      <span :class="`is-${metricTone(selectedBreakdown.view.raw)}`">{{ selectedBreakdown.view.available ? formatSignedNumber(selectedBreakdown.view.raw, 1) : "—" }}</span>
                      <small class="etf-factor-subscore">{{ selectedBreakdown.view.available && selectedBreakdown.view.score != null ? `${selectedBreakdown.view.score} 分` : "覆蓋不足（基準 50）" }}</small>
                    </dd>
                    <progress v-if="selectedBreakdown.view.available && selectedBreakdown.view.score != null" :value="selectedBreakdown.view.score" max="100"></progress>
                  </div>

                  <div class="etf-factor-item">
                    <dt>成分股 20 日動能 <small class="num">{{ weightPctLabel(selectedBreakdown.momentum.weight, 25) }}</small></dt>
                    <dd class="num">
                      <span :class="`is-${metricTone(selectedBreakdown.momentum.raw)}`">{{ selectedBreakdown.momentum.available ? formatSignedPercent(selectedBreakdown.momentum.raw) : "—" }}</span>
                      <small class="etf-factor-subscore">{{ selectedBreakdown.momentum.available && selectedBreakdown.momentum.score != null ? `${selectedBreakdown.momentum.score} 分` : "覆蓋不足（基準 50）" }}</small>
                    </dd>
                    <progress v-if="selectedBreakdown.momentum.available && selectedBreakdown.momentum.score != null" :value="selectedBreakdown.momentum.score" max="100"></progress>
                  </div>

                  <div class="etf-factor-item">
                    <dt>偏多廣度 <small class="num">{{ weightPctLabel(selectedBreakdown.breadth.weight, 15) }}</small></dt>
                    <dd class="num">
                      <span>{{ selectedBreakdown.breadth.available ? formatPercent(selectedBreakdown.breadth.raw) : "—" }}</span>
                      <small class="etf-factor-subscore">{{ selectedBreakdown.breadth.available && selectedBreakdown.breadth.score != null ? `${selectedBreakdown.breadth.score} 分` : "覆蓋不足" }}</small>
                    </dd>
                    <progress v-if="selectedBreakdown.breadth.available && selectedBreakdown.breadth.score != null" :value="selectedBreakdown.breadth.score" max="100"></progress>
                  </div>

                  <div class="etf-factor-item">
                    <dt>持股分散度 <small class="num">{{ weightPctLabel(selectedBreakdown.diversification.weight, 15) }}</small></dt>
                    <dd class="num">
                      <span>{{ selectedBreakdown.diversification.available && selectedBreakdown.diversification.raw != null ? `前十 ${formatPercent(selectedBreakdown.diversification.raw)}` : "—" }}</span>
                      <small class="etf-factor-subscore">{{ selectedBreakdown.diversification.available && selectedBreakdown.diversification.score != null ? `${selectedBreakdown.diversification.score} 分` : "權重待補" }}</small>
                    </dd>
                    <progress v-if="selectedBreakdown.diversification.available && selectedBreakdown.diversification.score != null" :value="selectedBreakdown.diversification.score" max="100"></progress>
                  </div>

                  <div class="etf-factor-item">
                    <dt>資料新鮮度 <small class="num">{{ weightPctLabel(selectedBreakdown.freshness.weight, 10) }}</small></dt>
                    <dd class="num">
                      <span>{{ freshnessSummary(selectedBreakdown.freshness) }}</span>
                      <small class="etf-factor-subscore">{{ selectedBreakdown.freshness.score != null ? `${selectedBreakdown.freshness.score} 分` : "待確認" }}</small>
                    </dd>
                    <progress v-if="selectedBreakdown.freshness.score != null" :value="selectedBreakdown.freshness.score" max="100"></progress>
                  </div>
                </dl>
                <div class="etf-factor-footer num">
                  <span>策略覆蓋 {{ formatPercent(selectedItem.strategyCoverage) }} · 動能覆蓋 {{ formatPercent(selectedItem.momentumCoverage) }}</span>
                  <span v-if="selectedBreakdown.bearish_penalty > 0" class="etf-penalty-pill">偏空盤扣分 −{{ selectedBreakdown.bearish_penalty.toFixed(1) }}</span>
                </div>
              </template>
              <p v-else class="etf-empty-copy">尚未產生盤面評分拆解。</p>
            </section>

            <section class="etf-holdings-card">
              <h3>前五大持股 <span>占比</span></h3>
              <ol v-if="selectedItem.topHoldings.length">
                <li v-for="holding in selectedItem.topHoldings.slice(0, 5)" :key="holding.stock_id">
                  <router-link
                    v-if="holding.stock_id"
                    class="etf-stock-link"
                    :to="{ path: '/chart', query: { stock_id: holding.stock_id } }"
                  >
                    {{ holding.stock_name || holding.stock_id }} <small class="num">{{ holding.stock_id }}</small>
                  </router-link>
                  <span v-else>{{ holding.stock_name || "—" }}</span>
                  <progress v-if="holding.weight_pct != null && holding.weight_pct !== ''" :value="Number(holding.weight_pct)" max="100"></progress>
                  <b class="num">{{ formatPercent(holding.weight_pct, 2) }}</b>
                </li>
              </ol>
              <p v-else class="etf-empty-copy">目前沒有可顯示的持股占比。</p>
            </section>
          </div>

          <details class="etf-disclosure">
            <summary>
              <span><TableProperties :size="16" aria-hidden="true" /> 每日持股明細</span>
              <small class="num">{{ diffSummaryLabel }}</small>
            </summary>
            <div class="etf-disclosure__body">
              <div class="etf-disclosure__meta num">
                <span>比較區間 <strong>{{ diffMeta.periodLabel }}</strong></span>
                <span>當期調整估值 <strong :class="`is-${metricTone(diffMeta.netBuyValue)}`">{{ formatCompactValue(diffMeta.netBuyValue) }}</strong></span>
              </div>

              <div v-if="loadingDetail && !hasLoadedFullDiff" class="etf-disclosure__loading" role="status">
                <LoaderCircle :size="16" class="is-spinning" aria-hidden="true" />
                <span>正在載入持股明細…</span>
              </div>

              <template v-else-if="selectedHoldingRows.length">
                <div class="etf-disclosure__controls">
                  <div class="etf-segmented etf-segmented--compact" role="group" aria-label="持股異動狀態篩選">
                    <button
                      v-for="opt in holdingStatusOptions"
                      :key="opt.value"
                      type="button"
                      :aria-pressed="holdingStatusFilter === opt.value"
                      @click="holdingStatusFilter = opt.value"
                    >
                      {{ opt.label }}
                    </button>
                  </div>
                  <label class="etf-disclosure__search">
                    <Search :size="14" aria-hidden="true" />
                    <input v-model.trim="holdingQuery" type="search" placeholder="搜尋成分股代碼或名稱" />
                  </label>
                </div>

                <div v-if="filteredHoldingRows.length" class="etf-disclosure__table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>代碼</th>
                        <th>名稱</th>
                        <th>狀態</th>
                        <th class="num-col">持股變化</th>
                        <th class="num-col">調整估值</th>
                        <th class="num-col">目前權重</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="row in visibleHoldingRows" :key="row.stock_id">
                        <td class="num">
                          <router-link
                            v-if="row.stock_id"
                            class="etf-stock-link num"
                            :to="{ path: '/chart', query: { stock_id: row.stock_id } }"
                          >{{ row.stock_id }}</router-link>
                          <span v-else>—</span>
                        </td>
                        <td>{{ row.stock_name || "—" }}</td>
                        <td><span class="etf-holding-pill" :class="holdingStatusTone(row.status)">{{ holdingStatus(row.status) }}</span></td>
                        <td
                          class="num num-col"
                          :class="`is-${row.status === 'baseline' ? 'neutral' : metricTone(row.change_shares)}`"
                          :title="row.status === 'baseline' ? undefined : (formatExactSharesTooltip(row.change_shares, { signed: true }) || undefined)"
                        >
                          {{ row.status === "baseline" ? "—" : formatLots(row.change_shares, { signed: true }) }}
                        </td>
                        <td class="num num-col" :class="`is-${metricTone(row.change_value)}`">
                          {{ formatCompactValue(row.change_value) }}
                        </td>
                        <td
                          class="num num-col"
                          :title="row.prev_weight_pct != null ? `前期 ${formatPercent(row.prev_weight_pct, 2)}` : undefined"
                        >
                          {{ formatPercent(row.cur_weight_pct, 2) }}
                        </td>
                      </tr>
                    </tbody>
                  </table>
                  <button
                    v-if="filteredHoldingRows.length > holdingRowLimit"
                    type="button"
                    class="etf-text-button"
                    @click="showAllHoldings = !showAllHoldings"
                  >
                    {{ showAllHoldings ? "收合明細" : `顯示全部 ${filteredHoldingRows.length} 筆` }}
                  </button>
                </div>
                <div v-else class="etf-disclosure__empty-filter">
                  <span>沒有符合條件的持股明細</span>
                  <button type="button" class="etf-reset-btn" @click="resetHoldingFilters">重設篩選</button>
                </div>
              </template>
              <p v-else class="etf-empty-copy">選取 ETF 後，持股異動資料會顯示在這裡。</p>
            </div>
          </details>

          <details class="etf-disclosure">
            <summary><span><ArrowLeftRight :size="16" aria-hidden="true" /> 全市場跨 ETF 持股調整</span><small>{{ rankingWindow }}</small></summary>
            <div class="etf-flow-pairs">
              <section>
                <h4>調整增加</h4>
                <p v-for="row in ranking?.buys?.slice(0, 5) || []" :key="`buy-${row.stock_id}`">
                  <router-link class="etf-stock-link" :to="{ path: '/chart', query: { stock_id: row.stock_id } }">
                    {{ row.stock_name || row.stock_id }} <small class="num">{{ row.stock_id }}</small>
                  </router-link>
                  <b class="is-positive num">{{ formatRankingRowValue(row) }}</b>
                </p>
                <p v-if="!(ranking?.buys?.length)" class="etf-empty-inline">此期間無調整增加標的。</p>
              </section>
              <section>
                <h4>調整減少</h4>
                <p v-for="row in ranking?.sells?.slice(0, 5) || []" :key="`sell-${row.stock_id}`">
                  <router-link class="etf-stock-link" :to="{ path: '/chart', query: { stock_id: row.stock_id } }">
                    {{ row.stock_name || row.stock_id }} <small class="num">{{ row.stock_id }}</small>
                  </router-link>
                  <b class="is-negative num">{{ formatRankingRowValue(row) }}</b>
                </p>
                <p v-if="!(ranking?.sells?.length)" class="etf-empty-inline">此期間無調整減少標的。</p>
              </section>
            </div>
          </details>
        </template>

        <div v-else class="etf-workbench__state etf-workbench__state--detail">
          <PanelRightOpen :size="30" aria-hidden="true" />
          <strong>選一檔 ETF 開始判讀</strong>
          <span>左側清單會保留目前的搜尋與排序條件。</span>
        </div>
      </aside>
    </div>

    <EtfCompareTray
      v-if="showCompareTray && compareItems.length"
      :items="compareItems"
      :max-items="maxCompare"
      @add="focusSearch"
      @clear="clearCompare"
      @open="$emit('open-compare', compareIds)"
      @remove="toggleCompare"
    />
  </section>
</template>

<script setup>
import { computed, markRaw, onUnmounted, ref, watch } from "vue";
import {
  ArrowLeftRight,
  CalendarDays,
  ChartNoAxesCombined,
  Check,
  ChevronLeft,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  Database,
  GitCompareArrows,
  LayoutGrid,
  List,
  LoaderCircle,
  Minus,
  PanelRightOpen,
  PiggyBank,
  Plus,
  RefreshCw,
  Search,
  SearchX,
  Star,
  TableProperties,
  TrendingDown,
  TrendingUp,
  TriangleAlert,
  X,
} from "@lucide/vue";
import EtfCompareTray from "./EtfCompareTray.vue";
import { formatExactSharesTooltip, formatLots } from "./etfToolModel.js";
import {
  filterEtfWorkbenchItems,
  filterHoldingDiffRows,
  formatCompactValue,
  formatPercent,
  formatSignedNumber,
  formatSignedPercent,
  metricTone,
  normalizeEtfWorkbenchItems,
  sortEtfWorkbenchItems,
} from "./etfWorkbenchModel.js";

const props = defineProps({
  title: { type: String, default: "ETF 探索工作台" },
  showHeader: { type: Boolean, default: true },
  showCompareTray: { type: Boolean, default: true },
  recommendations: { type: Object, default: () => ({ items: [], market_context: {} }) },
  overview: { type: Array, default: () => [] },
  dailyChanges: { type: Object, default: () => ({ items: [] }) },
  ranking: { type: Object, default: () => ({ buys: [], sells: [] }) },
  diff: { type: Object, default: null },
  loading: { type: Boolean, default: false },
  loadingDetail: { type: Boolean, default: false },
  error: { type: String, default: "" },
  initialSelectedId: { type: String, default: "" },
  initialCompareIds: { type: Array, default: () => [] },
  pageSize: { type: Number, default: 8 },
  maxCompare: { type: Number, default: 5 },
  rankingDays: { type: Number, default: 1 },
});

const emit = defineEmits([
  "compare-change",
  "jump-tool",
  "open-compare",
  "refresh",
  "request-detail",
  "select-etf",
]);

const query = ref("");
const debouncedQuery = ref("");
const themeFilter = ref("all");
const typeFilter = ref("all");
const actionFilter = ref("all");
const sortKey = ref("match");
const viewMode = ref("list");
const page = ref(1);
const selectedId = ref(props.initialSelectedId);
const compareIds = ref([...new Set(props.initialCompareIds.map(String))].slice(0, props.maxCompare));
const showAllHoldings = ref(false);
const holdingStatusFilter = ref("all");
const holdingQuery = ref("");
const searchInput = ref(null);
const holdingRowLimit = 8;
let queryDebounceTimer = null;

const typeOptions = [
  { label: "全部", value: "all" },
  { label: "主動", value: "active" },
  { label: "被動", value: "passive" },
];
const holdingStatusOptions = [
  { label: "全部", value: "all" },
  { label: "僅異動", value: "changed" },
  { label: "新建倉／清倉", value: "entry_exit" },
];

const items = computed(() => normalizeEtfWorkbenchItems(
  props.recommendations?.items || [],
  props.overview,
  props.recommendations?.market_context || null,
));
const themes = computed(() => [...new Set(items.value.map((item) => item.theme).filter(Boolean))].sort((a, b) => a.localeCompare(b, "zh-Hant")));
const actions = computed(() => [...new Set(items.value.map((item) => item.action).filter(Boolean))]);
const hasActiveFilters = computed(() =>
  Boolean(query.value || themeFilter.value !== "all" || typeFilter.value !== "all" || actionFilter.value !== "all")
);
const filteredItems = computed(() => sortEtfWorkbenchItems(filterEtfWorkbenchItems(items.value, {
  query: debouncedQuery.value,
  theme: themeFilter.value,
  type: typeFilter.value,
  action: actionFilter.value,
}), sortKey.value));
const totalPages = computed(() => Math.max(1, Math.ceil(filteredItems.value.length / Math.max(1, props.pageSize))));
const pagedItems = computed(() => filteredItems.value.slice((page.value - 1) * props.pageSize, page.value * props.pageSize));
const pageStart = computed(() => filteredItems.value.length ? (page.value - 1) * props.pageSize + 1 : 0);
const pageEnd = computed(() => Math.min(page.value * props.pageSize, filteredItems.value.length));
const selectedItem = computed(() => items.value.find((item) => item.etfId === selectedId.value) || null);
const selectedBreakdown = computed(() => selectedItem.value?.scoreBreakdown || null);
const compareItems = computed(() => compareIds.value.map((id) => items.value.find((item) => item.etfId === id)).filter(Boolean));
const isCompareFull = computed(() => compareIds.value.length >= props.maxCompare);
const dataDate = computed(() => props.recommendations?.as_of || props.recommendations?.holdings_latest_date || "—");
const activeSortMetricHeader = computed(() => {
  if (sortKey.value === "flow") return "調整估值";
  if (sortKey.value === "diversification") return "前十集中";
  return "20 日動能";
});
const hasLoadedFullDiff = computed(() => Boolean(props.diff?.etf_id === selectedId.value && Array.isArray(props.diff.items)));
const selectedHoldingRows = computed(() => {
  if (hasLoadedFullDiff.value) return props.diff.items;
  return (props.dailyChanges?.items || []).filter((row) => String(row.etf_id) === selectedId.value);
});
const filteredHoldingRows = computed(() => filterHoldingDiffRows(selectedHoldingRows.value, {
  status: holdingStatusFilter.value,
  query: holdingQuery.value,
}));
const visibleHoldingRows = computed(() => (
  showAllHoldings.value ? filteredHoldingRows.value : filteredHoldingRows.value.slice(0, holdingRowLimit)
));
const diffMeta = computed(() => {
  if (hasLoadedFullDiff.value) {
    const asOf = props.diff.as_of || selectedItem.value?.asOf || "—";
    const prevDate = props.diff.prev_date || "";
    const isBaseline = Boolean(props.diff.is_baseline);
    const periodLabel = isBaseline
      ? `首日快照 ${asOf}`
      : (prevDate && asOf ? `${prevDate} → ${asOf}` : asOf);
    return {
      periodLabel,
      netBuyValue: props.diff.net_buy_value ?? null,
      changedCount: props.diff.changed_count ?? null,
    };
  }
  const asOf = selectedItem.value?.asOf || "—";
  return {
    periodLabel: asOf,
    netBuyValue: selectedItem.value?.netBuyValue ?? null,
    changedCount: selectedItem.value?.changedCount ?? null,
  };
});
const diffSummaryLabel = computed(() => {
  const total = selectedHoldingRows.value.length;
  const changed = diffMeta.value.changedCount;
  if (hasLoadedFullDiff.value && changed !== null && !props.diff?.is_baseline) {
    return `${diffMeta.value.periodLabel} · 異動 ${changed} / ${total} 筆`;
  }
  return `${total} 筆`;
});
const rankingWindow = computed(() => props.rankingDays === 1 ? "當日" : `${props.rankingDays} 日`);

watch(query, (value) => {
  if (queryDebounceTimer != null) window.clearTimeout(queryDebounceTimer);
  queryDebounceTimer = window.setTimeout(() => {
    debouncedQuery.value = value;
    queryDebounceTimer = null;
  }, 150);
});

watch([debouncedQuery, themeFilter, typeFilter, actionFilter, sortKey, viewMode], () => { page.value = 1; });
watch([holdingStatusFilter, holdingQuery], () => { showAllHoldings.value = false; });
watch(totalPages, (value) => { if (page.value > value) page.value = value; });
watch([items, () => props.loading], ([value, isLoading]) => {
  if (!value.length) return;
  if (selectedId.value && value.some((item) => item.etfId === selectedId.value)) {
    syncPageForSelected(selectedId.value);
    emit("request-detail", selectedId.value);
  } else {
    selectItem(value[0].etfId, { explicit: false });
  }
  if (!isLoading && props.showCompareTray) {
    const pruned = compareIds.value.filter((id) => value.some((item) => item.etfId === id));
    if (pruned.length !== compareIds.value.length) {
      compareIds.value = pruned;
      emit("compare-change", [...pruned]);
    }
  }
}, { immediate: true });
watch(filteredItems, (value) => {
  if (!value.length) return;
  if (selectedId.value && value.some((item) => item.etfId === selectedId.value)) {
    syncPageForSelected(selectedId.value);
  } else {
    selectItem(value[0].etfId, { explicit: false });
  }
});
watch(() => props.initialSelectedId, (value) => {
  const next = String(value || "").trim();
  if (!next || next === selectedId.value) return;
  if (items.value.length && !items.value.some((item) => item.etfId === next)) {
    if (!selectedId.value || !items.value.some((item) => item.etfId === selectedId.value)) {
      selectItem(items.value[0].etfId, { explicit: false });
    }
    return;
  }
  selectItem(next, { explicit: false });
  syncPageForSelected(next);
});
watch(() => props.initialCompareIds, (value) => {
  const next = [...new Set((value || []).map(String).filter(Boolean))].slice(0, props.maxCompare);
  if (JSON.stringify(next) !== JSON.stringify(compareIds.value)) {
    compareIds.value = next;
  }
}, { deep: true });

onUnmounted(() => {
  if (queryDebounceTimer != null) window.clearTimeout(queryDebounceTimer);
});

function syncPageForSelected(id) {
  const idx = filteredItems.value.findIndex((item) => item.etfId === id);
  if (idx >= 0) {
    const targetPage = Math.floor(idx / Math.max(1, props.pageSize)) + 1;
    if (page.value !== targetPage) page.value = targetPage;
  }
}

function selectItem(id, { explicit = true } = {}) {
  selectedId.value = String(id);
  showAllHoldings.value = false;
  holdingStatusFilter.value = "all";
  holdingQuery.value = "";
  emit("select-etf", selectedId.value, { explicit });
  emit("request-detail", selectedId.value);
}

function clearSelection() {
  selectedId.value = "";
  emit("select-etf", null, { explicit: true });
}

function emitJumpTool(tab) {
  if (!selectedItem.value) return;
  emit("jump-tool", { tab, etfId: selectedItem.value.etfId });
}

function toggleCompare(id) {
  const target = String(id);
  if (compareIds.value.includes(target)) {
    compareIds.value = compareIds.value.filter((item) => item !== target);
  } else if (compareIds.value.length < props.maxCompare) {
    compareIds.value = [...compareIds.value, target];
  } else {
    return;
  }
  emit("compare-change", [...compareIds.value]);
}

function clearCompare() {
  compareIds.value = [];
  emit("compare-change", []);
}

function focusSearch() {
  searchInput.value?.focus();
}

function resetFilters() {
  if (queryDebounceTimer != null) window.clearTimeout(queryDebounceTimer);
  query.value = "";
  debouncedQuery.value = "";
  themeFilter.value = "all";
  typeFilter.value = "all";
  actionFilter.value = "all";
  sortKey.value = "match";
}

function resetHoldingFilters() {
  holdingStatusFilter.value = "all";
  holdingQuery.value = "";
}

function compareToggleTitle(etfId) {
  if (compareIds.value.includes(etfId)) return `從比較清單移除 ${etfId}`;
  if (isCompareFull.value) return `比較清單已滿（最多 ${props.maxCompare} 檔），請先移除既有標的`;
  return `將 ${etfId} 加入比較清單`;
}

function detailCompareLabel(etfId) {
  if (compareIds.value.includes(etfId)) return "已加入比較";
  if (isCompareFull.value) return `比較已滿 (${compareIds.value.length}/${props.maxCompare})`;
  return "加入比較";
}

function sortMetricDisplay(item) {
  if (sortKey.value === "flow") {
    return {
      text: formatCompactValue(item.netBuyValue),
      tone: metricTone(item.netBuyValue),
      icon: markRaw(ArrowLeftRight),
    };
  }
  if (sortKey.value === "diversification") {
    return {
      text: formatPercent(item.concentration),
      tone: item.concentration != null && item.concentration > 75 ? "negative" : "neutral",
      icon: null,
    };
  }
  return {
    text: formatSignedPercent(item.momentum20d),
    tone: metricTone(item.momentum20d),
    icon: trendIcon(item.momentum20d),
  };
}

function weightPctLabel(weight, fallbackPct) {
  const pct = typeof weight === "number" && Number.isFinite(weight)
    ? Math.round(weight * 100)
    : fallbackPct;
  return `${pct}%`;
}

function freshnessSummary(freshness) {
  const statusLabel = {
    current: "當日",
    recent: "近期",
    stale: "落後",
  }[freshness?.status] || "待確認";
  const lag = freshness?.lag_sessions;
  if (lag === 0) return `${statusLabel}（同步）`;
  if (typeof lag === "number" && Number.isFinite(lag) && lag > 0) {
    return `${statusLabel}（落後 ${lag} 交易日）`;
  }
  return statusLabel;
}

function trendIcon(value) {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return markRaw(Minus);
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed === 0) return markRaw(Minus);
  return markRaw(parsed > 0 ? TrendingUp : TrendingDown);
}

function riskLabel(item) {
  if (item.riskFlags.length) return item.riskFlags.length > 1 ? `${item.riskFlags.length} 項` : "注意";
  return "一般";
}

function riskTone(item) {
  if (item.riskFlags.length >= 2 || (item.concentration != null && item.concentration > 80)) return "is-high";
  if (item.riskFlags.length) return "is-medium";
  return "is-low";
}

function confidenceLabel(value) {
  return { high: "高", medium: "中", low: "低" }[value] || "待補";
}

function holdingStatus(value) {
  return {
    added: "新建倉",
    removed: "清倉",
    increased: "加碼",
    decreased: "減碼",
    unchanged: "持平",
    baseline: "首日快照",
  }[value] || value || "—";
}

function holdingStatusTone(value) {
  if (value === "added" || value === "increased") return "is-positive";
  if (value === "removed" || value === "decreased") return "is-negative";
  return "is-neutral";
}

function formatRankingRowValue(row) {
  if (row?.total_value !== null && row?.total_value !== undefined && row?.total_value !== "") {
    return formatCompactValue(row.total_value);
  }
  if (row?.total_change_shares !== null && row?.total_change_shares !== undefined) {
    return formatLots(row.total_change_shares, { signed: true });
  }
  return "—";
}

defineExpose({ focusSearch });
</script>

<style src="./etf-explorer-workbench.css" scoped></style>

