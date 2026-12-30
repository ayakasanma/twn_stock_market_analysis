<template>
  <div class="etf-flow-page">
    <header class="etf-page-head">
      <div>
        <h1>ETF 探索工作台</h1>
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
        @click="activeTab = tab.id"
        @keydown="onTabKeydown($event, index)"
      >
        <component :is="tab.icon" :size="16" aria-hidden="true" />
        {{ tab.label }}
      </button>
    </nav>

    <EtfExplorerWorkbench
      v-if="activeTab === 'decision'"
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
      :loading="loading"
      :error="error"
      :initial-compare-ids="compareIds"
      @compare-change="compareIds = $event"
      @open-compare="openCompare"
      @refresh="fetchAll(true)"
      @request-detail="showDiff"
      @select-etf="selectedDetailId = $event || ''"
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
      :top-holdings="topHoldings"
      :top-holdings-loading="topHoldingsLoading"
      :top-holdings-error="topHoldingsError"
      :diffs="diffCache"
      :comparison-ids="compareIds"
      :toolkit-loading="toolkitLoading"
      :toolkit-error="toolkitError"
      :stock-lookups="stockLookups"
      :stock-lookup-errors="stockLookupErrors"
      :loading-lookup-ids="loadingLookupIds"
      :loading-detail="loadingDetail"
      @lookup-stock="lookupStock"
      @retry-lookup="retryStockLookup"
      @retry-toolkit="fetchToolkit(true)"
      @retry-top-holdings="fetchTopHoldings(true)"
      @open-stock-lookup="activeTab = 'stock-lookup'"
      @ranking-change="updateRanking"
      @request-diff="showDiff"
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
            <button type="button" :disabled="loadingJob" @click="loadHoldings">{{ loadingJob ? jobMessage || "同步中…" : "同步最新 ETF 持股" }}</button>
            <button type="button" class="secondary" :disabled="loadingHistory" @click="ensureHistory">{{ loadingHistory ? "回補中…" : "回補持股歷史" }}</button>
          </div>
          <p v-if="jobError" class="error">{{ jobError }}</p>
        </section>
      </div>
    </details>
  </div>
</template>

<script setup>
import { computed, defineAsyncComponent, markRaw, onMounted, onUnmounted, reactive, ref, shallowRef, watch } from "vue";
import {
  CalendarDays,
  ChartNoAxesCombined,
  ChevronDown,
  GitCompareArrows,
  Info,
  LayoutDashboard,
  ListFilter,
  PiggyBank,
  SearchCheck,
} from "@lucide/vue";
import { cachedFetch, fetchJson, invalidatePrefix, isStaticApiMode } from "../stores/apiCache";
import EtfExplorerWorkbench from "../components/etf/EtfExplorerWorkbench.vue";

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

const activeTab = ref("decision");
const loading = ref(false);
const error = ref("");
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
const topHoldingsLoaded = ref(false);
const topHoldingsLoading = ref(false);
const topHoldingsError = ref("");
const toolkit = shallowRef({ performance: { items: [] }, similarity: { pairs: [] }, dividend_calendar: { items: [] }, retirement_calculator: { items: [] } });
const toolkitLoaded = ref(false);
const toolkitLoading = ref(false);
const toolkitError = ref("");
const status = shallowRef({ needs_load: false, can_compare: false });
const selectedDetailId = ref("");
const compareIds = ref([]);
const diffCache = reactive({});
const stockLookups = reactive({});
const stockLookupErrors = reactive({});
let rankingSeq = 0;
let unmounted = false;

