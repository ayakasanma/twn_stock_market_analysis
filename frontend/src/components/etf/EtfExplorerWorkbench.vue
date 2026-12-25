<template>
  <section class="etf-workbench" :aria-labelledby="showHeader ? 'etf-workbench-title' : undefined" :aria-label="showHeader ? undefined : title">
    <header v-if="showHeader" class="etf-workbench__header">
      <div>
        <p class="etf-workbench__eyebrow">ETF EXPLORER</p>
        <h1 id="etf-workbench-title">{{ title }}</h1>
        <p>用同一個畫面完成篩選、判讀與比較，詳細資料按需展開。</p>
      </div>
      <div class="etf-workbench__meta">
        <span><Database :size="15" aria-hidden="true" /> 資料日期：{{ dataDate }}</span>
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
        <Search :size="18" aria-hidden="true" />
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

      <div class="etf-segmented" aria-label="ETF 類型">
        <button v-for="option in typeOptions" :key="option.value" type="button" :aria-pressed="typeFilter === option.value" @click="typeFilter = option.value">
          {{ option.label }}
        </button>
      </div>
    </div>

    <div v-if="loading && !items.length" class="etf-workbench__state" role="status">
      <LoaderCircle :size="28" class="is-spinning" aria-hidden="true" />
      <strong>正在整理 ETF 決策資料</strong>
      <span>載入完成後會自動顯示盤面排序。</span>
    </div>

    <div v-else-if="!filteredItems.length" class="etf-workbench__state">
      <SearchX :size="30" aria-hidden="true" />
      <strong>沒有符合條件的 ETF</strong>
      <span>換一個主題或清除搜尋條件再試一次。</span>
      <button type="button" @click="resetFilters">清除篩選</button>
    </div>

    <div v-else class="etf-workbench__body">
      <section class="etf-list-panel" aria-label="ETF 排序清單">
        <div v-if="viewMode === 'list'" class="etf-list-head" aria-hidden="true">
          <span>#</span><span>ETF / 主題</span><span>適配</span><span>成分股動能</span><span>風險</span>
        </div>

        <div :class="viewMode === 'grid' ? 'etf-grid' : 'etf-list'">
          <button
            v-for="item in pagedItems"
            :key="item.etfId"
            type="button"
            class="etf-result"
            :class="[{ 'is-selected': item.etfId === selectedId }, `etf-result--${viewMode}`]"
            :aria-pressed="item.etfId === selectedId"
            @click="selectItem(item.etfId)"
          >
            <span class="etf-result__rank">{{ item.rank }}</span>
            <span class="etf-result__identity">
              <span><strong>{{ item.etfId }}</strong><Star v-if="compareIds.includes(item.etfId)" :size="14" fill="currentColor" aria-label="已加入比較" /></span>
              <b>{{ item.name }}</b>
              <small>{{ item.theme }} · {{ item.isActive ? "主動式" : "被動式" }}</small>
            </span>
            <span class="etf-result__score">
              <strong>{{ item.score ?? "—" }}</strong>
              <progress :value="item.score ?? 0" max="100" :aria-label="`${item.etfId} 匹配分 ${item.score ?? '無資料'}`"></progress>
            </span>
            <span class="etf-result__momentum" :class="`is-${metricTone(item.momentum20d)}`">
              <component :is="trendIcon(item.momentum20d)" :size="16" aria-hidden="true" />
              {{ formatSignedPercent(item.momentum20d) }}
            </span>
            <span class="etf-result__risk" :class="riskTone(item)">
              <TriangleAlert v-if="item.riskFlags.length" :size="15" aria-hidden="true" />
              <CircleCheck v-else :size="15" aria-hidden="true" />
              {{ riskLabel(item) }}
            </span>
          </button>
        </div>

        <footer class="etf-list-footer">
          <span>顯示 {{ pageStart }}–{{ pageEnd }} / {{ filteredItems.length }} 檔</span>
          <div class="etf-pagination">
            <button type="button" :disabled="page === 1" aria-label="上一頁" @click="page -= 1"><ChevronLeft :size="16" /></button>
            <span>第 {{ page }} / {{ totalPages }} 頁</span>
            <button type="button" :disabled="page === totalPages" aria-label="下一頁" @click="page += 1"><ChevronRight :size="16" /></button>
          </div>
        </footer>
      </section>

      <aside class="etf-detail-panel" aria-live="polite">
        <template v-if="selectedItem">
          <header class="etf-detail-head">
            <div>
              <span class="etf-detail-head__code">{{ selectedItem.etfId }}</span>
              <h2>{{ selectedItem.name }}</h2>
              <span class="etf-badge">{{ selectedItem.theme }}</span>
            </div>
            <div class="etf-detail-head__actions">
              <button type="button" class="etf-compare-button" :class="{ 'is-added': compareIds.includes(selectedItem.etfId) }" @click="toggleCompare(selectedItem.etfId)">
                <component :is="compareIds.includes(selectedItem.etfId) ? Check : Plus" :size="17" aria-hidden="true" />
                {{ compareIds.includes(selectedItem.etfId) ? "已加入比較" : "加入比較" }}
              </button>
              <button type="button" class="etf-icon-button" aria-label="關閉詳細資料" @click="clearSelection"><X :size="18" /></button>
            </div>
          </header>

          <div class="etf-detail-summary">
            <section class="etf-score-card">
              <span>盤面適配度</span>
              <strong>{{ selectedItem.score ?? "—" }}<small>/100</small></strong>
              <progress v-if="selectedItem.score != null" :value="selectedItem.score" max="100"></progress>
              <b>{{ selectedItem.action }}</b>
            </section>
            <section class="etf-verdict-card">
              <h3>目前盤面判讀</h3>
              <p>{{ verdictText(selectedItem) }}</p>
              <dl>
                <div><dt>主題</dt><dd>{{ selectedItem.theme }}</dd></div>
                <div><dt>類型</dt><dd>{{ selectedItem.isActive ? "主動式 ETF" : "被動式 ETF" }}</dd></div>
                <div><dt>資料日</dt><dd>{{ selectedItem.asOf || "—" }}</dd></div>
                <div><dt>持股數</dt><dd>{{ selectedItem.holdingsCount ?? "—" }}</dd></div>
                <div><dt>信心</dt><dd>{{ confidenceLabel(selectedItem.confidence) }}</dd></div>
              </dl>
            </section>
          </div>

          <div class="etf-detail-grid">
            <section class="etf-factor-card">
              <h3>盤面適配因子</h3>
              <dl>
                <div>
                  <dt>偏多權重</dt><dd>{{ formatPercent(selectedItem.bullishWeight) }}</dd>
                  <progress v-if="selectedItem.bullishWeight != null" :value="selectedItem.bullishWeight" max="100"></progress>
                </div>
                <div>
                  <dt>成分股 20 日動能</dt><dd :class="`is-${metricTone(selectedItem.momentum20d)}`">{{ formatSignedPercent(selectedItem.momentum20d) }}</dd>
                  <progress v-if="selectedItem.momentum20d != null" :value="momentumProgress(selectedItem.momentum20d)" max="100"></progress>
                </div>
                <div>
                  <dt>策略覆蓋</dt><dd>{{ formatPercent(selectedItem.strategyCoverage) }}</dd>
                  <progress v-if="selectedItem.strategyCoverage != null" :value="selectedItem.strategyCoverage" max="100"></progress>
                </div>
                <div>
                  <dt>分散度</dt><dd>{{ diversificationScore(selectedItem.concentration) }}</dd>
                  <progress v-if="selectedItem.concentration != null" :value="diversificationScore(selectedItem.concentration, true)" max="100"></progress>
                </div>
              </dl>
            </section>

            <section class="etf-holdings-card">
              <h3>前五大持股 <span>占比</span></h3>
              <ol v-if="selectedItem.topHoldings.length">
                <li v-for="holding in selectedItem.topHoldings.slice(0, 5)" :key="holding.stock_id">
                  <span>{{ holding.stock_name || holding.stock_id }} <small>{{ holding.stock_id }}</small></span>
                  <progress v-if="holding.weight_pct != null && holding.weight_pct !== ''" :value="Number(holding.weight_pct)" max="100"></progress>
                  <b>{{ formatPercent(holding.weight_pct, 2) }}</b>
                </li>
              </ol>
              <p v-else class="etf-empty-copy">目前沒有可顯示的持股占比。</p>
            </section>

            <section class="etf-insight-card etf-insight-card--positive">
              <h3><CircleCheck :size="17" aria-hidden="true" /> 投資亮點</h3>
              <ul v-if="selectedItem.reasons.length">
                <li v-for="reason in selectedItem.reasons.slice(0, 3)" :key="reason">{{ reason }}</li>
              </ul>
              <p v-else>資料仍在補齊，先以匹配分與持股結構交叉判讀。</p>
            </section>

            <section class="etf-insight-card etf-insight-card--risk">
              <h3><TriangleAlert :size="17" aria-hidden="true" /> 風險關注</h3>
              <ul v-if="selectedItem.riskFlags.length">
                <li v-for="risk in selectedItem.riskFlags.slice(0, 3)" :key="risk">{{ risk }}</li>
              </ul>
              <p v-else>目前未偵測到顯著資料或集中度警示。</p>
            </section>
          </div>

          <details class="etf-disclosure">
            <summary><span><TableProperties :size="17" aria-hidden="true" /> 每日持股明細</span><small>{{ selectedHoldingRows.length }} 筆</small></summary>
            <div v-if="selectedHoldingRows.length" class="etf-disclosure__table-wrap">
              <table>
                <thead><tr><th>代碼</th><th>名稱</th><th>狀態</th><th>持股變化</th><th>目前權重</th></tr></thead>
                <tbody>
                  <tr v-for="row in visibleHoldingRows" :key="row.stock_id">
                    <td>{{ row.stock_id }}</td><td>{{ row.stock_name }}</td><td>{{ holdingStatus(row.status) }}</td>
                    <td :class="`is-${metricTone(row.change_shares)}`">{{ formatShares(row.change_shares) }}</td>
                    <td>{{ formatPercent(row.cur_weight_pct, 2) }}</td>
                  </tr>
                </tbody>
              </table>
              <button v-if="selectedHoldingRows.length > holdingRowLimit" type="button" class="etf-text-button" @click="showAllHoldings = !showAllHoldings">
                {{ showAllHoldings ? "收合明細" : `顯示全部 ${selectedHoldingRows.length} 筆` }}
              </button>
            </div>
            <p v-else class="etf-empty-copy">選取 ETF 後，持股異動資料會顯示在這裡。</p>
          </details>

          <details class="etf-disclosure">
            <summary><span><ArrowLeftRight :size="17" aria-hidden="true" /> 跨 ETF 持股調整</span><small>{{ rankingWindow }}</small></summary>
            <div class="etf-flow-pairs">
              <section><h4>調整增加</h4><p v-for="row in ranking?.buys?.slice(0, 5) || []" :key="`buy-${row.stock_id}`"><span>{{ row.stock_name }} {{ row.stock_id }}</span><b class="is-positive">{{ formatCompactValue(row.total_value) }}</b></p></section>
              <section><h4>調整減少</h4><p v-for="row in ranking?.sells?.slice(0, 5) || []" :key="`sell-${row.stock_id}`"><span>{{ row.stock_name }} {{ row.stock_id }}</span><b class="is-negative">{{ formatCompactValue(row.total_value) }}</b></p></section>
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
      v-if="compareItems.length"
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
  Check,
  ChevronLeft,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  Database,
  LayoutGrid,
  List,
  LoaderCircle,
  Minus,
  PanelRightOpen,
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
import {
  filterEtfWorkbenchItems,
  formatCompactValue,
  formatPercent,
  formatSignedPercent,
  metricTone,
  normalizeEtfWorkbenchItems,
  sortEtfWorkbenchItems,
} from "./etfWorkbenchModel";

