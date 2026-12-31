<template>
  <div class="valuation-page">
    <section class="valuation-toolbar">
      <div class="toolbar-title">
        <h2>台股價值估值總表</h2>
        <p class="muted">依歷史 PE、同業 PE 與同業 P/S 建立六段估值帶，整合合理價空間、河流圖與多維快篩。</p>
      </div>
      <form class="quick-search" @submit.prevent="submitValuationSearch">
        <StockSearch ref="valuationSearch" v-model="searchId" placeholder="輸入股票代號或名稱" @submit="loadStock" />
        <button type="submit" :disabled="detailLoading">查估值</button>
        <button type="button" class="secondary" :disabled="!visibleItems.length" @click="exportCsv">
          匯出 CSV
        </button>
        <button type="button" class="secondary" :disabled="listLoading" @click="refreshAllValuations">
          重新整理
        </button>
        <button v-if="!isStaticApiMode" type="button" class="secondary" :disabled="rebuildLoading" @click="rebuildAll">
          {{ rebuildLoading ? "重建中" : "重建估值" }}
        </button>
        <button v-if="!isStaticApiMode" type="button" class="secondary" :disabled="bootstrapLoading" @click="bootstrapFree">
          {{ bootstrapLoading ? bootstrapStage : "補齊資料" }}
        </button>
      </form>
    </section>

    <section class="freshness-strip" role="status" aria-label="估值資料基準與新鮮度">
      <div class="freshness-items num">
        <span>估值基準日 <b>{{ marketAsOf || "—" }}</b></span>
        <span>最新財報季 <b>{{ marketLatestEpsQuarter || "—" }}</b></span>
        <span>有效估值帶 <b>{{ summary.withBand }} / {{ summary.total }} 檔</b></span>
        <span>具 P/B 參考 <b>{{ summary.withPb }} 檔</b></span>
        <span v-if="freshnessInfo.manifestKlineDate">K 線資料日 <b>{{ freshnessInfo.manifestKlineDate }}</b></span>
      </div>
      <p v-if="freshnessInfo.hasKlineLag" class="val-lag-banner" role="status">
        {{ freshnessInfo.lagNotice }}
      </p>
    </section>

    <div v-if="bootstrapLoading" class="progress-outer">
      <div class="progress-inner" :style="{ width: bootstrapPct + '%' }"></div>
    </div>
    <p v-if="error" class="error status-line">{{ error }}</p>
    <p v-if="message" class="positive status-line">{{ message }}</p>

    <section class="market-strip">
      <div class="kpi-tile">
        <span>可用估值帶</span>
        <strong class="num">{{ summary.withBand }}<small> / {{ summary.total }}</small></strong>
        <small class="kpi-sub num">有 EPS {{ summary.withEps }} 檔</small>
      </div>
      <button
        type="button"
        class="kpi-tile kpi-action"
        :class="{ active: activeTier === 'CHEAP_GROUP' }"
        @click="toggleTierBucket('CHEAP_GROUP')"
      >
        <span>特價／便宜</span>
        <strong class="positive num">{{ summary.cheap }}</strong>
        <small class="kpi-sub">點擊快速篩選</small>
      </button>
      <button
        type="button"
        class="kpi-tile kpi-action"
        :class="{ active: activeTier === 'EXPENSIVE_GROUP' }"
        @click="toggleTierBucket('EXPENSIVE_GROUP')"
      >
        <span>昂貴／瘋狂</span>
        <strong class="negative num">{{ summary.expensive }}</strong>
        <small class="kpi-sub">點擊快速篩選</small>
      </button>
      <div class="kpi-tile">
        <span>市場中位 PE</span>
        <strong class="num">{{ formatPe(summary.medianPe, 1) }}</strong>
        <small class="kpi-sub">具本益比個股</small>
      </div>
    </section>

    <div class="valuation-workspace">
      <section class="valuation-board">
        <div class="board-head">
          <div>
            <h3>全市場估值列表</h3>
            <p class="muted num">
              符合 {{ visibleItems.length }} / {{ allItems.length }} 檔
              <template v-if="compareModel.items.length"> · 已選比較 {{ compareModel.items.length }}/{{ MAX_COMPARE_STOCKS }}</template>
            </p>
          </div>
          <div class="board-head-actions">
            <button
              v-if="compareModel.items.length"
              type="button"
              class="secondary compact num"
              @click="scrollToCompareTray"
            >
              檢視比較 ({{ compareModel.items.length }}/{{ MAX_COMPARE_STOCKS }})
            </button>
            <div class="density-switch" role="group" aria-label="表格欄位密度">
              <button
                type="button"
                :class="{ active: columnMode === 'compact' }"
                :aria-pressed="columnMode === 'compact'"
                @click="columnMode = 'compact'"
              >
                精簡欄位
              </button>
              <button
                type="button"
                :class="{ active: columnMode === 'full' }"
                :aria-pressed="columnMode === 'full'"
                @click="columnMode = 'full'"
              >
                完整欄位
              </button>
            </div>
          </div>
        </div>

        <div class="preset-bar" role="group" aria-label="快捷選股預設">
          <button
            v-for="preset in VALUATION_PRESETS"
            :key="preset.id"
            type="button"
            class="preset-chip"
            :class="{ active: activePreset === preset.id }"
            :title="preset.description"
            :aria-pressed="activePreset === preset.id"
            @click="togglePreset(preset.id)"
          >
            {{ preset.label }}
            <span v-if="preset.id === 'my_watchlist'" class="preset-count num">({{ watchlistIds.length }})</span>
          </button>
        </div>

        <div class="filters-grid">
          <input
            v-model.trim="tableSearch"
            type="search"
            aria-label="搜尋代號、名稱、產業、族群或題材"
            placeholder="搜尋代號、名稱、產業、族群、題材"
          />
          <select v-model="activeIndustry" aria-label="產業別">
            <option value="ALL">全部產業</option>
            <option v-for="ind in industryOptions" :key="ind" :value="ind">{{ ind }}</option>
          </select>
          <select v-model="activeGroup" aria-label="可比族群">
            <option value="ALL">全部族群</option>
            <option v-for="group in groupOptions" :key="group" :value="group">{{ group }}</option>
          </select>
          <select v-model="activeForecastMethod" aria-label="前瞻 EPS 方法">
            <option value="ALL">全部推估方法</option>
            <option v-for="[key, label] in forecastMethodOptions" :key="key" :value="key">{{ label }}</option>
          </select>
          <select v-model="activeConfidence" aria-label="推估信心度">
            <option value="ALL">全部信心度</option>
            <option v-for="[key, label] in confidenceOptions" :key="key" :value="key">{{ label }}</option>
          </select>
          <select v-model="activeGrade" aria-label="EPS 分級">
            <option value="ALL">全部 EPS 分級</option>
            <option v-for="g in VALUATION_EPS_GRADES" :key="g" :value="g">{{ g }} 級</option>
            <option value="無">無分級</option>
          </select>
          <select v-model="activeStatus" aria-label="估值模型狀態">
            <option value="ALL">全部模型狀態</option>
            <option v-for="[key, label] in statusOptions" :key="key" :value="key">{{ label }}</option>
          </select>
          <div class="range-pair" aria-label="本益比篩選範圍">
            <input v-model.trim="peMin" type="number" step="0.5" placeholder="PE ≥" aria-label="PE 最小值" />
            <span>–</span>
            <input v-model.trim="peMax" type="number" step="0.5" placeholder="PE ≤" aria-label="PE 最大值" />
          </div>
          <div class="range-pair" aria-label="合理價空間篩選範圍">
            <input v-model.trim="upsideMin" type="number" step="1" placeholder="空間% ≥" aria-label="合理價空間最小值" />
            <span>–</span>
            <input v-model.trim="upsideMax" type="number" step="1" placeholder="空間% ≤" aria-label="合理價空間最大值" />
          </div>
          <button v-if="hasTableFilters" type="button" class="secondary compact" @click="clearTableFilters">
            清除篩選
          </button>
        </div>

        <div class="tier-filter-row" role="group" aria-label="估值帶快篩">
          <button
            type="button"
            class="tier-filter"
            :class="{ active: activeTier === 'ALL' }"
            @click="activeTier = 'ALL'"
          >
            全部
          </button>
          <button
            v-for="t in VALUATION_TIERS"
            :key="t"
            type="button"
            class="tier-filter"
            :class="[tierClass(t), { active: activeTier === t }]"
            @click="activeTier = activeTier === t ? 'ALL' : t"
          >
            {{ t }}
          </button>
          <button
            type="button"
            class="tier-filter tier-unknown"
            :class="{ active: activeTier === '未知' }"
            @click="activeTier = activeTier === '未知' ? 'ALL' : '未知'"
          >
            未知
          </button>
        </div>

        <div class="table-wrap">
          <table class="valuation-table" :class="{ 'is-full': columnMode === 'full' }">
            <thead>
              <tr>
                <th class="col-sticky" :aria-sort="ariaSort('stock_id')">
                  <button type="button" class="th-sort" @click="setSort('stock_id')">
                    代碼 / 名稱 <i>{{ sortArrow('stock_id') }}</i>
                  </button>
                </th>
                <th class="num-col" :aria-sort="ariaSort('current_close')">
                  <button type="button" class="th-sort" @click="setSort('current_close')">
                    股價 <i>{{ sortArrow('current_close') }}</i>
                  </button>
                </th>
                <th :aria-sort="ariaSort('tier_rank')">
                  <button type="button" class="th-sort" @click="setSort('tier_rank')">
                    估值帶 <i>{{ sortArrow('tier_rank') }}</i>
                  </button>
                </th>
                <th class="num-col" :aria-sort="ariaSort('upside_to_fair_pct')">
                  <button type="button" class="th-sort" @click="setSort('upside_to_fair_pct')">
                    合理價空間 <i>{{ sortArrow('upside_to_fair_pct') }}</i>
                  </button>
                </th>
                <th class="num-col" :aria-sort="ariaSort('current_pe')">
                  <button type="button" class="th-sort" @click="setSort('current_pe')">
                    PE / P/B / P/S <i>{{ sortArrow('current_pe') }}</i>
                  </button>
                </th>
                <th class="num-col" :aria-sort="ariaSort('annual_eps_est')">
                  <button type="button" class="th-sort" @click="setSort('annual_eps_est')">
                    預估 EPS <i>{{ sortArrow('annual_eps_est') }}</i>
                  </button>
                </th>
                <th class="num-col" :aria-sort="ariaSort('pb_ratio')">
                  <button type="button" class="th-sort" @click="setSort('pb_ratio')">
                    P/B <i>{{ sortArrow('pb_ratio') }}</i>
                  </button>
                </th>
                <th class="num-col" :aria-sort="ariaSort('dividend_yield')">
                  <button type="button" class="th-sort" @click="setSort('dividend_yield')">
                    殖利率 <i>{{ sortArrow('dividend_yield') }}</i>
                  </button>
                </th>
                <template v-if="columnMode === 'full'">
                  <th class="num-col">合理區間</th>
                  <th class="num-col" :aria-sort="ariaSort('pe_percentile')">
                    <button type="button" class="th-sort" @click="setSort('pe_percentile')">
                      PE 百分位 <i>{{ sortArrow('pe_percentile') }}</i>
                    </button>
                  </th>
                  <th class="num-col" :aria-sort="ariaSort('revenue_avg_yoy')">
                    <button type="button" class="th-sort" @click="setSort('revenue_avg_yoy')">
                      營收 YoY <i>{{ sortArrow('revenue_avg_yoy') }}</i>
                    </button>
                  </th>
                  <th class="num-col" :aria-sort="ariaSort('market_cap_billion')">
                    <button type="button" class="th-sort" @click="setSort('market_cap_billion')">
                      市值 (億) <i>{{ sortArrow('market_cap_billion') }}</i>
                    </button>
                  </th>
                  <th>模型 / 狀態</th>
                </template>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="r in pagedItems"
                :key="r.stock_id"
                :class="{ 'is-selected': detail?.stock_id === r.stock_id }"
                @click="selectRow(r)"
              >
                <td class="col-sticky val-stock-cell">
                  <div class="stock-cell-top">
                    <span class="stock-id num">{{ r.stock_id }}</span>
                    <router-link :to="chartLink(r.stock_id)" class="stock-name-link" @click.stop>
                      {{ r.name || "—" }}
                    </router-link>
                  </div>
                  <span class="stock-cell-sub">{{ r.precise_group || r.industry || "—" }}</span>
                  <div class="row-actions">
                    <button
                      type="button"
                      class="row-action-btn"
                      :class="{ active: watchlistSet.has(String(r.stock_id)) }"
                      :disabled="watchlistPendingSet.has(String(r.stock_id))"
                      @click.stop="toggleWatchlist(r.stock_id)"
                    >
                      {{ watchlistSet.has(String(r.stock_id)) ? "已自選" : "+自選" }}
                    </button>
                    <button
                      type="button"
                      class="row-action-btn"
                      :class="{ active: compareSet.has(String(r.stock_id)) }"
                      @click.stop="handleToggleCompare(r.stock_id)"
                    >
                      {{ compareSet.has(String(r.stock_id)) ? "已比較" : "比較" }}
                    </button>
                  </div>
                </td>
                <td class="num-col num strong-cell">{{ formatFixed(r.current_close, 2) }}</td>
                <td class="tier-cell">
                  <div class="tier-cell-top">
                    <span class="tier-pill" :class="tierClass(r.tier)">{{ r.tier || "—" }}</span>
                    <span
                      v-if="columnMode === 'compact' && r.quality_flags?.length"
                      class="flag-inline-pill num"
                      :title="r._flagSummary"
                    >
                      提醒 {{ r.quality_flags.length }}
                    </span>
                  </div>
                  <div
                    v-if="r._markerPos.valid"
                    class="mini-tier-bar"
                    :title="r._markerPos.summaryText"
                    aria-hidden="true"
                  >
                    <span v-for="seg in 6" :key="seg" :class="'mseg-' + (seg - 1)"></span>
                    <i class="mini-tier-dot" :style="{ left: r._markerPos.percent + '%' }"></i>
                  </div>
                  <small
                    v-if="columnMode === 'compact' && !r._isNonPe && valuationFinite(r.pe_percentile) !== null"
                    class="cell-sub num"
                  >
                    5Y PE {{ formatPercent(r.pe_percentile, 0) }}
                  </small>
                </td>
                <td class="num-col num">
                  <strong :class="toneClass(r._upsidePct)">{{ formatSignedPercent(r._upsidePct, 1) }}</strong>
                  <small class="cell-sub">{{ r._fairRange }}</small>
                </td>
                <td class="num-col num">
                  <span v-if="r._isPs" class="ps-tag">{{ r._multipleLabel }}</span>
                  <span v-else-if="r._isPb" class="pb-tag">{{ r._multipleLabel }}</span>
                  <template v-else>{{ r._multipleLabel }}</template>
                </td>
                <td class="num-col num">
                  <strong>{{ formatFixed(r.annual_eps_est ?? r.forecast_eps, 2) }}</strong>
                  <small class="cell-sub">
                    {{ r._isPb ? valuationStatusLabel(r.status) : forecastMethodLabel(r.forecast_method) }}
                    <template v-if="!r._isPb && r.forecast_confidence"> · {{ forecastConfidenceLabel(r.forecast_confidence) }}</template>
                    <template v-if="r._ttmDelta !== null && !r._isNonPe">
                      · <em :class="toneClass(r._ttmDelta)">{{ formatSignedPercent(r._ttmDelta, 0) }}</em>
                    </template>
                  </small>
                </td>
                <td class="num-col num">{{ formatPb(r.pb_ratio) }}</td>
                <td class="num-col num">{{ formatPercent(r.dividend_yield, 2) }}</td>
                <template v-if="columnMode === 'full'">
                  <td class="num-col num">{{ r._fairRange }}</td>
                  <td class="num-col num">{{ r._isNonPe ? "—" : formatPercent(r.pe_percentile, 1) }}</td>
                  <td class="num-col num" :class="toneClass(r.revenue_avg_yoy)">
                    {{ formatSignedPercent(r.revenue_avg_yoy, 1) }}
                  </td>
                  <td class="num-col num">{{ formatMarketCapBillion(r.market_cap_billion, 1) }}</td>
                  <td>
                    <span class="status-pill" :class="'status-' + (r.status || 'unknown')">
                      {{ valuationStatusLabel(r.status) }}
                    </span>
                    <small v-if="r.quality_flags?.length" class="flag-count-pill num" :title="r._flagSummary">
                      提醒 {{ r.quality_flags.length }}
                    </small>
                  </td>
                </template>
              </tr>
            </tbody>
          </table>
          <div v-if="visibleItems.length > pagedItems.length" class="load-more">
            <span class="muted num">已顯示 {{ pagedItems.length }} / {{ visibleItems.length }} 檔</span>
            <button type="button" class="secondary" @click="displayLimit += 200">載入更多</button>
          </div>
          <p v-if="!listLoading && !visibleItems.length" class="muted empty">沒有符合條件的股票。</p>
          <p v-if="listLoading" class="muted empty">載入估值資料中...</p>
        </div>
      </section>

      <div
        v-if="mobileDrawerOpen && isCompactViewport"
        class="valuation-drawer-backdrop"
        aria-hidden="true"
        @click="closeMobileDrawer"
      ></div>

      <aside
        v-if="detail"
        ref="inspectorHostRef"
        class="valuation-inspector-host"
        :class="{ 'is-drawer-open': mobileDrawerOpen && isCompactViewport }"
        aria-label="個股估值檢視側欄"
      >
        <ValuationInspector
          :detail="detail"
          :active-scenario-id="activeScenarioId"
          :loading="detailLoading"
          :drawer-mode="mobileDrawerOpen && isCompactViewport"
          :is-watchlisted="watchlistSet.has(String(detail.stock_id))"
          :watchlist-pending="watchlistPendingSet.has(String(detail.stock_id))"
          :is-compared="compareSet.has(String(detail.stock_id))"
          @update:active-scenario-id="activeScenarioId = $event"
          @close="closeMobileDrawer"
          @toggle-watchlist="toggleWatchlist"
          @toggle-compare="handleToggleCompare"
        />
      </aside>
    </div>

    <ValuationCompareTray
      :items="compareModel.items"
      :highlights="compareModel.highlights"
      :max-items="MAX_COMPARE_STOCKS"
      :limit-reached="compareLimitReached"
      @remove="removeCompareStock"
      @clear="clearCompareStocks"
      @select="focusStockById"
    />

    <details class="ui-disclosure review-queue-disclosure">
      <summary>
        待審法人共識覆核佇列
        <span v-if="reviewQueue.count > 0" class="review-count-pill num">{{ reviewQueue.count }} 筆</span>
      </summary>
      <div class="ui-disclosure__body review-queue-body">
        <p class="review-queue-disclaimer" role="status">
          待人工覆核，不影響自動推薦估值。僅作為研究團隊核實法人預估之候選清單。
        </p>
        <p v-if="!reviewQueue.items.length" class="muted review-queue-empty">
          目前無待審法人共識項目。
        </p>
        <div v-else class="review-queue-table-wrap">
          <table class="review-queue-table">
            <thead>
              <tr>
                <th>代碼</th>
                <th>目標年度</th>
                <th class="num-col">法人預估 EPS</th>
                <th>研究機構</th>
                <th>來源標題</th>
                <th>發布日</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in reviewQueue.items" :key="item.estimateId">
                <td class="num">
                  <button type="button" class="review-stock-btn" @click="focusStockById(item.stockId)">
                    {{ item.stockId }}
                  </button>
                </td>
                <td class="num">{{ item.targetYear ?? "—" }}</td>
                <td class="num-col num">{{ formatFixed(item.eps, 2) }}</td>
                <td>{{ item.institution }}</td>
                <td>
                  <a
                    v-if="item.sourceUrl"
                    :href="item.sourceUrl"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="review-source-link"
                  >
                    {{ item.sourceTitle }}
                  </a>
                  <span v-else>{{ item.sourceTitle }}</span>
                  <small v-if="item.notes" class="review-note">{{ item.notes }}</small>
                </td>
                <td class="num">{{ item.publishedAt }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </details>
  </div>
</template>

<script setup>
import { ref, shallowRef, computed, onMounted, onUnmounted, watch, nextTick } from "vue";
import { useRoute, useRouter } from "vue-router";
import {
  cachedFetch,
  fetchJson,
  fetchStaticManifest,
  invalidate,
  isStaticApiMode,
} from "../stores/apiCache";
import {
  FORECAST_CONFIDENCE_LABELS,
  FORECAST_METHOD_LABELS,
  MAX_COMPARE_STOCKS,
  VALUATION_EPS_GRADES,
  VALUATION_PRESETS,
  VALUATION_STATUS_LABELS,
  VALUATION_TIER_RANK,
  VALUATION_TIERS,
  WATCHLIST_STORAGE_KEY,
  buildDetailFromRow,
  buildValuationCompareItems,
  buildValuationCsv,
  buildValuationFreshness,
  buildValuationRouteQuery,
  computeMarkerPosition,
  computeRowPe,
  computeTtmVsForwardDeltaPct,
  computeUpsidePct,
  defaultSortDirection,
  describeQualityFlags,
  extractValidPriceBounds,
  filterValuationRows,
  forecastConfidenceLabel,
  forecastMethodLabel,
  formatFixed,
  formatMarketCapBillion,
  formatPb,
  formatPe,
  formatPercent,
  formatRowFairRange,
  formatRowMultiple,
  formatSignedPercent,
  isPbValuation,
  isPsValuation,
  mergeValuationDetail,
  normalizeReviewQueuePayload,
  normalizeWatchlistStockId,
  parseNumberList,
  parseValuationRouteQuery,
  parseWatchlistStorage,
  serializeWatchlistStorage,
  sortValuationRows,
  toggleCompareStock,
  valuationFinite,
  valuationStatusLabel,
} from "../models/valuationModel.js";
import StockSearch from "../components/StockSearch.vue";
import ValuationInspector from "../components/valuation/ValuationInspector.vue";
import ValuationCompareTray from "../components/valuation/ValuationCompareTray.vue";

const route = useRoute();
const router = useRouter();

const forecastMethodOptions = Object.entries(FORECAST_METHOD_LABELS);
const confidenceOptions = Object.entries(FORECAST_CONFIDENCE_LABELS);
const statusOptions = Object.entries(VALUATION_STATUS_LABELS);

const valuationSearch = ref(null);
const searchId = ref("2330");
const selectedStockId = ref("2330");
const tableSearch = ref("");
const debouncedTableSearch = ref("");
const activePreset = ref("ALL");
const activeTier = ref("ALL");
const activeIndustry = ref("ALL");
const activeGroup = ref("ALL");
const activeGrade = ref("ALL");
const activeStatus = ref("ALL");
const activeForecastMethod = ref("ALL");
const activeConfidence = ref("ALL");
const peMin = ref("");
const peMax = ref("");
const upsideMin = ref("");
const upsideMax = ref("");
const sortKey = ref("tier_rank");
const sortDir = ref("asc");
const columnMode = ref("compact");
const compareIds = ref([]);
const compareLimitReached = ref(false);
const displayLimit = ref(240);

const detail = shallowRef(null);
const activeScenarioId = ref("base");
const allItems = shallowRef([]);
const detailIndex = shallowRef({});
const staticManifest = shallowRef(null);
const reviewQueue = shallowRef({ generatedAt: "", count: 0, items: [] });

const detailLoading = ref(false);
const listLoading = ref(false);
const rebuildLoading = ref(false);
const bootstrapLoading = ref(false);
const bootstrapStage = ref("");
const bootstrapPct = ref(0);
const error = ref("");
const message = ref("");

const watchlistIds = ref([]);
const watchlistPendingIds = ref([]);

const inspectorHostRef = ref(null);
const isCompactViewport = ref(false);
const mobileDrawerOpen = ref(false);

let detailFetchToken = 0;
let unmounted = false;
let tableSearchTimer = null;
let routeApplyToken = 0;
let applyingRouteQuery = false;
let lastSyncedSignature = null;
let viewportMediaQuery = null;
let drawerSavedScrollY = null;

// Synchronous watchlist hydration in static mode so `?preset=my_watchlist` survives reload with zero empty flash
function readLocalWatchlistSync() {
  if (typeof window === "undefined") return [];
  try {
    return parseWatchlistStorage(window.localStorage.getItem(WATCHLIST_STORAGE_KEY));
  } catch {
    return [];
  }
}

if (isStaticApiMode) {
  watchlistIds.value = readLocalWatchlistSync();
}

const watchlistSet = computed(() => new Set(watchlistIds.value));
const watchlistPendingSet = computed(() => new Set(watchlistPendingIds.value));
const compareSet = computed(() => new Set(compareIds.value));

function applyRouteQuery(queryObj, { immediateSearch = false } = {}) {
  const token = ++routeApplyToken;
  applyingRouteQuery = true;
  const parsed = parseValuationRouteQuery(queryObj);
  if (parsed.stockId) {
    searchId.value = parsed.stockId;
    selectedStockId.value = parsed.stockId;
  }
  tableSearch.value = parsed.q;
  if (immediateSearch) {
    if (tableSearchTimer != null) {
      window.clearTimeout(tableSearchTimer);
      tableSearchTimer = null;
    }
    debouncedTableSearch.value = parsed.q;
  }
  activePreset.value = parsed.preset;
  activeTier.value = parsed.tier;
  activeIndustry.value = parsed.industry;
  activeGroup.value = parsed.preciseGroup;
  activeGrade.value = parsed.grade;
  activeStatus.value = parsed.status;
  activeForecastMethod.value = parsed.forecastMethod;
  activeConfidence.value = parsed.confidence;
  peMin.value = parsed.peMin;
  peMax.value = parsed.peMax;
  upsideMin.value = parsed.upsideMin;
  upsideMax.value = parsed.upsideMax;
  sortKey.value = parsed.sort;
  sortDir.value = parsed.dir;
  columnMode.value = parsed.cols;
  compareIds.value = parsed.compare;

  nextTick(() => {
    if (token === routeApplyToken) applyingRouteQuery = false;
  });
  return parsed;
}

function currentQueryState() {
  return {
    stockId: selectedStockId.value,
    q: debouncedTableSearch.value,
    preset: activePreset.value,
    tier: activeTier.value,
    industry: activeIndustry.value,
    preciseGroup: activeGroup.value,
    grade: activeGrade.value,
    status: activeStatus.value,
    forecastMethod: activeForecastMethod.value,
    confidence: activeConfidence.value,
    peMin: peMin.value,
    peMax: peMax.value,
    upsideMin: upsideMin.value,
    upsideMax: upsideMax.value,
    sort: sortKey.value,
    dir: sortDir.value,
    cols: columnMode.value,
    compare: compareIds.value,
  };
}

function syncStateToUrl() {
  if (applyingRouteQuery || unmounted) return;
  const next = buildValuationRouteQuery(currentQueryState(), route.query);
  const current = buildValuationRouteQuery(parseValuationRouteQuery(route.query), route.query);
  if (next.signature === current.signature) {
    lastSyncedSignature = next.signature;
    return;
  }
  lastSyncedSignature = next.signature;
  router.replace({ path: "/valuation", query: next.query }).catch(() => {});
}

// Hydrate route query synchronously before first render
const initialParsedQuery = applyRouteQuery(route.query, { immediateSearch: true });

const summary = computed(() => {
  const rows = allItems.value;
  const peVals = rows
    .map((r) => computeRowPe(r))
    .filter((v) => v !== null && Number.isFinite(v))
    .sort((a, b) => a - b);
  const mid = peVals.length ? peVals[Math.floor(peVals.length / 2)] : null;
  return {
    total: rows.length,
    withEps: rows.filter((r) => {
      const eps = valuationFinite(r.annual_eps_est ?? r.forecast_eps);
      return eps !== null && eps > 0;
    }).length,
    withBand: rows.filter((r) => String(r.status || "").startsWith("ok_") && Object.hasOwn(VALUATION_TIER_RANK, r.tier)).length,
    withPb: rows.filter((r) => valuationFinite(r.pb_ratio) !== null).length,
    cheap: rows.filter((r) => r.tier === "特價" || r.tier === "便宜").length,
    expensive: rows.filter((r) => r.tier === "昂貴" || r.tier === "瘋狂").length,
    medianPe: mid,
  };
});

const marketAsOf = computed(() => {
  let latest = "";
  for (const r of allItems.value) {
    const d = String(r.as_of || "").trim();
    if (d && d > latest) latest = d;
  }
  return latest || detail.value?.as_of || "";
});

const marketLatestEpsQuarter = computed(() => {
  let latest = "";
  for (const r of allItems.value) {
    const q = String(r.latest_eps_quarter || "").trim();
    if (q && q > latest) latest = q;
  }
  return latest || detail.value?.latest_eps_quarter || "";
});

const freshnessInfo = computed(() => buildValuationFreshness(marketAsOf.value, staticManifest.value));

const industryOptions = computed(() =>
  Array.from(new Set(allItems.value.map((r) => String(r.industry || "").trim()).filter(Boolean)))
    .sort((a, b) => a.localeCompare(b, "zh-Hant")),
);

const groupOptions = computed(() =>
  Array.from(new Set(allItems.value.map((r) => String(r.precise_group || "").trim()).filter(Boolean)))
    .sort((a, b) => a.localeCompare(b, "zh-Hant")),
);

const hasTableFilters = computed(() =>
  Boolean(
    tableSearch.value
    || activePreset.value !== "ALL"
    || activeTier.value !== "ALL"
    || activeIndustry.value !== "ALL"
    || activeGroup.value !== "ALL"
    || activeGrade.value !== "ALL"
    || activeStatus.value !== "ALL"
    || activeForecastMethod.value !== "ALL"
    || activeConfidence.value !== "ALL"
    || peMin.value !== ""
    || peMax.value !== ""
    || upsideMin.value !== ""
    || upsideMax.value !== "",
  ),
);

const visibleItems = computed(() => {
  const filtered = filterValuationRows(
    allItems.value,
    {
      query: debouncedTableSearch.value,
      preset: activePreset.value,
      tier: activeTier.value,
      industry: activeIndustry.value,
      preciseGroup: activeGroup.value,
      grade: activeGrade.value,
      status: activeStatus.value,
      forecastMethod: activeForecastMethod.value,
      confidence: activeConfidence.value,
      peMin: peMin.value,
      peMax: peMax.value,
      upsideMin: upsideMin.value,
      upsideMax: upsideMax.value,
    },
    { watchlistSet: watchlistSet.value },
  );
  return sortValuationRows(filtered, sortKey.value, sortDir.value);
});

const pagedItems = computed(() => visibleItems.value.slice(0, displayLimit.value));

const compareModel = computed(() => buildValuationCompareItems(allItems.value, compareIds.value));

function toggleTierBucket(bucket) {
  activeTier.value = activeTier.value === bucket ? "ALL" : bucket;
}

function togglePreset(presetId) {
  activePreset.value = activePreset.value === presetId ? "ALL" : presetId;
}

function clearTableFilters() {
  if (tableSearchTimer != null) window.clearTimeout(tableSearchTimer);
  tableSearch.value = "";
  debouncedTableSearch.value = "";
  activePreset.value = "ALL";
  activeTier.value = "ALL";
  activeIndustry.value = "ALL";
  activeGroup.value = "ALL";
  activeGrade.value = "ALL";
  activeStatus.value = "ALL";
  activeForecastMethod.value = "ALL";
  activeConfidence.value = "ALL";
  peMin.value = "";
  peMax.value = "";
  upsideMin.value = "";
  upsideMax.value = "";
}

function ariaSort(key) {
  if (sortKey.value !== key) return "none";
  return sortDir.value === "asc" ? "ascending" : "descending";
}

function sortArrow(key) {
  if (sortKey.value !== key) return "↕";
  return sortDir.value === "asc" ? "↑" : "↓";
}

function setSort(key) {
  if (sortKey.value === key) {
    sortDir.value = sortDir.value === "asc" ? "desc" : "asc";
  } else {
    sortKey.value = key;
    sortDir.value = defaultSortDirection(key);
  }
}

function resetDisplayLimit() {
  displayLimit.value = 240;
}

function chartLink(stockId) {
  return { path: "/chart", query: { stock_id: String(stockId || "") } };
}

function toneClass(value) {
  const n = valuationFinite(value);
  if (n === null || n === 0) return "";
  return n > 0 ? "positive" : "negative";
}

function tierClass(tier) {
  if (tier === "特價") return "tier-special";
  if (tier === "便宜") return "tier-cheap";
  if (tier === "合理") return "tier-fair";
  if (tier === "偏高") return "tier-high";
  if (tier === "昂貴") return "tier-expensive";
  if (tier === "瘋狂") return "tier-crazy";
  return "tier-unknown";
}

function pruneUnknownCompareIds() {
  if (!allItems.value.length || !compareIds.value.length) return;
  const knownIds = new Set();
  for (const row of allItems.value) {
    const sid = normalizeWatchlistStockId(row?.stock_id);
    if (sid) knownIds.add(sid);
  }
  const pruned = [];
  const seen = new Set();
  for (const raw of compareIds.value) {
    const sid = normalizeWatchlistStockId(raw);
    if (sid && knownIds.has(sid) && !seen.has(sid)) {
      seen.add(sid);
      pruned.push(sid);
    }
  }
  if (
    pruned.length !== compareIds.value.length
    || pruned.some((id, idx) => id !== compareIds.value[idx])
  ) {
    compareIds.value = pruned;
    if (pruned.length < MAX_COMPARE_STOCKS) {
      compareLimitReached.value = false;
    }
  }
}

function handleToggleCompare(stockId) {
  pruneUnknownCompareIds();
  const res = toggleCompareStock(compareIds.value, stockId, MAX_COMPARE_STOCKS);
  compareIds.value = res.ids;
  compareLimitReached.value = res.limitReached;
}

function removeCompareStock(stockId) {
  const sid = normalizeWatchlistStockId(stockId);
  compareIds.value = compareIds.value.filter((id) => id !== sid);
  compareLimitReached.value = false;
}

function clearCompareStocks() {
  compareIds.value = [];
  compareLimitReached.value = false;
}

function scrollToCompareTray() {
  const el = document.getElementById("valuation-compare-tray");
  el?.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function exportCsv() {
  if (!visibleItems.value.length || typeof window === "undefined") return;
  const csv = buildValuationCsv(visibleItems.value);
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const datePart = marketAsOf.value || new Date().toISOString().slice(0, 10);
  const a = document.createElement("a");
  a.href = url;
  a.download = `valuation-${datePart}.csv`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function loadWatchlist(force = false) {
  if (isStaticApiMode) {
    watchlistIds.value = readLocalWatchlistSync();
    return;
  }
  try {
    const url = "/api/watchlist";
    if (force) invalidate(url);
    const payload = await cachedFetch(url, () => fetchJson(url, { force }), { force });
    if (unmounted) return;
    watchlistIds.value = parseWatchlistStorage(payload?.items || []);
  } catch {
    // Fail-soft: keep existing watchlist state without emitting a page error
  }
}

async function toggleWatchlist(stockId) {
  const sid = normalizeWatchlistStockId(stockId);
  if (!sid || watchlistPendingSet.value.has(sid)) return;
  const currentlyIn = watchlistSet.value.has(sid);

  if (isStaticApiMode) {
    const next = currentlyIn
      ? watchlistIds.value.filter((id) => id !== sid)
      : [...watchlistIds.value, sid];
    watchlistIds.value = next;
    try {
      window.localStorage.setItem(WATCHLIST_STORAGE_KEY, serializeWatchlistStorage(next));
    } catch {
      // Ignore quota errors cleanly
    }
    return;
  }

  watchlistPendingIds.value = [...watchlistPendingIds.value, sid];
  try {
    const endpoint = currentlyIn
      ? `/api/watchlist/remove?stock_id=${encodeURIComponent(sid)}`
      : `/api/watchlist/add?stock_id=${encodeURIComponent(sid)}`;
    await fetchJson(endpoint, { method: "POST" });
    invalidate("/api/watchlist");
    if (unmounted) return;
    watchlistIds.value = currentlyIn
      ? watchlistIds.value.filter((id) => id !== sid)
      : [...watchlistIds.value, sid];
  } catch (e) {
    if (!unmounted) error.value = e.message || "更新自選股失敗";
  } finally {
    if (!unmounted) {
      watchlistPendingIds.value = watchlistPendingIds.value.filter((id) => id !== sid);
    }
  }
}

async function loadReviewQueue(force = false) {
  const url = "/api/valuation/review-queue";
  try {
    if (force) invalidate(url);
    const payload = await cachedFetch(url, () => fetchJson(url, { force }), { force });
    if (unmounted) return;
    reviewQueue.value = normalizeReviewQueuePayload(payload);
  } catch {
    // Fail-soft: empty or missing review queue must never trigger .error
    if (!unmounted) reviewQueue.value = { generatedAt: "", count: 0, items: [] };
  }
}

async function loadDetailIndex(force = false) {
  const url = "/api/valuation/detail-index?quarters=8";
  try {
    if (force) invalidate(url);
    const payload = await cachedFetch(url, () => fetchJson(url, { force }), { force });
    if (unmounted) return;
    detailIndex.value = Object.fromEntries(
      (payload.items || []).map((item) => [String(item.stock_id), item]),
    );
  } catch {
    if (!unmounted) detailIndex.value = {};
  }
}

async function loadValuations(force = false) {
  listLoading.value = true;
  error.value = "";
  const url = "/api/valuation?sort=stock_id&direction=asc&limit=5000";
  try {
    if (force) invalidate(url);
    const payload = await cachedFetch(url, () => fetchJson(url, { force }), { force });
    if (unmounted) return;
    allItems.value = (payload.items || []).map((x) => {
      const hotTags = Array.isArray(x.hot_tags) ? x.hot_tags : [];
      const isPs = isPsValuation(x);
      const isPb = !isPs && isPbValuation(x);
      const isNonPe = isPs || isPb;
      const bounds = extractValidPriceBounds([x.price_b1, x.price_b2, x.price_b3, x.price_b4, x.price_b5]);
      const priceAnchors = parseNumberList(x.price_anchors_json);
      const upsidePct = computeUpsidePct(x);
      const markerPos = computeMarkerPosition(x.current_close, bounds, {
        priceAnchors,
        upsideToFairPct: upsidePct,
      });
      const flags = describeQualityFlags(x.quality_flags);
      return {
        ...x,
        hot_tags: hotTags,
        current_pe: isNonPe ? null : computeRowPe(x),
        tier_rank: Object.hasOwn(VALUATION_TIER_RANK, x.tier) ? VALUATION_TIER_RANK[x.tier] : (x.tier_rank === 99 ? null : (x.tier_rank ?? null)),
        _isPs: isPs,
        _isPb: isPb,
        _isNonPe: isNonPe,
        _upsidePct: upsidePct,
        _fairRange: formatRowFairRange(x),
        _multipleLabel: formatRowMultiple(x),
        _ttmDelta: computeTtmVsForwardDeltaPct(x),
        _markerPos: markerPos,
        _flagSummary: flags.map((f) => f.label).join("；"),
        _searchHaystack: [x.stock_id, x.name, x.industry, x.precise_group, ...hotTags].join(" ").toLowerCase(),
      };
    });
    pruneUnknownCompareIds();
    resetDisplayLimit();
  } catch (e) {
    if (!unmounted) error.value = e.message || "載入估值列表失敗";
  } finally {
    if (!unmounted) listLoading.value = false;
  }
}

async function refreshAllValuations() {
  await Promise.all([
    loadValuations(true),
    loadDetailIndex(true),
    loadReviewQueue(true),
    loadWatchlist(true),
    isStaticApiMode ? fetchStaticManifest({ force: true }).then((m) => { if (!unmounted) staticManifest.value = m; }) : Promise.resolve(),
  ]);
  const activeSid = String(selectedStockId.value || searchId.value || "").trim();
  if (activeSid) await loadStock({ stock_id: activeSid, force: true });
}

function submitValuationSearch() {
  if (searchId.value.trim()) {
    loadStock(false);
    return;
  }
  if (valuationSearch.value?.submit() === false) {
    error.value = "請輸入完整代號或名稱，或從搜尋結果選擇股票。";
  }
}

async function loadStock(forceOrItem = false) {
  const isObj = Boolean(forceOrItem && typeof forceOrItem === "object");
  const force = forceOrItem === true || (isObj && forceOrItem.force === true);
  const sid = String(
    isObj && forceOrItem.stock_id ? forceOrItem.stock_id : searchId.value,
  ).trim();
  if (!sid) return;
  if (searchId.value !== sid) searchId.value = sid;
  selectedStockId.value = sid;

  const token = ++detailFetchToken;
  detailLoading.value = true;
  error.value = "";

  const row = allItems.value.find((x) => String(x.stock_id) === sid) || null;
  const indexEntry = detailIndex.value[sid] || null;
  const seeded = row ? buildDetailFromRow(row, indexEntry) : null;
  if (seeded) {
    detail.value = seeded;
    activeScenarioId.value = "base";
  }

  // Dual-mode contract: static mode reads /api/stocks/{sid}/analysis (.valuation); dynamic mode calls lightweight /api/valuation/{sid}
  const endpoint = isStaticApiMode
    ? `/api/stocks/${encodeURIComponent(sid)}/analysis`
    : `/api/valuation/${encodeURIComponent(sid)}`;

  try {
    if (force) invalidate(endpoint);
    const raw = await cachedFetch(endpoint, () => fetchJson(endpoint, { force }), { force });
    if (token !== detailFetchToken || unmounted) return;
    const payload = isStaticApiMode ? (raw?.valuation || {}) : (raw || {});
    const merged = mergeValuationDetail(seeded, payload, indexEntry);
    if (merged) {
      detail.value = merged;
      const validScenarios = Array.isArray(merged.scenario_valuations)
        ? merged.scenario_valuations.filter((x) => x && typeof x === "object" && x.id)
        : [];
      activeScenarioId.value = validScenarios.some((x) => x.id === "base")
        ? "base"
        : (validScenarios[0]?.id || "base");
    }
    syncStateToUrl();
  } catch (e) {
    if (token !== detailFetchToken || unmounted) return;
    if (!row) error.value = e.message || "載入估值卡失敗";
    else activeScenarioId.value = "base";
  } finally {
    if (token === detailFetchToken && !unmounted) detailLoading.value = false;
  }
}

function resetInspectorScroll() {
  nextTick(() => {
    if (inspectorHostRef.value) {
      inspectorHostRef.value.scrollTop = 0;
    }
  });
}

function openMobileDrawer() {
  if (!isCompactViewport.value) return;
  if (!mobileDrawerOpen.value && typeof window !== "undefined") {
    drawerSavedScrollY = window.scrollY;
  }
  mobileDrawerOpen.value = true;
}

function selectRow(row) {
  if (!row?.stock_id) return;
  const sid = String(row.stock_id);
  searchId.value = sid;
  selectedStockId.value = sid;
  const seeded = buildDetailFromRow(row, detailIndex.value[sid] || null);
  if (seeded) {
    detail.value = seeded;
    activeScenarioId.value = "base";
  }
  openMobileDrawer();
  resetInspectorScroll();
  syncStateToUrl();
  loadStock(false);
}

function focusStockById(stockId) {
  const sid = normalizeWatchlistStockId(stockId);
  if (!sid) return;
  const row = allItems.value.find((x) => String(x.stock_id) === sid);
  if (row) {
    selectRow(row);
  } else {
    searchId.value = sid;
    selectedStockId.value = sid;
    openMobileDrawer();
    resetInspectorScroll();
    syncStateToUrl();
    loadStock(false);
  }
}

function closeMobileDrawer() {
  const restoreY = drawerSavedScrollY;
  drawerSavedScrollY = null;
  mobileDrawerOpen.value = false;
  if (typeof window !== "undefined" && typeof restoreY === "number" && Number.isFinite(restoreY)) {
    nextTick(() => {
      window.scrollTo(0, restoreY);
    });
  }
}

function handleKeydown(event) {
  if (event.key === "Escape" && mobileDrawerOpen.value) {
    closeMobileDrawer();
  }
}

function handleViewportChange(event) {
  isCompactViewport.value = event.matches;
  if (!event.matches) {
    drawerSavedScrollY = null;
    mobileDrawerOpen.value = false;
  }
}

async function bootstrapFree() {
  bootstrapLoading.value = true;
  bootstrapStage.value = "啟動中";
  bootstrapPct.value = 0;
  message.value = "";
  error.value = "";
  try {
    const data = await fetchJson("/api/data/bootstrap-free", { method: "POST" });
    const jobId = data.job_id;
    for (let i = 0; i < 900 && !unmounted; i += 1) {
      await new Promise((res) => setTimeout(res, 2000));
      if (unmounted) return;
      const st = await fetchJson(`/api/jobs/${jobId}`);
      if (unmounted) return;
      bootstrapStage.value = st.message || "執行中";
      bootstrapPct.value = st.progress || 0;
      if (st.status === "completed") {
        message.value = "資料補齊完成";
        await Promise.all([loadValuations(true), loadDetailIndex(true), loadReviewQueue(true)]);
        const activeSid = String(selectedStockId.value || searchId.value || "").trim();
        if (activeSid) await loadStock({ stock_id: activeSid, force: true });
        break;
      }
      if (st.status === "failed") throw new Error(st.error || "初始化失敗");
    }
  } catch (e) {
    if (!unmounted) error.value = e.message || "初始化失敗";
  } finally {
    if (!unmounted) bootstrapLoading.value = false;
  }
}

async function rebuildAll() {
  rebuildLoading.value = true;
  message.value = "";
  error.value = "";
  try {
    const data = await fetchJson("/api/valuation/rebuild?background=true", { method: "POST" });
    const jobId = data.job_id;
    message.value = `背景重建中：${jobId}`;
    for (let i = 0; i < 180 && !unmounted; i += 1) {
      await new Promise((res) => setTimeout(res, 2000));
      if (unmounted) return;
      const st = await fetchJson(`/api/jobs/${jobId}`);
      if (unmounted) return;
      if (st.status === "completed") {
        message.value = "估值快照重建完成";
        await Promise.all([loadValuations(true), loadDetailIndex(true), loadReviewQueue(true)]);
        const activeSid = String(selectedStockId.value || searchId.value || "").trim();
        if (activeSid) await loadStock({ stock_id: activeSid, force: true });
        break;
      }
      if (st.status === "failed") throw new Error(st.error || "重建失敗");
    }
  } catch (e) {
    if (!unmounted) error.value = e.message || "重建失敗";
  } finally {
    if (!unmounted) rebuildLoading.value = false;
  }
}

onMounted(async () => {
  if (typeof window !== "undefined") {
    viewportMediaQuery = window.matchMedia("(max-width: 1120px)");
    isCompactViewport.value = viewportMediaQuery.matches;
    viewportMediaQuery.addEventListener("change", handleViewportChange);
    window.addEventListener("keydown", handleKeydown);
  }

  await Promise.all([
    loadValuations(false),
    loadDetailIndex(false),
    loadReviewQueue(false),
    loadWatchlist(false),
    isStaticApiMode
      ? fetchStaticManifest().then((m) => { if (!unmounted) staticManifest.value = m; })
      : Promise.resolve(),
  ]);
  if (unmounted) return;

  if (!initialParsedQuery.stockId) {
    const preferred = allItems.value.some((row) => String(row.stock_id) === selectedStockId.value)
      ? selectedStockId.value
      : (visibleItems.value[0]?.stock_id || allItems.value[0]?.stock_id || "");
    if (preferred) {
      searchId.value = String(preferred);
      selectedStockId.value = String(preferred);
    }
  }
  if (selectedStockId.value) await loadStock(false);
});

watch(tableSearch, (value) => {
  if (applyingRouteQuery) return;
  if (tableSearchTimer != null) window.clearTimeout(tableSearchTimer);
  tableSearchTimer = window.setTimeout(() => {
    debouncedTableSearch.value = value;
    tableSearchTimer = null;
  }, 150);
});

watch(
  [
    debouncedTableSearch,
    activePreset,
    activeTier,
    activeIndustry,
    activeGroup,
    activeGrade,
    activeStatus,
    activeForecastMethod,
    activeConfidence,
    peMin,
    peMax,
    upsideMin,
    upsideMax,
    sortKey,
    sortDir,
  ],
  resetDisplayLimit,
);

watch(
  [
    debouncedTableSearch,
    activePreset,
    activeTier,
    activeIndustry,
    activeGroup,
    activeGrade,
    activeStatus,
    activeForecastMethod,
    activeConfidence,
    peMin,
    peMax,
    upsideMin,
    upsideMax,
    sortKey,
    sortDir,
    columnMode,
    compareIds,
  ],
  syncStateToUrl,
  { deep: true },
);

watch(selectedStockId, resetInspectorScroll);

watch(
  () => route.query,
  (nextQuery) => {
    if (unmounted) return;
    const parsed = parseValuationRouteQuery(nextQuery);
    const incomingSig = buildValuationRouteQuery(parsed, nextQuery).signature;
    if (lastSyncedSignature !== null && incomingSig === lastSyncedSignature) return;
    lastSyncedSignature = incomingSig;
    const prevStock = selectedStockId.value;
    applyRouteQuery(nextQuery, { immediateSearch: true });
    pruneUnknownCompareIds();
    if (parsed.stockId && parsed.stockId !== prevStock) {
      loadStock(false);
    }
  },
);

onUnmounted(() => {
  unmounted = true;
  detailFetchToken += 1;
  if (tableSearchTimer != null) window.clearTimeout(tableSearchTimer);
  if (viewportMediaQuery) {
    viewportMediaQuery.removeEventListener("change", handleViewportChange);
  }
  if (typeof window !== "undefined") {
    window.removeEventListener("keydown", handleKeydown);
  }
});
</script>

<style scoped>
.valuation-page {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0.9rem;
  min-width: 0;
  max-width: 100%;
}

.valuation-page > * {
  min-width: 0;
  max-width: 100%;
}

.valuation-toolbar,
.freshness-strip,
.valuation-board,
.review-queue-disclosure {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 0.9rem 1.05rem;
  box-shadow: var(--shadow);
}

.valuation-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.9rem;
  flex-wrap: wrap;
}

.toolbar-title p {
  margin: 0.14rem 0 0;
  font-size: 0.83rem;
}

h2 {
  margin: 0;
  font-size: 1.24rem;
  letter-spacing: -0.01em;
}

h3 {
  margin: 0;
  font-size: 1.02rem;
}

.num { font-variant-numeric: tabular-nums; }
.positive { color: var(--positive); }
.negative { color: var(--negative); }

.quick-search {
  display: flex;
  gap: 0.45rem;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  min-width: 0;
}

.valuation-page button {
  border-radius: 8px;
  padding: 0.44rem 0.76rem;
}

.valuation-page button.compact {
  padding: 0.34rem 0.62rem;
  font-size: 0.79rem;
}

.freshness-strip {
  padding: 0.62rem 0.9rem;
  display: grid;
  gap: 0.45rem;
}

.freshness-items {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem 1rem;
  font-size: 0.79rem;
  color: var(--muted);
}

.freshness-items b {
  color: var(--text);
  font-weight: 700;
}

.val-lag-banner {
  margin: 0;
  padding: 0.45rem 0.68rem;
  border-radius: 6px;
  background: var(--warn-weak);
  border-left: 3px solid var(--warn);
  color: var(--warn);
  font-size: 0.8rem;
  font-weight: 600;
  line-height: 1.45;
}

.status-line { margin: 0; }
.progress-outer { height: 8px; background: var(--panel-2); border-radius: 4px; overflow: hidden; }
.progress-inner { height: 100%; background: var(--positive); transition: width 0.5s; }

.market-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0.65rem;
}

.kpi-tile {
  display: flex;
  flex-direction: column;
  text-align: left;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 0.72rem 0.85rem;
  box-shadow: var(--shadow);
}

.kpi-action {
  color: var(--text);
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s;
}

.kpi-action:hover { border-color: var(--accent); background: var(--accent-weak); }
.kpi-action.active { border-color: var(--accent); background: var(--accent-weak); box-shadow: inset 0 0 0 1px var(--accent); }
.kpi-tile span { display: block; color: var(--muted); font-size: 0.77rem; }
.kpi-tile strong { display: block; margin-top: 0.18rem; font-size: 1.26rem; line-height: 1.2; }
.kpi-tile strong small { font-size: 0.8rem; font-weight: 500; color: var(--muted); }
.kpi-sub { margin-top: 0.2rem; color: var(--muted); font-size: 0.73rem; }

/* Desktop split-pane: NEVER add overflow: hidden/auto here so position: sticky works! */
.valuation-workspace {
  display: grid;
  grid-template-columns: minmax(0, 1.32fr) minmax(380px, 460px);
  gap: 1rem;
  align-items: start;
  min-width: 0;
  max-width: 100%;
}

.valuation-board {
  min-width: 0;
  max-width: 100%;
}

.valuation-inspector-host {
  position: sticky;
  top: 4.25rem;
  max-height: calc(100vh - 5.25rem);
  overflow-y: auto;
  overflow-x: hidden;
  min-width: 0;
  max-width: 100%;
  align-self: start;
}

.board-head {
  display: flex;
  justify-content: space-between;
  gap: 0.75rem;
  align-items: center;
  flex-wrap: wrap;
  margin-bottom: 0.65rem;
}

.board-head p {
  margin: 0.16rem 0 0;
  font-size: 0.8rem;
}

.board-head-actions {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  flex-wrap: wrap;
}

.density-switch {
  display: inline-flex;
  border: 1px solid var(--border);
  border-radius: 7px;
  overflow: hidden;
  background: var(--panel);
}

.density-switch button {
  border: 0;
  border-radius: 0;
  background: transparent;
  color: var(--text-2);
  padding: 0.3rem 0.62rem;
  font-size: 0.78rem;
  font-weight: 700;
  cursor: pointer;
  box-shadow: none;
}

.density-switch button.active {
  background: var(--accent);
  color: #fff;
}

.preset-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 0.38rem;
  margin-bottom: 0.65rem;
}

