<template>
  <div class="etf-flow-page">
    <header class="etf-page-head">
      <div class="etf-page-head__title">
        <h1>ETF 探索工作台</h1>
        <button
          type="button"
          class="etf-refresh-btn"
          :disabled="isRefreshing"
          aria-label="重新整理 ETF 資料"
          :title="isStaticApiMode ? '重新讀取最新靜態快取（唯讀模式）' : '重新抓取最新 ETF 資料'"
          @click="refreshAll"
        >
          <RefreshCw :size="15" :class="{ 'is-spinning': isRefreshing }" aria-hidden="true" />
          <span>重新整理</span>
        </button>
      </div>
      <div class="etf-market-context" :class="marketContextTone">
        <div class="etf-market-context__top">
          <span>當下盤面</span>
          <small class="num">{{ contextDateLabel }}</small>
        </div>
        <div class="etf-market-context__main">
          <strong>{{ recommendations.market_context?.label || "資料整理中" }}</strong>
          <small class="num">分數 {{ fmtScore(recommendations.market_context?.score) }} · 偏多 {{ fmtPct(recommendations.market_context?.bullish_ratio_pct) }}</small>
        </div>
      </div>
    </header>

    <nav class="etf-page-tabs" aria-label="ETF 工具" role="tablist">
      <button
        v-for="(tab, index) in tabs"
        :key="tab.id"
        :id="`etf-tab-${tab.id}`"
        type="button"
        role="tab"
        :aria-selected="activeTab === tab.id"
        :aria-controls="`etf-panel-${tab.id}`"
        :tabindex="activeTab === tab.id ? 0 : -1"
        :class="{ active: activeTab === tab.id }"
        @click="selectTab(tab.id)"
        @keydown="onTabKeydown($event, index)"
      >
        <component :is="tab.icon" :size="16" aria-hidden="true" />
        {{ tab.label }}
      </button>
    </nav>

    <EtfExplorerWorkbench
      v-if="activeTab === 'decision'"
      ref="workbenchRef"
      id="etf-panel-decision"
      role="tabpanel"
      aria-labelledby="etf-tab-decision"
      :recommendations="recommendations"
      :overview="overview"
      :ranking="ranking"
      :ranking-days="rankDays"
      :daily-changes="dailyChanges"
      :diff="selectedDiff"
      :show-header="false"
      :show-compare-tray="false"
      :loading="loading"
      :loading-detail="loadingSelectedDetail"
      :error="workbenchError"
      :initial-selected-id="explicitEtfId"
      :initial-compare-ids="compareIds"
      :max-compare="maxCompare"
      @compare-change="onCompareChange"
      @jump-tool="jumpToTool"
      @open-compare="openCompare"
      @refresh="refreshAll"
      @request-detail="showDiff"
      @select-etf="onWorkbenchSelectEtf"
    />

    <EtfToolSuite
      v-else
      :id="`etf-panel-${activeTab}`"
      role="tabpanel"
      :aria-labelledby="`etf-tab-${activeTab}`"
      :mode="activeTab"
      :toolkit="toolkit"
      :recommendations="recommendations"
      :overview="overview"
      :ranking="ranking"
      :ranking-days="rankDays"
      :ranking-only-active="onlyActive"
      :ranking-error="rankingError"
      :top-holdings="topHoldings"
      :top-holdings-scope="topHoldingsScope"
      :top-holdings-fallback-active="topHoldingsFallbackActive"
      :top-holdings-loading="topHoldingsLoading"
      :top-holdings-error="topHoldingsError"
      :diffs="diffCache"
      :diff-errors="diffErrors"
      :comparison-ids="compareIds"
      :max-compare="maxCompare"
      :toolkit-loaded="toolkitLoaded"
      :toolkit-loading="toolkitLoading"
      :toolkit-error="toolkitError"
      :stock-lookups="stockLookups"
      :stock-lookup-errors="stockLookupErrors"
      :loading-lookup-ids="loadingLookupIds"
      :loading-detail="loadingDetail"
      :loading-diff-ids="loadingDiffIds"
      :initial-lookup-ids="lookupStockIds"
      :focus-request="focusRequest"
      @consume-focus="consumeFocusRequest"
      @lookup-ids-change="onLookupIdsChange"
      @lookup-stock="lookupStock"
      @open-etf="openDecisionEtf"
      @open-stock-lookup="selectTab('stock-lookup')"
      @ranking-change="updateRanking"
      @request-diff="requestSuiteDiff"
      @retry-lookup="retryStockLookup"
      @retry-ranking="fetchRanking(true)"
      @retry-toolkit="fetchToolkit(true)"
      @retry-top-holdings="fetchTopHoldings(true)"
      @toggle-compare="toggleCompare"
      @top-holdings-scope-change="updateTopHoldingsScope"
    />

    <EtfCompareTray
      v-if="compareItems.length"
      :items="compareItems"
      :max-items="maxCompare"
      :active-tab="activeTab"
      @add="onCompareTrayAdd"
      @clear="clearCompare"
      @open="openCompare(compareIds)"
      @remove="toggleCompare"
    />

    <details class="etf-operations">
      <summary><span><Info :size="16" /> 資料狀態與判讀說明</span><ChevronDown :size="16" /></summary>
      <div class="etf-operations__content">
        <section>
          <h2>資料狀態</h2>
          <p v-if="status.can_compare">持股可比較：{{ status.snapshot_days }} 個快照日，最新 {{ status.latest_date }}。</p>
          <p v-else-if="status.latest_date">目前僅 {{ status.snapshot_days }} 個快照日，持股增減待下一份揭露。</p>
          <p v-else>ETF 持股資料尚待同步。</p>
          <p>工作台資料日 {{ toolkit.as_of || recommendations.as_of || "—" }}；各 ETF 仍以各自揭露日為準。</p>
        </section>
        <section>
          <h2>判讀界線</h2>
          <p>{{ recommendations.methodology || "排名綜合盤面、成分股動能、分散度與資料新鮮度。" }}</p>
          <p>{{ recommendations.disclaimer || "排序反映盤面適配度，非投資建議或獲利保證。" }}</p>
          <p>持股增減為經理人配置調整，不代表申購／贖回；估算市值亦非官方 NAV／AUM。</p>
        </section>
        <section v-if="!isStaticApiMode" class="etf-manual-actions">
          <h2>本機維護</h2>
          <div>
            <button type="button" :disabled="loadingJob || loadingHistory" @click="loadHoldings">{{ loadingJob ? jobMessage || "同步中…" : "同步最新 ETF 持股" }}</button>
            <button type="button" class="secondary" :disabled="loadingHistory || loadingJob" @click="ensureHistory">{{ loadingHistory ? jobMessage || "回補中…" : "回補持股歷史" }}</button>
          </div>
          <p v-if="jobError" class="error">{{ jobError }}</p>
        </section>
      </div>
    </details>
  </div>