const props = defineProps({
  title: { type: String, default: "ETF 探索工作台" },
  showHeader: { type: Boolean, default: true },
  recommendations: { type: Object, default: () => ({ items: [], market_context: {} }) },
  overview: { type: Array, default: () => [] },
  dailyChanges: { type: Object, default: () => ({ items: [] }) },
  ranking: { type: Object, default: () => ({ buys: [], sells: [] }) },
  diff: { type: Object, default: null },
  loading: { type: Boolean, default: false },
  error: { type: String, default: "" },
  initialSelectedId: { type: String, default: "" },
  initialCompareIds: { type: Array, default: () => [] },
  pageSize: { type: Number, default: 5 },
  maxCompare: { type: Number, default: 5 },
  rankingDays: { type: Number, default: 1 },
});

const emit = defineEmits([
  "compare-change",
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
const searchInput = ref(null);
const holdingRowLimit = 8;
let queryDebounceTimer = null;

const typeOptions = [
  { label: "全部", value: "all" },
  { label: "主動", value: "active" },
  { label: "被動", value: "passive" },
];

const items = computed(() => normalizeEtfWorkbenchItems(props.recommendations?.items || [], props.overview));
const themes = computed(() => [...new Set(items.value.map((item) => item.theme).filter(Boolean))].sort((a, b) => a.localeCompare(b, "zh-Hant")));
const actions = computed(() => [...new Set(items.value.map((item) => item.action).filter(Boolean))]);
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
const compareItems = computed(() => compareIds.value.map((id) => items.value.find((item) => item.etfId === id)).filter(Boolean));
const dataDate = computed(() => props.recommendations?.as_of || props.recommendations?.holdings_latest_date || "—");
const selectedHoldingRows = computed(() => {
  if (props.diff?.etf_id === selectedId.value && Array.isArray(props.diff.items)) return props.diff.items;
  return (props.dailyChanges?.items || []).filter((row) => String(row.etf_id) === selectedId.value);
});
const visibleHoldingRows = computed(() => showAllHoldings.value ? selectedHoldingRows.value : selectedHoldingRows.value.slice(0, holdingRowLimit));
const rankingWindow = computed(() => props.rankingDays === 1 ? "當日" : `${props.rankingDays} 日`);

watch(query, (value) => {
  if (queryDebounceTimer != null) window.clearTimeout(queryDebounceTimer);
  queryDebounceTimer = window.setTimeout(() => {
    debouncedQuery.value = value;
    queryDebounceTimer = null;
  }, 150);
});

watch([debouncedQuery, themeFilter, typeFilter, actionFilter, sortKey, viewMode], () => { page.value = 1; });
watch(totalPages, (value) => { if (page.value > value) page.value = value; });
watch(items, (value) => {
  if (!selectedId.value && value.length) selectItem(value[0].etfId);
  compareIds.value = compareIds.value.filter((id) => value.some((item) => item.etfId === id));
}, { immediate: true });
watch(filteredItems, (value) => {
  if (value.length && !value.some((item) => item.etfId === selectedId.value)) selectItem(value[0].etfId);
});
watch(() => props.initialSelectedId, (value) => { if (value) selectItem(String(value)); });
watch(() => props.initialCompareIds, (value) => {
  compareIds.value = [...new Set((value || []).map(String))].slice(0, props.maxCompare);
}, { deep: true });

onUnmounted(() => {
  if (queryDebounceTimer != null) window.clearTimeout(queryDebounceTimer);
});

function selectItem(id) {
  selectedId.value = String(id);
  showAllHoldings.value = false;
  emit("select-etf", selectedId.value);
  emit("request-detail", selectedId.value);
}

function clearSelection() {
  selectedId.value = "";
  emit("select-etf", null);
}

function toggleCompare(id) {
  const target = String(id);
  if (compareIds.value.includes(target)) {
    compareIds.value = compareIds.value.filter((item) => item !== target);
  } else if (compareIds.value.length < props.maxCompare) {
    compareIds.value = [...compareIds.value, target];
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
  if (item.riskFlags.length >= 2 || item.concentration > 80) return "is-high";
  if (item.riskFlags.length) return "is-medium";
  return "is-low";
}

function confidenceLabel(value) {
  return { high: "高", medium: "中", low: "低" }[value] || "待補";
}

function verdictText(item) {
  if (item.reasons.length) return `${item.action}：${item.reasons.slice(0, 2).join("，")}。`;
  return "資料仍在整理，先觀察盤面匹配、動能與集中度，再決定是否加入比較。";
}

function momentumProgress(value) {
  if (value === null || value === undefined || value === "") return 0;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.max(0, Math.min(100, 50 + parsed * 4)) : 0;
}

function diversificationScore(value, numeric = false) {
  if (value === null || value === undefined || value === "") return numeric ? 0 : "—";
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return numeric ? 0 : "—";
  const score = Math.max(0, Math.min(100, 100 - Math.max(0, parsed - 45) * 1.5));
  return numeric ? score : `${Math.round(score)}`;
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

function formatShares(value) {
  if (value === null || value === undefined || value === "") return "—";
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return "—";
  const lots = parsed / 1_000;
  return `${lots > 0 ? "+" : ""}${lots.toLocaleString("zh-TW", { maximumFractionDigits: 1 })} 張`;
}
</script>

<style src="./etf-explorer-workbench.css" scoped></style>
