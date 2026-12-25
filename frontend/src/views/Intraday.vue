<template>
  <div class="intraday-page">
    <header class="intro card">
      <p class="eyebrow">MARKET SNAPSHOT</p>
      <h2>盤中速覽</h2>
      <p>先看櫃買中心公開的上櫃排行，再按股票代號查看延遲行情。這裡與本站盤後資料分開，不會改動 K 線或策略訊號。</p>
      <p class="source-note">資料來源：<a href="https://www.tpex.org.tw/openapi/" target="_blank" rel="noopener noreferrer">證券櫃檯買賣中心 OpenAPI</a>（<a href="https://data.gov.tw/license" target="_blank" rel="noopener noreferrer">政府資料開放授權</a>）。排行標示「盤中」，但官方資料集公告更新頻率為每日；請以顯示的資料日及來源更新時間判斷新舊，勿視為逐筆即時行情。</p>
    </header>

    <section class="card search-card" aria-labelledby="quote-heading">
      <div class="section-heading">
        <div>
          <p class="eyebrow">STOCK LOOKUP</p>
          <h3 id="quote-heading">個股看盤入口</h3>
        </div>
      </div>
      <div class="search-row">
        <StockSearch v-model="stockId" input-id="intraday-stock-search" placeholder="輸入四碼股票代號或名稱，例如 8358、2330" @submit="selectStock" />
        <router-link v-if="validStockId" :to="`/chart?stock_id=${encodeURIComponent(stockId)}&auto=1`" class="secondary-link">開啟本站盤後分析</router-link>
      </div>
      <p v-if="indexError" role="status" class="status-error">股票市場別索引暫時無法載入：{{ indexError }}。為避免對錯交易所，盤中元件暫不顯示。</p>
      <p v-else-if="!indexLoaded" role="status" class="muted">讀取上市／上櫃索引中…</p>
      <template v-else-if="validStockId && selectedMarket === 'tpex'">
        <p class="quote-label">{{ stockId }} · 上櫃延遲行情</p>
        <IntradayTpexQuote :stock-id="stockId" />
      </template>
      <div v-else-if="validStockId && selectedMarket === 'twse'" class="limited-quote">
        <strong>{{ stockId }} · 上市股票</strong>
        <p>證交所的免費盤中報價僅供在來源網站瀏覽；目前沒有可核准供本站公開轉播的免費個股 API。請在證交所原站搜尋本代號，或到 TradingView 原站查看，本站不會拿盤後收盤價冒充盤中報價。</p>
        <div class="external-links">
          <a href="https://mis.twse.com.tw/stock/index.jsp" target="_blank" rel="noopener noreferrer">證交所基本市況報導 ↗</a>
          <a :href="`https://www.tradingview.com/symbols/TWSE-${encodeURIComponent(stockId)}/`" target="_blank" rel="noopener noreferrer">TradingView 查看 {{ stockId }} ↗</a>
        </div>
      </div>
      <p v-else-if="validStockId" class="muted">查無可確認的上市／上櫃市場別；請從搜尋建議選擇股票。</p>
    </section>

    <section class="card board-card" aria-labelledby="board-heading">
      <div class="section-heading board-heading">
        <div>
          <p class="eyebrow">TPEx OPEN DATA</p>
          <h3 id="board-heading">上櫃盤中排行快照</h3>
          <p v-if="board" :class="['snapshot-label', snapshotTone]">資料日 {{ board.as_of }} · {{ snapshotText }}</p>
        </div>
        <button type="button" class="secondary" :disabled="loading" @click="refreshBoard(true)">{{ loading ? "讀取中…" : "重新查詢" }}</button>
      </div>
      <p v-if="board" class="board-meta">來源最後更新 {{ formatTaipeiTime(board.source_modified_at_latest || board.source_modified_at) }}；本站取得 {{ formatTaipeiTime(board.fetched_at) }}。取得時間不代表交易所發布時間。</p>
      <p v-if="boardNotice" role="status" class="muted">{{ boardNotice }}</p>
      <p v-if="boardError" role="alert" class="status-error">{{ boardError }}<span v-if="board">；下方保留上次取得的快照。</span></p>
      <p v-if="!board && loading" role="status" class="muted">正在讀取櫃買中心公開排行…</p>
      <div v-if="board" class="rank-grid">
        <section v-for="category in categories" :key="category.key" class="rank-card" :aria-label="category.title">
          <h4>{{ category.title }}</h4>
          <p>{{ category.caption }}</p>
          <ol>
            <li v-for="row in visibleRows(category.key)" :key="row.stock_id">
              <button type="button" @click="selectStock(row)"><span>{{ row.stock_id }} {{ row.name }}</span></button>
              <span :class="['rank-value', category.tone]">{{ rankValue(category.key, row) }}</span>
            </li>
          </ol>
          <button v-if="(board.rankings?.[category.key]?.length || 0) > 10" type="button" class="expand-button" @click="expanded[category.key] = !expanded[category.key]">
            {{ expanded[category.key] ? "收合" : `展開全部 ${board.rankings[category.key].length} 檔` }}
          </button>
        </section>
      </div>
      <p class="board-footnote">排行只涵蓋榜上的上櫃股票，沒有出現在榜上不代表停牌或沒有成交；榜單數字不能替代個股報價或本站盤後驗證資料。</p>
    </section>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, shallowRef, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import StockSearch from "../components/StockSearch.vue";