.preset-chip {
  padding: 0.3rem 0.64rem !important;
  border-radius: 999px !important;
  border: 1px solid var(--border);
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.78rem;
  font-weight: 700;
  cursor: pointer;
  box-shadow: none;
}

.preset-chip:hover {
  border-color: var(--accent);
  color: var(--accent);
}

.preset-chip.active {
  background: var(--accent);
  border-color: var(--accent);
  color: #fff;
}

.preset-count {
  margin-left: 0.2rem;
  opacity: 0.85;
}

.filters-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 0.42rem;
  align-items: center;
  margin-bottom: 0.65rem;
}

.filters-grid > input[type="search"] {
  flex: 1 1 190px;
  min-width: 0;
  max-width: 100%;
}

.filters-grid > select {
  flex: 0 1 auto;
  min-width: 0;
  max-width: 100%;
  font-size: 0.8rem;
}

.range-pair {
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  min-width: 0;
  max-width: 100%;
}

.range-pair input {
  width: 78px;
  min-width: 0;
  font-size: 0.79rem;
  padding: 0.36rem 0.42rem;
}

.range-pair span {
  color: var(--muted);
  font-size: 0.78rem;
}

.tier-filter-row {
  display: flex;
  gap: 0.36rem;
  flex-wrap: wrap;
  align-items: center;
  margin-bottom: 0.7rem;
}