const selectedDiff = computed(() => diffCache[selectedDetailId.value] || null);
const loadingDetail = computed(() => pendingDiffIds.size > 0);
const loadingLookupIds = computed(() => [...pendingStockLookupIds]);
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
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return "—";
  const parsed = Number(value);
  return Number.isFinite(parsed) ? `${parsed.toFixed(1)}%` : "—";
}
function fmtScore(value) {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return "—";
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return "—";
  return `${parsed > 0 ? "+" : ""}${parsed.toFixed(1)}`;
}
function clearReactiveMap(target) {
  for (const key of Object.keys(target)) delete target[key];
}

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
async function fetchRanking(force = false) {
  const seq = ++rankingSeq;
  const query = `?days=${rankDays.value}&only_active=${onlyActive.value}`;
  const data = await cachedFetch(`etf/flow-ranking${query}`, () => fetchJson(`/api/etf/flow-ranking${query}`, { force }), { force });
  if (seq === rankingSeq && !unmounted) ranking.value = data;
}
async function fetchTopHoldings(force = false) {
  if (topHoldingsLoaded.value && !force) return;
  topHoldingsLoading.value = true;
  topHoldingsError.value = "";
  try {
    const data = await cachedFetch("etf/top-holdings", () => fetchJson("/api/etf/top-holdings", { force }), { force });
    if (unmounted) return;
    topHoldings.value = data;
    topHoldingsLoaded.value = true;
  } catch (exception) {
    if (!unmounted) topHoldingsError.value = exception?.message || "ETF 重倉排行載入失敗";
  } finally {
    if (!unmounted) topHoldingsLoading.value = false;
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
  try {
    if (force) {
      invalidatePrefix("etf/");
      clearReactiveMap(diffCache);
      clearReactiveMap(stockLookups);
      clearReactiveMap(stockLookupErrors);
      toolkitLoaded.value = false;
      topHoldingsLoaded.value = false;
    }
    await Promise.all([
      fetchRecommendations(force),
      fetchOverview(force),
      fetchRanking(force),
      fetchDailyChanges(force),
    ]);
    await ensureActiveTabData(activeTab.value, force);
    if (force && selectedDetailId.value) {
      showDiff(selectedDetailId.value, true).catch(() => {});
    }
  } catch (exception) {
    if (!unmounted) error.value = exception?.message || "ETF 資料載入失敗";
  } finally {
    if (!unmounted) loading.value = false;
  }
}

async function showDiff(etfId, force = false) {
  const id = String(etfId || "").trim();
  if (!id || (!force && diffCache[id]) || pendingDiffIds.has(id)) return;
  pendingDiffIds.add(id);
  try {
    const data = await fetchJson(`/api/etf/${encodeURIComponent(id)}/diff`, { force });
    if (!unmounted) diffCache[id] = data;
  } catch (exception) {
    if (!unmounted) error.value = exception?.message || `${id} 持股明細載入失敗`;
  } finally {
    pendingDiffIds.delete(id);
  }
}

async function lookupStock(stockId, force = false) {
  const id = String(stockId || "").trim();
  if (!id || pendingStockLookupIds.has(id) || (stockLookups[id] && !force)) return;
  pendingStockLookupIds.add(id);
  delete stockLookupErrors[id];
  const analysisUrl = `/api/stocks/${encodeURIComponent(id)}/analysis`;
  try {
    const payload = await cachedFetch(
      analysisUrl,
      () => fetchJson(analysisUrl, { force }),
      { force },
    );
    if (!unmounted) stockLookups[id] = payload?.etf || { stock_id: id, holder_count: 0, items: [] };
  } catch (exception) {
    if (!unmounted) stockLookupErrors[id] = exception?.message || `${id} 股票反查失敗`;
  } finally {
    pendingStockLookupIds.delete(id);
  }
}
function retryStockLookup(stockId) {
  lookupStock(stockId, true);
}

function openCompare(ids) {
  compareIds.value = [...new Set((ids || []).map(String))];
  activeTab.value = "performance";
}
function onTabKeydown(event, index) {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  let nextIndex = index;
  if (event.key === "Home") nextIndex = 0;
  else if (event.key === "End") nextIndex = tabs.length - 1;
  else nextIndex = (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
  activeTab.value = tabs[nextIndex].id;
  window.requestAnimationFrame(() => document.getElementById(`etf-tab-${tabs[nextIndex].id}`)?.focus());
}
function updateRanking({ days, onlyActive: active }) {
  rankDays.value = Number(days) || 1;
  onlyActive.value = Boolean(active);
  fetchRanking(true).catch((exception) => {
    if (!unmounted) error.value = exception?.message || "持股調整排行載入失敗";
  });
}

async function ensureHistory() {
  loadingHistory.value = true;
  try {
    await fetchJson("/api/etf/ensure-history", { method: "POST" });
    if (unmounted) return;
    invalidatePrefix("etf/");
    await Promise.all([fetchStatus(), fetchAll(true)]);
  } catch (exception) {
    if (!unmounted) error.value = exception?.message || "持股歷史回補失敗";
  } finally {
    if (!unmounted) loadingHistory.value = false;
  }
}

async function loadHoldings() {
  loadingJob.value = true;
  jobError.value = "";
  jobMessage.value = "啟動中…";
  try {
    const { job_id: jobId } = await fetchJson("/api/etf/load-holdings", { method: "POST" });
    while (!unmounted) {
      await new Promise((resolve) => setTimeout(resolve, 2500));
      if (unmounted) return;
      const job = await fetchJson(`/api/jobs/${jobId}`);
      if (unmounted) return;
      jobMessage.value = job.message || "";
      if (job.status === "completed") {
        invalidatePrefix("etf/");
        await Promise.all([fetchStatus(), fetchAll(true)]);
        break;
      }
      if (job.status === "failed") {
        jobError.value = job.error || "同步失敗";
        break;
      }
    }
  } catch (exception) {
    if (!unmounted) jobError.value = exception?.message || "同步失敗";
  } finally {
    if (!unmounted) {
      loadingJob.value = false;
      jobMessage.value = "";
    }
  }
}

onMounted(async () => {
  await Promise.all([fetchStatus(), fetchAll(false)]);
});
onUnmounted(() => {
  unmounted = true;
});
watch(activeTab, (tab) => {
  ensureActiveTabData(tab).catch(() => {});
});
</script>

<style scoped>
.etf-flow-page { display: grid; gap: 0.9rem; }
.etf-page-head { display: flex; align-items: center; justify-content: space-between; gap: 1rem; }
.etf-page-head h1 { margin: 0; font-size: clamp(1.35rem, 2.4vw, 1.7rem); letter-spacing: -0.02em; }
.num { font-variant-numeric: tabular-nums; }
.etf-market-context { display: grid; min-width: 280px; gap: 0.25rem; padding: 0.65rem 0.95rem; border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--card); box-shadow: var(--shadow); }
.etf-market-context__top { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; }
.etf-market-context__main { display: flex; align-items: baseline; gap: 0.65rem; flex-wrap: wrap; }
.etf-market-context span, .etf-market-context small { color: var(--muted); font-size: 0.75rem; }
.etf-market-context strong { font-size: 1.02rem; }
.etf-market-context.bullish { border-left: 3px solid var(--positive); }
.etf-market-context.bearish { border-left: 3px solid var(--negative); }
.etf-market-context.neutral { border-left: 3px solid var(--accent); }
.etf-page-tabs { display: flex; overflow-x: auto; border-bottom: 1px solid var(--border); scrollbar-width: none; }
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
  .etf-market-context { min-width: 0; }
  .etf-operations__content { grid-template-columns: 1fr; }
}
@media (max-width: 540px) {
  .etf-flow-page { margin: -0.5rem; }
  .etf-page-head { padding: 0.5rem; }
  .etf-page-tabs { padding: 0 0.25rem; }
  .etf-page-tabs button { padding-inline: 0.65rem; }
}
</style>