</template>

<script setup>
import { computed, defineAsyncComponent, markRaw, nextTick, onMounted, onUnmounted, reactive, ref, shallowRef, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import {
  CalendarDays,
  ChartNoAxesCombined,
  ChevronDown,
  GitCompareArrows,
  Info,
  LayoutDashboard,
  ListFilter,
  PiggyBank,
  RefreshCw,
  SearchCheck,
} from "@lucide/vue";
import { cachedFetch, fetchJson, invalidatePrefix, isStaticApiMode } from "../stores/apiCache";
import EtfCompareTray from "../components/etf/EtfCompareTray.vue";
import EtfExplorerWorkbench from "../components/etf/EtfExplorerWorkbench.vue";
import {
  buildEtfRouteQuery,
  formatPercent,
  formatSignedNumber,
  normalizeEtfWorkbenchItems,
  parseEtfRouteQuery,
} from "../components/etf/etfWorkbenchModel.js";

const EtfToolSuite = defineAsyncComponent(() => import("../components/etf/EtfToolSuite.vue"));

const tabs = [
  { id: "decision", label: "精選排序", icon: markRaw(ListFilter) },
  { id: "overview", label: "ETF 總覽", icon: markRaw(LayoutDashboard) },
  { id: "stock-lookup", label: "股票反查", icon: markRaw(SearchCheck) },
  { id: "dividends", label: "配息日曆", icon: markRaw(CalendarDays) },
  { id: "performance", label: "績效比較", icon: markRaw(ChartNoAxesCombined) },
  { id: "similarity", label: "持股相似度", icon: markRaw(GitCompareArrows) },
  { id: "retirement", label: "退休試算", icon: markRaw(PiggyBank) },
];
const TAB_IDS = tabs.map((tab) => tab.id);
const FOCUSABLE_TOOL_TABS = new Set(["performance", "dividends", "similarity", "retirement"]);
const maxCompare = 5;

const route = useRoute();
const router = useRouter();
const workbenchRef = ref(null);

const activeTab = ref("decision");
const loading = ref(false);
const error = ref("");
const decisionDiffError = ref("");
const rankingError = ref("");
const loadingJob = ref(false);
const loadingHistory = ref(false);
const pendingDiffIds = reactive(new Set());
const pendingStockLookupIds = reactive(new Set());
const jobMessage = ref("");
const jobError = ref("");
const overview = shallowRef([]);
const recommendations = shallowRef({ items: [], market_context: {} });
const ranking = shallowRef({ buys: [], sells: [] });
const rankDays = ref(1);
const onlyActive = ref(false);
const dailyChanges = shallowRef({ items: [] });
const topHoldings = shallowRef({ items: [] });
const topHoldingsScope = ref("all");
const topHoldingsLoaded = ref(false);
const topHoldingsLoadedScope = ref(null);
const topHoldingsFallbackActive = ref(false);
const topHoldingsLoading = ref(false);
const topHoldingsError = ref("");
const toolkit = shallowRef({ performance: { items: [] }, similarity: { pairs: [] }, dividend_calendar: { items: [] }, retirement_calculator: { items: [] } });
const toolkitLoaded = ref(false);
const toolkitLoading = ref(false);
const toolkitError = ref("");
const status = shallowRef({ needs_load: false, can_compare: false });
const selectedDetailId = ref("");
const explicitEtfId = ref("");
const focusRequest = ref(null);
const lookupStockIds = ref([]);
const compareIds = ref([]);
const diffCache = reactive({});
const diffErrors = reactive({});
const stockLookups = reactive({});
const stockLookupErrors = reactive({});
let rankingSeq = 0;
let topHoldingsSeq = 0;
let focusSeq = 0;
let routeApplyToken = 0;
let lastSyncedSignature = null;
let applyingRouteQuery = false;
let unmounted = false;

const normalizedWorkbenchItems = computed(() => normalizeEtfWorkbenchItems(
  recommendations.value?.items || [],
  overview.value,
  recommendations.value?.market_context || null,
));
const workbenchItemById = computed(() => new Map(
  normalizedWorkbenchItems.value.map((item) => [item.etfId, item]),
));
const compareItems = computed(() => compareIds.value.map((id) => (
  workbenchItemById.value.get(id) || {
    etfId: id,
    name: "載入中…",
    score: null,
    momentum20d: null,
    concentration: null,
  }
)));
const selectedDiff = computed(() => diffCache[selectedDetailId.value] || null);
const workbenchError = computed(() => error.value || decisionDiffError.value);
const loadingDetail = computed(() => pendingDiffIds.size > 0);
const loadingDiffIds = computed(() => [...pendingDiffIds]);
const loadingSelectedDetail = computed(() => Boolean(selectedDetailId.value && pendingDiffIds.has(selectedDetailId.value)));
const loadingLookupIds = computed(() => [...pendingStockLookupIds]);
const isRefreshing = computed(() => loading.value || toolkitLoading.value || topHoldingsLoading.value);
const marketContextTone = computed(() => {
  const raw = recommendations.value.market_context?.score;
  if (raw === null || raw === undefined || raw === "") return "neutral";
  const score = Number(raw);
  if (!Number.isFinite(score)) return "neutral";
  if (score >= 12) return "bullish";
  if (score <= -12) return "bearish";
  return "neutral";
});
const contextDateLabel = computed(() => {
  const asOf = recommendations.value.as_of || "";
  const holdings = recommendations.value.holdings_latest_date || "";
  if (asOf && holdings && asOf !== holdings) return `盤面 ${asOf} · 持股 ${holdings}`;
  return asOf || holdings ? `資料日 ${asOf || holdings}` : "—";
});

function fmtPct(value) {
  return formatPercent(value, 1);
}
function fmtScore(value) {
  return formatSignedNumber(value, 1);
}
function clearReactiveMap(target) {
  for (const key of Object.keys(target)) delete target[key];
}

function applyRouteQuery(query = route.query, { triggerLookups = true } = {}) {
  const token = ++routeApplyToken;
  applyingRouteQuery = true;
  try {
    const parsed = parseEtfRouteQuery(query, TAB_IDS, { maxCompare, maxLookupStocks: 3 });
    const prevTab = activeTab.value;
    const hadExplicitEtf = Boolean(explicitEtfId.value);
    activeTab.value = parsed.tab;
    explicitEtfId.value = parsed.etf;
    if (parsed.etf) {
      if (parsed.etf !== selectedDetailId.value) decisionDiffError.value = "";
      selectedDetailId.value = parsed.etf;
      if (parsed.tab === "decision" && workbenchItemById.value.has(parsed.etf)) {
        showDiff(parsed.etf).catch(() => {});
      }
      if (FOCUSABLE_TOOL_TABS.has(parsed.tab)) {
        focusRequest.value = { etfId: parsed.etf, tab: parsed.tab, seq: ++focusSeq };
      } else {
        focusRequest.value = null;
      }
    } else {
      const keepActiveDecisionDetail = prevTab === "decision"
        && parsed.tab === "decision"
        && Boolean(selectedDetailId.value)
        && workbenchItemById.value.has(selectedDetailId.value);
      if (hadExplicitEtf && !keepActiveDecisionDetail) {
        selectedDetailId.value = "";
        decisionDiffError.value = "";
      }
      focusRequest.value = null;
    }
    compareIds.value = parsed.compare;
    lookupStockIds.value = parsed.stocks;
    if (triggerLookups) {
      parsed.stocks.forEach((sid) => lookupStock(sid).catch(() => {}));
    }
  } finally {
    nextTick(() => {
      if (token === routeApplyToken) {
        applyingRouteQuery = false;
      }
    });
  }
}

function syncRouteQuery() {
  if (applyingRouteQuery || unmounted) return;
  const managedState = {
    tab: activeTab.value,
    etf: explicitEtfId.value,
    stocks: lookupStockIds.value,
    compare: compareIds.value,
  };
  const next = buildEtfRouteQuery(managedState, route.query);
  const current = buildEtfRouteQuery(parseEtfRouteQuery(route.query, TAB_IDS, { maxCompare, maxLookupStocks: 3 }), route.query);
  if (next.signature === current.signature && route.query.stock === undefined) return;
  lastSyncedSignature = next.signature;
  router.replace({ path: "/etf-flow", query: next.query })
    .catch(() => {})
    .finally(() => {
      nextTick(() => {
        if (lastSyncedSignature === next.signature) lastSyncedSignature = null;
      });
    });
}

// Hydrate initial tab/etf/stock/compare before first fetchAll()
applyRouteQuery(route.query, { triggerLookups: false });

async function fetchStatus(force = false) {
  try {
    const data = await fetchJson("/api/etf/status", { force });
    if (!unmounted) status.value = data;
  } catch {
    if (!unmounted) status.value = { needs_load: true, can_compare: false };
  }
}
async function fetchRecommendations(force = false) {
  const data = await cachedFetch("etf/recommendations", () => fetchJson("/api/etf/recommendations", { force }), { force });
  if (!unmounted) recommendations.value = data;
}
async function fetchOverview(force = false) {
  const data = await cachedFetch("etf/overview", () => fetchJson("/api/etf/overview", { force }), { force });
  if (!unmounted) overview.value = data.items || [];
}
async function fetchRanking(force = false, { propagateError = false } = {}) {
  const seq = ++rankingSeq;
  rankingError.value = "";
  const query = `?days=${rankDays.value}&only_active=${onlyActive.value}`;
  try {
    const data = await cachedFetch(`etf/flow-ranking${query}`, () => fetchJson(`/api/etf/flow-ranking${query}`, { force }), { force });
    if (seq === rankingSeq && !unmounted) {
      ranking.value = data;
      rankingError.value = "";
    }
  } catch (exception) {
    if (seq === rankingSeq && !unmounted) {
      rankingError.value = exception?.message || "持股調整排行載入失敗";
    }
    if (propagateError) throw exception;
  }
}
async function fetchTopHoldings(force = false, requestedScope = topHoldingsScope.value) {
  const scopeKey = requestedScope === "active" ? "active" : "all";
  if (
    !force
    && topHoldingsLoaded.value
    && (topHoldingsLoadedScope.value === scopeKey || (scopeKey === "all" && topHoldingsFallbackActive.value))
  ) {
    return;
  }

  const seq = ++topHoldingsSeq;
  topHoldingsLoading.value = true;
  topHoldingsError.value = "";
  const url = scopeKey === "active" ? "/api/etf/top-holdings" : "/api/etf/top-holdings?only_active=false";
  const cacheKey = scopeKey === "active" ? "etf/top-holdings" : "etf/top-holdings?only_active=false";

  try {
    const data = await cachedFetch(cacheKey, () => fetchJson(url, { force }), { force });
    if (unmounted || seq !== topHoldingsSeq) return;
    topHoldings.value = data;
    topHoldingsLoaded.value = true;
    topHoldingsLoadedScope.value = scopeKey;
    topHoldingsFallbackActive.value = false;
  } catch (primaryException) {
    if (unmounted || seq !== topHoldingsSeq) return;
    if (scopeKey === "all") {
      try {
        const fallbackData = await cachedFetch(
          "etf/top-holdings",
          () => fetchJson("/api/etf/top-holdings", { force }),
          { force },
        );
        if (unmounted || seq !== topHoldingsSeq) return;
        topHoldings.value = fallbackData;
        topHoldingsLoaded.value = true;
        topHoldingsLoadedScope.value = "active";
        topHoldingsFallbackActive.value = true;
        topHoldingsError.value = "";
        return;
      } catch {
        // Both scopes failed; fall through to report error.
      }
    }
    if (!unmounted && seq === topHoldingsSeq) {
      topHoldingsError.value = primaryException?.message || "ETF 重倉排行載入失敗";
    }
  } finally {
    if (!unmounted && seq === topHoldingsSeq) topHoldingsLoading.value = false;
  }
}
async function fetchDailyChanges(force = false) {
  const query = "?only_active=false";
  const data = await cachedFetch(`etf/daily-changes${query}`, () => fetchJson(`/api/etf/daily-changes${query}`, { force }), { force });
  if (!unmounted) dailyChanges.value = data;
}
async function fetchToolkit(force = false) {
  if (toolkitLoaded.value && !force) return;
  toolkitLoading.value = true;
  toolkitError.value = "";
  try {
    const data = await cachedFetch("etf/toolkit", () => fetchJson("/api/etf/toolkit", { force }), { force });
    if (unmounted) return;
    toolkit.value = data;
    toolkitLoaded.value = true;
  } catch (exception) {
    if (!unmounted) toolkitError.value = exception?.message || "ETF 工具資料載入失敗";
  } finally {
    if (!unmounted) toolkitLoading.value = false;
  }
}
async function ensureActiveTabData(tab = activeTab.value, force = false) {
  const tasks = [];
  if (["overview", "dividends", "performance", "similarity", "retirement"].includes(tab)) {
    tasks.push(fetchToolkit(force));
  }
  if (["overview", "stock-lookup"].includes(tab)) tasks.push(fetchTopHoldings(force));
  await Promise.allSettled(tasks);
}
async function fetchAll(force = false) {
  loading.value = true;
  error.value = "";
  decisionDiffError.value = "";
  rankingError.value = "";
  try {
    if (force) {
      invalidatePrefix("etf/");
      clearReactiveMap(diffCache);
      clearReactiveMap(diffErrors);
      clearReactiveMap(stockLookups);
      clearReactiveMap(stockLookupErrors);
      toolkitLoaded.value = false;
      topHoldingsLoaded.value = false;
      topHoldingsLoadedScope.value = null;
      topHoldingsFallbackActive.value = false;
    }
    await Promise.all([
      fetchRecommendations(force),
      fetchOverview(force),
      fetchRanking(force, { propagateError: true }),
      fetchDailyChanges(force),
    ]);
    await ensureActiveTabData(activeTab.value, force);
    if (
      activeTab.value === "decision"
      && selectedDetailId.value
      && workbenchItemById.value.has(selectedDetailId.value)
      && (force || !diffCache[selectedDetailId.value])
    ) {
      showDiff(selectedDetailId.value, force).catch(() => {});
    }
    if (force && lookupStockIds.value.length) {
      lookupStockIds.value.forEach((sid) => lookupStock(sid, true).catch(() => {}));
    }
  } catch (exception) {
    if (!unmounted) error.value = exception?.message || "ETF 資料載入失敗";
  } finally {
    if (!unmounted) loading.value = false;
  }
}

async function refreshAll() {
  await Promise.all([fetchStatus(true), fetchAll(true)]);
}

async function showDiff(etfId, force = false, { scope = "decision" } = {}) {
  const id = String(etfId || "").trim();
  if (!id) return;
  if (!force && diffCache[id]) {
    if (scope === "decision" && selectedDetailId.value === id) {
      decisionDiffError.value = "";
    }
    return;
  }
  if (pendingDiffIds.has(id)) return;
  pendingDiffIds.add(id);
  delete diffErrors[id];
  if (scope === "decision" && selectedDetailId.value === id) {
    decisionDiffError.value = "";
  }
  try {
    const data = await fetchJson(`/api/etf/${encodeURIComponent(id)}/diff`, { force });
    if (!unmounted) {
      diffCache[id] = data;
      delete diffErrors[id];
      if (scope === "decision" && selectedDetailId.value === id) {
        decisionDiffError.value = "";
      }
    }
  } catch (exception) {
    if (!unmounted) {
      const msg = exception?.message || `${id} 持股明細載入失敗`;
      diffErrors[id] = msg;
      if (scope === "decision" && activeTab.value === "decision" && selectedDetailId.value === id) {
        decisionDiffError.value = msg;
      }
    }
  } finally {
    pendingDiffIds.delete(id);
  }
}

function requestSuiteDiff(etfId, force = false) {
  showDiff(etfId, force, { scope: "suite" }).catch(() => {});
}

async function lookupStock(stockId, force = false) {
  const id = String(stockId || "").trim();
  if (!id || pendingStockLookupIds.has(id) || (stockLookups[id] && !force)) return;
  pendingStockLookupIds.add(id);
  delete stockLookupErrors[id];
  const analysisUrl = `/api/stocks/${encodeURIComponent(id)}/analysis`;
  try {
    let etfPayload = null;
    let stockName = "";
    try {
      const payload = await cachedFetch(
        analysisUrl,
        () => fetchJson(analysisUrl, { force }),
        { force },
      );
      etfPayload = payload?.etf || null;
      stockName = String(etfPayload?.stock_name || payload?.name || "").trim();
    } catch (analysisError) {
      if (!isStaticApiMode && analysisError?.status === 404) {
        const etfUrl = `/api/etf/stock/${encodeURIComponent(id)}`;
        etfPayload = await cachedFetch(
          `etf/stock/${id}`,
          () => fetchJson(etfUrl, { force }),
          { force },
        );
        stockName = String(etfPayload?.stock_name || "").trim();
      } else {
        throw analysisError;
      }
    }
    const normalizedEtf = etfPayload || {
      stock_id: id,
      holder_count: 0,
      items: [],
      exited_etf_count: 0,
      recent_exits: [],
      signal: "none",
      net_change_shares: 0,
    };
    if (!unmounted) {
      stockLookups[id] = {
        ...normalizedEtf,
        stock_id: normalizedEtf.stock_id || id,
        stock_name: stockName,
        name: stockName,
      };
    }
  } catch (exception) {
    if (!unmounted) stockLookupErrors[id] = exception?.message || `${id} 股票反查失敗`;
  } finally {
    pendingStockLookupIds.delete(id);
  }
}
function retryStockLookup(stockId) {
  lookupStock(stockId, true);
}

function updateTopHoldingsScope(nextScope) {
  const normalized = nextScope === "active" ? "active" : "all";
  topHoldingsScope.value = normalized;
  topHoldingsFallbackActive.value = false;
  fetchTopHoldings(false, normalized).catch(() => {});
}

function onWorkbenchSelectEtf(etfId, meta = {}) {
  const next = String(etfId || "").trim();
  decisionDiffError.value = "";
  selectedDetailId.value = next;
  if (meta?.explicit) {
    explicitEtfId.value = next;
  }
}

function selectTab(tabId) {
  if (!TAB_IDS.includes(tabId)) return;
  focusRequest.value = null;
  activeTab.value = tabId;
}

function consumeFocusRequest(seq) {
  if (focusRequest.value?.seq === seq) {
    focusRequest.value = null;
  }
}

function openDecisionEtf(etfId) {
  const id = String(etfId || "").trim();
  if (!id) return;
  decisionDiffError.value = "";
  focusRequest.value = null;
  activeTab.value = "decision";
  if (workbenchItemById.value.has(id)) {
    selectedDetailId.value = id;
    explicitEtfId.value = id;
    showDiff(id).catch(() => {});
  } else {
    explicitEtfId.value = "";
    if (!workbenchItemById.value.has(selectedDetailId.value)) {
      selectedDetailId.value = "";
    }
  }
}

function jumpToTool({ tab, etfId }) {
  const id = String(etfId || "").trim();
  if (!id || !TAB_IDS.includes(tab)) return;
  explicitEtfId.value = id;
  selectedDetailId.value = id;
  focusRequest.value = { etfId: id, tab, seq: ++focusSeq };
  activeTab.value = tab;
}

function onLookupIdsChange(ids) {
  lookupStockIds.value = [...new Set((ids || []).map((id) => String(id || "").trim()).filter(Boolean))].slice(0, 3);
}

function onCompareChange(ids) {
  compareIds.value = [...new Set((ids || []).map((id) => String(id || "").trim()).filter(Boolean))].slice(0, maxCompare);
}

function toggleCompare(etfId) {
  const id = String(etfId || "").trim();
  if (!id) return;
  if (compareIds.value.includes(id)) {
    compareIds.value = compareIds.value.filter((item) => item !== id);
  } else if (compareIds.value.length < maxCompare) {
    compareIds.value = [...compareIds.value, id];
  }
}

function clearCompare() {
  compareIds.value = [];
}

function onCompareTrayAdd() {
  selectTab("decision");
  nextTick(() => workbenchRef.value?.focusSearch());
}

function openCompare(ids) {
  focusRequest.value = null;
  explicitEtfId.value = "";
  compareIds.value = [...new Set((ids || []).map(String))].slice(0, maxCompare);
  activeTab.value = "performance";
}

function onTabKeydown(event, index) {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  let nextIndex = index;
  if (event.key === "Home") nextIndex = 0;
  else if (event.key === "End") nextIndex = tabs.length - 1;
  else nextIndex = (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
  selectTab(tabs[nextIndex].id);
  window.requestAnimationFrame(() => document.getElementById(`etf-tab-${tabs[nextIndex].id}`)?.focus());
}
function updateRanking({ days, onlyActive: active }) {
  rankDays.value = Number(days) || 1;
  onlyActive.value = Boolean(active);
  fetchRanking(true);
}

async function runEtfBackgroundJob(url, { busyRef, defaultError }) {
  busyRef.value = true;
  jobError.value = "";
  jobMessage.value = "啟動中…";
  try {
    const { job_id: jobId } = await fetchJson(url, { method: "POST" });
    if (!jobId) {
      throw new Error(defaultError);
    }
    while (!unmounted) {
      await new Promise((resolve) => setTimeout(resolve, 600));
      if (unmounted) return;
      const job = await fetchJson(`/api/jobs/${encodeURIComponent(jobId)}`);
      if (unmounted) return;
      jobMessage.value = job.message || "";
      if (job.status === "completed") {
        invalidatePrefix("etf/");
        await Promise.all([fetchStatus(true), fetchAll(true)]);
        break;
      }
      if (job.status === "failed") {
        jobError.value = job.error || defaultError;
        break;
      }
    }
  } catch (exception) {
    if (!unmounted) jobError.value = exception?.message || defaultError;
  } finally {
    if (!unmounted) {
      busyRef.value = false;
      jobMessage.value = "";
    }
  }
}

async function ensureHistory() {
  await runEtfBackgroundJob("/api/etf/ensure-history-job", {
    busyRef: loadingHistory,
    defaultError: "持股歷史回補失敗",
  });
}

async function loadHoldings() {
  await runEtfBackgroundJob("/api/etf/load-holdings", {
    busyRef: loadingJob,
    defaultError: "同步失敗",
  });
}

onMounted(async () => {
  if (lookupStockIds.value.length) {
    lookupStockIds.value.forEach((sid) => lookupStock(sid).catch(() => {}));
  }
  await Promise.all([fetchStatus(), fetchAll(false)]);
});
onUnmounted(() => {
  unmounted = true;
});
watch(activeTab, (tab) => {
  ensureActiveTabData(tab).catch(() => {});
});
watch([normalizedWorkbenchItems, loading], ([items, isLoading]) => {
  if (isLoading || !items.length) return;
  const valid = new Set(items.map((item) => item.etfId));
  const pruned = compareIds.value.filter((id) => valid.has(id));
  if (pruned.length !== compareIds.value.length) {
    compareIds.value = pruned;
  }
}, { immediate: true });
watch(
  () => [route.query.tab, route.query.etf, route.query.stock, route.query.stock_id, route.query.compare],
  () => {
    const currentSig = buildEtfRouteQuery(
      parseEtfRouteQuery(route.query, TAB_IDS, { maxCompare, maxLookupStocks: 3 }),
      route.query,
    ).signature;
    if (lastSyncedSignature !== null && currentSig === lastSyncedSignature && route.query.stock === undefined) {
      lastSyncedSignature = null;
      return;
    }
    lastSyncedSignature = null;
    applyRouteQuery(route.query, { triggerLookups: true });
  },
);
watch([activeTab, explicitEtfId, compareIds, lookupStockIds], syncRouteQuery, { deep: true });
</script>

<style scoped>
.etf-flow-page { display: grid; grid-template-columns: minmax(0, 1fr); gap: 0.9rem; min-width: 0; }
.etf-flow-page > * { min-width: 0; max-width: 100%; }
.etf-page-head { display: flex; align-items: center; justify-content: space-between; gap: 0.85rem 1rem; }
.etf-page-head__title { display: flex; align-items: center; gap: 0.7rem; flex-wrap: wrap; min-width: 0; }
.etf-page-head h1 { margin: 0; font-size: clamp(1.35rem, 2.4vw, 1.7rem); letter-spacing: -0.02em; }
.etf-refresh-btn {
  display: inline-flex;
  min-height: 36px;
  align-items: center;
  gap: 0.36rem;
  padding: 0.34rem 0.72rem;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  color: var(--text-2);
  background: var(--card);
  box-shadow: none;
  font-size: 0.8rem;
  font-weight: 600;
}
.etf-refresh-btn:hover:not(:disabled) { color: var(--accent); border-color: var(--accent); background: var(--accent-weak); }
.etf-refresh-btn:disabled { opacity: 0.6; cursor: wait; }
.is-spinning { animation: etf-shell-spin 0.9s linear infinite; }
@keyframes etf-shell-spin { to { transform: rotate(360deg); } }
.num { font-variant-numeric: tabular-nums; }
.etf-market-context { display: grid; min-width: 280px; gap: 0.25rem; padding: 0.65rem 0.95rem; border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--card); box-shadow: var(--shadow); }
.etf-market-context__top { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; }
.etf-market-context__main { display: flex; align-items: baseline; gap: 0.65rem; flex-wrap: wrap; }
.etf-market-context span, .etf-market-context small { color: var(--muted); font-size: 0.75rem; }
.etf-market-context strong { font-size: 1.02rem; }
.etf-market-context.bullish { border-left: 3px solid var(--positive); }
.etf-market-context.bearish { border-left: 3px solid var(--negative); }
.etf-market-context.neutral { border-left: 3px solid var(--accent); }
.etf-page-tabs { display: flex; overflow-x: auto; max-width: 100%; border-bottom: 1px solid var(--border); scrollbar-width: none; }
.etf-page-tabs::-webkit-scrollbar { display: none; }
.etf-page-tabs button { display: inline-flex; min-height: 44px; align-items: center; gap: 0.4rem; padding: 0.5rem 0.85rem; border-radius: 0; color: var(--muted); background: transparent; box-shadow: none; white-space: nowrap; font-size: 0.88rem; }
.etf-page-tabs button:hover { color: var(--accent); background: var(--accent-weak); }
.etf-page-tabs button.active { position: relative; color: var(--accent); font-weight: 800; }
.etf-page-tabs button.active::after { content: ""; position: absolute; right: 0.65rem; bottom: -1px; left: 0.65rem; height: 3px; border-radius: 3px 3px 0 0; background: var(--accent); }
.etf-operations { border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--card); }
.etf-operations summary { display: flex; min-height: 42px; align-items: center; justify-content: space-between; padding: 0 0.9rem; cursor: pointer; list-style: none; color: var(--text-2); }
.etf-operations summary::-webkit-details-marker { display: none; }
.etf-operations summary span { display: inline-flex; align-items: center; gap: 0.4rem; font-size: 0.82rem; font-weight: 700; }
.etf-operations summary svg:last-child { transition: transform 0.18s ease; }
.etf-operations[open] summary svg:last-child { transform: rotate(180deg); }
.etf-operations__content { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 0.8rem; padding: 0.85rem; border-top: 1px solid var(--border); }
.etf-operations__content section { padding: 0.75rem; border-radius: 8px; background: var(--panel); }
.etf-operations__content h2 { margin: 0 0 0.35rem; font-size: 0.86rem; }
.etf-operations__content p { margin: 0.3rem 0; color: var(--text-2); font-size: 0.78rem; line-height: 1.55; }
.etf-manual-actions > div { display: flex; gap: 0.45rem; flex-wrap: wrap; }
.etf-manual-actions button { min-height: 36px; padding: 0.4rem 0.7rem; }
@media (max-width: 820px) {
  .etf-page-head { flex-direction: column; align-items: stretch; }
  .etf-page-head__title { justify-content: space-between; }
  .etf-market-context { min-width: 0; }
  .etf-operations__content { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 540px) {
  .etf-flow-page { margin: -0.5rem; }
  .etf-page-head { padding: 0.5rem; }
  .etf-page-tabs { padding: 0 0.25rem; }
  .etf-page-tabs button { padding-inline: 0.65rem; }
}
@media (prefers-reduced-motion: reduce) {
  .is-spinning { animation: none; }
}
</style>