.tier-filter {
  padding: 0.28rem 0.6rem !important;
  background: var(--panel);
  color: var(--text-2);
  border: 1px solid var(--border);
  font-size: 0.78rem;
  font-weight: 700;
  box-shadow: none;
}

.tier-filter.active {
  outline: 2px solid var(--accent);
  outline-offset: 1px;
}

.table-wrap {
  overflow: auto;
  max-width: 100%;
  max-height: clamp(460px, 68vh, 760px);
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--card);
  -webkit-overflow-scrolling: touch;
}

.valuation-table {
  width: 100%;
  min-width: 760px;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 0.83rem;
}

.valuation-table.is-full {
  min-width: 1180px;
}

.valuation-table thead th {
  position: sticky;
  top: 0;
  z-index: 3;
  background: var(--panel);
  border-bottom: 1px solid var(--border-strong);
  white-space: nowrap;
  padding: 0.52rem 0.55rem;
}

.valuation-table tbody td {
  padding: 0.48rem 0.55rem;
  border-bottom: 1px solid var(--border);
  vertical-align: middle;
}

.valuation-table .col-sticky {
  position: sticky;
  left: 0;
  z-index: 2;
  min-width: 158px;
  max-width: 205px;
  background: var(--card);
  box-shadow: 1px 0 0 var(--border);
}