import IntradayTpexQuote from "../components/IntradayTpexQuote.vue";
import { cachedFetch, fetchJson } from "../stores/apiCache";
import { formatRankNumber, formatTaipeiTime, snapshotState, stockMarket } from "../utils/intradayBoard";

const MANUAL_COOLDOWN_MS = 60_000;
const AUTO_POLL_BASE_MS = 10 * 60_000;

const route = useRoute();
const router = useRouter();
const stockId = ref(/^\d{4}$/.test(String(route.query.stock_id || "")) ? String(route.query.stock_id) : "8358");
const items = shallowRef([]);
const indexLoaded = ref(false);
const indexError = ref("");
const board = shallowRef(null);
const boardError = ref("");
const boardNotice = ref("");
const loading = ref(false);
const now = ref(new Date());
const expanded = ref({ gainers: false, decliners: false, active: false });
const validStockId = computed(() => /^\d{4}$/.test(stockId.value));
const selectedMarket = computed(() => stockMarket(items.value, stockId.value));
const snapshotTone = computed(() => snapshotState(board.value?.as_of, now.value) === "session" ? "current" : "stale");
const snapshotText = computed(() => ({
  session: "今日排行，非逐筆即時", today: "今日快照，市場可能已收盤",
  historical: "歷史快照，並非今日盤中", unavailable: "日期未確認",
})[snapshotState(board.value?.as_of, now.value)]);
const categories = [
  { key: "gainers", title: "漲幅排行", caption: "上櫃公開資料 · 前 30 檔", tone: "up" },
  { key: "decliners", title: "跌幅排行", caption: "上櫃公開資料 · 前 30 檔", tone: "down" },
  { key: "active", title: "成交額排行", caption: "來源成交值；API 未標示單位", tone: "" },
];
let intervalId = null;
let requestController = null;
let lastFetchAt = 0;
let consecutiveFailures = 0;

function visibleRows(key) {
  const rows = board.value?.rankings?.[key] || [];
  return expanded.value[key] ? rows : rows.slice(0, 10);
}
function rankValue(key, row) {
  if (key === "active") return `成交值 ${formatRankNumber(row.trade_amount, 0)}`;
  return `${row.change_pct > 0 ? "+" : ""}${formatRankNumber(row.change_pct)}% · ${formatRankNumber(row.price)}`;
}
function selectStock(item) {
  const id = String(item?.stock_id || stockId.value);
  if (!/^\d{4}$/.test(id)) return;
  stockId.value = id;
  router.replace({ path: "/intraday", query: { stock_id: id } });
  window.scrollTo({ top: 0, behavior: "smooth" });
}
async function refreshBoard(manual = false) {
  if (loading.value) return;
  const elapsed = Date.now() - lastFetchAt;
  if (manual && board.value && lastFetchAt > 0 && elapsed < MANUAL_COOLDOWN_MS) {
    const waitSeconds = Math.ceil((MANUAL_COOLDOWN_MS - elapsed) / 1000);
    boardNotice.value = `剛取得最新快照；為節省免費額度，請 ${waitSeconds} 秒後再重新查詢。`;
    return;
  }
  requestController?.abort();
  requestController = new AbortController();
  loading.value = true;
  boardError.value = "";
  boardNotice.value = "";
  lastFetchAt = Date.now();
  try {
    // Use default HTTP cache so browsers honor the Worker's max-age=60 header
    // and avoid consuming Cloudflare Pages Function invocations on rapid visits.
    const response = await fetch("/intraday/tpex-board", { cache: "default", signal: requestController.signal });
    const contentType = response.headers.get("content-type") || "";
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    if (!contentType.includes("application/json")) {
      throw new Error("盤中排行端點回傳非 JSON（本機開發環境未啟用 Pages Function）");
    }
    const payload = await response.json();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(String(payload.as_of || "")) ||
        !["gainers", "decliners", "active"].every((key) => Array.isArray(payload.rankings?.[key]))) {
      throw new Error("來源資料格式異常");
    }
    board.value = payload;
    consecutiveFailures = 0;
    now.value = new Date();
  } catch (error) {
    if (error?.name !== "AbortError") {
      consecutiveFailures = Math.min(consecutiveFailures + 1, 3);
      boardError.value = `上櫃排行暫時無法更新：${error?.message || "未知錯誤"}`;
    }
  } finally {
    loading.value = false;
  }
}