.valuation-table thead th.col-sticky {
  z-index: 5;
  background: var(--panel);
}

.valuation-table tbody tr {
  cursor: pointer;
}

.valuation-table tbody tr:hover td {
  background: var(--panel);
}

.valuation-table tbody tr:hover td.col-sticky {
  background: var(--panel);
}

.valuation-table tbody tr.is-selected td {
  background: var(--accent-weak);
}

.valuation-table tbody tr.is-selected td.col-sticky {
  background: color-mix(in srgb, var(--accent) 12%, var(--card));
}

.num-col { text-align: right; }
.num-col .th-sort { justify-content: flex-end; width: 100%; }
.strong-cell { font-weight: 700; color: var(--text); }

th { user-select: none; }

.th-sort {
  display: inline-flex;
  align-items: center;
  gap: 0.22rem;
  padding: 0;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
  box-shadow: none;
}

.th-sort i { font-style: normal; opacity: 0.55; font-size: 0.74rem; }
th[aria-sort="ascending"] .th-sort i,
th[aria-sort="descending"] .th-sort i { opacity: 1; color: var(--accent); }
.th-sort:hover { color: var(--accent); }

.stock-cell-top {
  display: flex;
  align-items: baseline;
  gap: 0.35rem;
  flex-wrap: wrap;
}