watch(() => route.query.stock_id, (id) => {
  if (/^\d{4}$/.test(String(id || ""))) stockId.value = String(id);
});

onMounted(async () => {
  refreshBoard(false);
  try {
    const payload = await cachedFetch("/api/market/stock-index", () => fetchJson("/api/market/stock-index"));
    items.value = payload.items || [];
  } catch (error) {
    indexError.value = error?.message || "未知錯誤";
  } finally {
    indexLoaded.value = true;
  }
  intervalId = window.setInterval(() => {
    now.value = new Date();
    const backoffMs = AUTO_POLL_BASE_MS * (1 + consecutiveFailures);
    if (document.visibilityState === "visible" && Date.now() - lastFetchAt >= backoffMs) {
      refreshBoard(false);
    }
  }, 60_000);
});
onUnmounted(() => {
  if (intervalId != null) window.clearInterval(intervalId);
  requestController?.abort();
});
</script>

<style scoped>
.intraday-page { min-width: 0; display: grid; gap: 1rem; }
.card { min-width: 0; padding: 1.25rem; border: 1px solid var(--border); border-radius: var(--radius); background: var(--card); box-shadow: var(--shadow); }
.eyebrow { margin: 0; color: var(--accent); font-size: 0.68rem; font-weight: 800; letter-spacing: 0.1em; }
h2, h3, h4 { margin: 0.3rem 0; }
.intro p:not(.eyebrow), .board-footnote { max-width: 78ch; color: var(--text-2); font-size: 0.84rem; line-height: 1.55; }
.intro .source-note { color: var(--muted); font-size: 0.76rem; }
a { color: var(--accent); }
.section-heading { display: flex; justify-content: space-between; align-items: start; gap: 1rem; }
.search-row { display: flex; align-items: center; gap: 0.8rem; flex-wrap: wrap; margin: 0.8rem 0; }
.search-row :deep(.stock-search) { flex: 1 1 260px; max-width: 440px; }
.secondary-link, .external-links a { display: inline-block; padding: 0.55rem 0.75rem; border: 1px solid var(--border-strong); border-radius: 8px; text-decoration: none; font-size: 0.78rem; }
.quote-label { margin: 1rem 0 0.45rem; font-weight: 700; }
.limited-quote { padding: 0.85rem; border-radius: 10px; background: var(--panel); }
.limited-quote p { max-width: 75ch; color: var(--text-2); font-size: 0.82rem; line-height: 1.55; }
.external-links { display: flex; flex-wrap: wrap; gap: 0.5rem; }
.muted, .board-meta { color: var(--muted); font-size: 0.78rem; }
.snapshot-label { margin: 0.25rem 0; font-size: 0.78rem; font-weight: 700; }
.snapshot-label.current { color: var(--positive); }
.snapshot-label.stale { color: var(--warn); }
.board-heading button { flex: 0 0 auto; }
.status-error { color: var(--negative); font-size: 0.8rem; }
.rank-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.8rem; }
.rank-card { min-width: 0; border: 1px solid var(--border); border-radius: 12px; padding: 0.8rem; }
.rank-card p { margin: 0 0 0.55rem; color: var(--muted); font-size: 0.73rem; }
.rank-card ol { margin: 0; padding: 0; list-style: none; }
.rank-card li { display: flex; justify-content: space-between; align-items: center; gap: 0.35rem; padding: 0.42rem 0; border-bottom: 1px solid var(--border); font-size: 0.77rem; }
.rank-card li button { min-width: 0; padding: 0; border: 0; background: none; color: var(--text); text-align: left; cursor: pointer; }
.rank-card li button:hover { color: var(--accent); text-decoration: underline; }
.rank-card li button span { overflow-wrap: anywhere; }
.rank-value { flex: 0 0 auto; font-variant-numeric: tabular-nums; color: var(--text-2); }
.rank-value.up { color: var(--positive); }.rank-value.down { color: var(--negative); }
.expand-button { margin-top: 0.65rem; border: 0; background: transparent; color: var(--accent); cursor: pointer; font-size: 0.77rem; }
.board-footnote { margin-bottom: 0; }
@media (max-width: 1000px) { .rank-grid { grid-template-columns: 1fr; } }
</style>