.stock-id {
  font-weight: 800;
  color: var(--text);
}

.stock-name-link {
  color: inherit;
  font-weight: 700;
  text-decoration: none;
}

.stock-name-link:hover {
  color: var(--accent);
  text-decoration: underline;
}

.stock-cell-sub {
  display: block;
  color: var(--muted);
  font-size: 0.72rem;
  margin-top: 0.08rem;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.row-actions {
  display: flex;
  gap: 0.26rem;
  margin-top: 0.26rem;
  flex-wrap: wrap;
}

.row-action-btn {
  padding: 0.1rem 0.38rem !important;
  border-radius: 5px !important;
  border: 1px solid var(--border);
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.69rem;
  font-weight: 700;
  line-height: 1.35;
  cursor: pointer;
  box-shadow: none;
}

.row-action-btn:hover {
  border-color: var(--accent);
  color: var(--accent);
}

.row-action-btn.active {
  background: var(--accent-weak);
  border-color: var(--accent);
  color: var(--accent);
}

.tier-cell {
  min-width: 90px;
}

.mini-tier-bar {
  position: relative;
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: 1px;
  height: 6px;
  margin-top: 0.26rem;
  border-radius: 3px;
  overflow: visible;
}

.mini-tier-bar span {
  display: block;
  height: 100%;
  border-radius: 1px;
  opacity: 0.85;
}

.mseg-0 { background: #1f8a4c; }
.mseg-1 { background: #55a95e; }
.mseg-2 { background: #798b3d; }
.mseg-3 { background: #b7791f; }
.mseg-4 { background: #b4535a; }
.mseg-5 { background: #8f3a78; }

.mini-tier-dot {
  position: absolute;
  top: 50%;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--text);
  border: 1.5px solid #fff;
  transform: translate(-50%, -50%);
  box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.22);
}

.cell-sub {
  display: block;
  margin-top: 0.1rem;
  color: var(--muted);
  font-size: 0.7rem;
  font-weight: 500;
  white-space: nowrap;
}

.cell-sub em {
  font-style: normal;
  font-weight: 700;
}

.tier-cell-top {
  display: inline-flex;
  align-items: center;
  gap: 0.28rem;
  flex-wrap: wrap;
}

.tier-pill,
.status-pill,
.ps-tag,
.pb-tag,
.flag-count-pill,
.flag-inline-pill {
  display: inline-flex;
  align-items: center;
  border-radius: 6px;
  padding: 0.16rem 0.46rem;
  font-weight: 700;
  font-size: 0.74rem;
  white-space: nowrap;
}

.ps-tag { color: var(--warn); background: var(--warn-weak); }
.pb-tag { color: var(--accent); background: var(--accent-weak); }
.flag-count-pill {
  margin-left: 0.25rem;
  color: var(--warn);
  background: var(--warn-weak);
  font-size: 0.69rem;
}
.flag-inline-pill {
  padding: 0.1rem 0.34rem;
  color: var(--warn);
  background: var(--warn-weak);
  font-size: 0.66rem;
}

.tier-special { color: #0b6e3b; background: rgba(31, 138, 76, 0.12); }
.tier-cheap { color: #2f7d32; background: rgba(85, 169, 94, 0.14); }
.tier-fair { color: #6f7729; background: rgba(121, 139, 61, 0.16); }
.tier-high { color: #9a5d00; background: rgba(183, 121, 31, 0.14); }
.tier-expensive { color: #a13d44; background: rgba(180, 83, 90, 0.14); }
.tier-crazy { color: #7a2f68; background: rgba(143, 58, 120, 0.14); }
.tier-unknown { color: var(--muted); background: var(--panel); }

.status-ok_own_pe, .status-ok_peer_pe, .status-ok_peer_ps, .status-ok_own_pb, .status-ok_peer_pb { color: var(--positive); background: var(--positive-weak); }
.status-insufficient_peers { color: var(--warn); background: var(--warn-weak); }
.status-no_eps, .status-no_shares, .status-no_price, .status-unknown { color: var(--muted); background: var(--panel); }

.load-more {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0.75rem;
  padding: 0.75rem;
  background: var(--card);
}

.empty { padding: 1rem; margin: 0; }

/* Review Queue Disclosure */
.review-queue-disclosure {
  padding: 0;
}

.review-queue-disclosure > summary {
  padding: 0.78rem 1rem;
  font-weight: 700;
  font-size: 0.92rem;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 0.5rem;
}

.review-count-pill {
  padding: 0.12rem 0.48rem;
  border-radius: 999px;
  background: var(--warn-weak);
  color: var(--warn);
  font-size: 0.74rem;
  font-weight: 700;
}

.review-queue-body {
  padding: 0 1rem 0.9rem;
  display: grid;
  gap: 0.6rem;
}

.review-queue-disclaimer {
  margin: 0;
  padding: 0.45rem 0.68rem;
  border-radius: 6px;
  background: var(--panel);
  border-left: 3px solid var(--warn);
  color: var(--text-2);
  font-size: 0.8rem;
}

.review-queue-empty {
  margin: 0;
  font-size: 0.82rem;
}

.review-queue-table-wrap {
  overflow-x: auto;
  max-width: 100%;
  border: 1px solid var(--border);
  border-radius: 8px;
}

.review-queue-table {
  width: 100%;
  min-width: 560px;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 0.8rem;
}

.review-queue-table th,
.review-queue-table td {
  padding: 0.48rem 0.6rem;
  border-bottom: 1px solid var(--border);
  text-align: left;
}

.review-queue-table thead th {
  background: var(--panel);
  border-bottom: 1px solid var(--border-strong);
}

.review-stock-btn {
  border: 1px solid var(--border);
  background: var(--panel);
  color: var(--accent);
  border-radius: 6px;
  padding: 0.14rem 0.45rem !important;
  font-size: 0.78rem;
  font-weight: 700;
  cursor: pointer;
  box-shadow: none;
}

.review-source-link {
  color: var(--accent);
  text-decoration: none;
  font-weight: 600;
}

.review-source-link:hover {
  text-decoration: underline;
}

.review-note {
  display: block;
  margin-top: 0.12rem;
  color: var(--muted);
  font-size: 0.73rem;
}

/* Tablet & Mobile (<= 1120px): inspector visible in flow by default (order: -1), opens as slide-over drawer on row click */
.valuation-drawer-backdrop {
  position: fixed;
  inset: 0;
  z-index: 125;
  background: rgba(15, 23, 42, 0.44);
  backdrop-filter: blur(2px);
}

@media (max-width: 1120px) {
  .valuation-toolbar {
    flex-direction: column;
    align-items: stretch;
  }

  .quick-search {
    justify-content: flex-start;
  }

  .market-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .valuation-workspace {
    grid-template-columns: minmax(0, 1fr);
  }

  .valuation-inspector-host {
    order: -1;
    position: static;
    max-height: none;
    overflow: visible;
  }

  .valuation-inspector-host.is-drawer-open {
    position: fixed;
    inset: 0 0 0 auto;
    z-index: 130;
    width: min(520px, 100vw);
    max-width: 100%;
    max-height: 100dvh;
    overflow-y: auto;
    overflow-x: hidden;
    background: var(--bg);
    padding: 0.65rem;
    box-shadow: var(--shadow-lg);
  }
}

@media (max-width: 640px) {
  .valuation-toolbar,
  .freshness-strip,
  .valuation-board {
    padding: 0.72rem 0.75rem;
  }

  .quick-search :deep(.stock-search) {
    flex: 1 1 100%;
    min-width: 0;
    width: 100%;
  }

  .filters-grid > input[type="search"],
  .filters-grid > select {
    flex: 1 1 100%;
    width: 100%;
  }

  .range-pair {
    flex: 1 1 100%;
    width: 100%;
  }

  .range-pair input {
    flex: 1 1 0;
    width: 100%;
  }

  .table-wrap {
    max-height: 60vh;
  }

  .valuation-table .col-sticky {
    min-width: 122px;
    max-width: 136px;
  }
}
</style>
