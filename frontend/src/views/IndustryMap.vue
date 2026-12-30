<template>
  <div class="industry-map-page">
    <header class="map-header">
      <div class="map-title-group">
        <h2>產業供應鏈地圖</h2>
        <span class="freshness num"><Clock :size="14" />{{ mapData?.generated_at ? `更新 ${formatDate(mapData.generated_at)}` : "載入中" }}</span>
      </div>
      <div class="header-actions">
        <div class="view-switch" role="group" aria-label="地圖檢視模式">
          <button :class="{ active: mapMode === 'structure' }" type="button" @click="mapMode = 'structure'"><Network :size="15" />供應鏈</button>
          <button :class="{ active: mapMode === 'capital' }" type="button" @click="mapMode = 'capital'"><Landmark :size="15" />資金熱度</button>
        </div>
      </div>
    </header>

    <section class="map-toolbar" aria-label="產業地圖篩選">
      <label>
        題材
        <select v-model="topicId" @change="applyTopic">
          <option v-for="topic in topics" :key="topic.id" :value="topic.id">{{ topic.name }}</option>
        </select>
      </label>
      <label class="map-search">
        <Search :size="16" />
        <input v-model.trim="query" placeholder="搜尋公司、代號或產業環節" />
      </label>
      <label>
        階段
        <select v-model="stageFilter">
          <option value="all">全部</option>
          <option value="上游">上游</option>
          <option value="中游">中游</option>
          <option value="下游">下游</option>
        </select>
      </label>
      <label>
        訊號
        <select v-model="signalFilter">
          <option value="all">全部</option>
          <option value="bullish">綜合偏多</option>
          <option value="bearish">綜合偏空</option>
          <option value="capital_inflow">法人資金流入</option>
          <option value="capital_outflow">法人資金流出</option>
          <option value="event">有近期事件</option>
          <option value="price_rising">價格壓力升高</option>
          <option value="chokepoint_high">高瓶頸環節</option>
          <option value="insufficient">資料不足</option>
        </select>
      </label>
      <label class="check-filter"><input v-model="freshOnly" type="checkbox" />30 日內事件</label>
      <button v-if="hasActiveFilters" type="button" class="secondary reset-filter-btn" @click="resetFilters">重設</button>
    </section>

    <p v-if="error" class="error">{{ error }}</p>
    <p v-else-if="loading" class="loading">產業地圖載入中...</p>

    <section v-if="!loading && !error" class="map-shell">
      <div class="graph-pane">
        <div class="graph-legend">
          <template v-if="mapMode === 'structure'">
            <span><i class="up"></i>上游</span>
            <span><i class="mid"></i>中游</span>
            <span><i class="down"></i>下游</span>
          </template>
          <template v-else>
            <span><i class="flow-out"></i>流出</span>
            <span><i class="flow-flat"></i>中性</span>
            <span><i class="flow-in"></i>流入</span>
          </template>
          <span class="legend-edge"><i class="edge-active"></i>近期事件</span>
          <span class="muted num">節點 {{ visibleSegments.length }} · 關係 {{ visibleRelations.length }}</span>
        </div>
        <IndustryFlowGraph
          v-if="visibleSegments.length && !isMobile"
          :segments="visibleSegments"
          :relations="visibleRelations"
          :segment-index="segmentIndex"
          :map-mode="mapMode"
          :selected-segment-id="selectedSegmentId"
          @select-segment="selectSegment"
          @select-edge="onEdgeSelect"
        />
        <div v-else class="empty-graph">
          <span>目前篩選沒有相符環節。</span>
          <button v-if="hasActiveFilters" type="button" class="secondary" @click="resetFilters">清除篩選</button>
        </div>
      </div>

      <aside class="detail-pane">
        <template v-if="selectedEdge">
          <button type="button" class="close-detail" title="關閉關係詳情" @click="selectedEdge = null"><X :size="16" /></button>
          <p class="detail-kicker">供應鏈關係</p>
          <h3>{{ segmentName(selectedEdge.source) }} → {{ segmentName(selectedEdge.target) }}</h3>
          <div class="segment-meta">
            <span class="relation-type">{{ relationTypeLabel(selectedEdge.data?.relation?.type) }}</span>
            <span class="num">關係信心 {{ pct(selectedEdge.data?.relation?.confidence) }}</span>
          </div>
          <a v-if="selectedEdge.data?.event" class="edge-event" :href="selectedEdge.data.event.source_url" target="_blank" rel="noopener noreferrer">
            <strong>{{ eventLabel(selectedEdge.data.event.event_type) }}：{{ selectedEdge.data.event.title }}</strong>
            <span class="num">{{ selectedEdge.data.event.effective_date }} · 觀察訊號</span>
          </a>
          <p class="muted small edge-note">僅代表供應投入方向，價格不一定同步傳導。</p>
        </template>

        <template v-else-if="selectedSegment">
          <div class="detail-kicker-row">
            <span class="detail-kicker">{{ selectedSegment.stage }} · {{ activeTopic?.name }}</span>
            <span v-if="selectedSegment.metrics?.date" class="detail-date num">{{ selectedSegment.metrics.date }}</span>
          </div>
          <h3>{{ selectedSegment.name }}</h3>
          <div class="segment-meta">
            <span :class="['signal-pill', signalClass(selectedSegment.signal?.direction)]">{{ signalLabel(selectedSegment.signal?.direction) }}</span>
            <span :class="`choke-${selectedSegment.chokepoint?.level || 'insufficient'}`">{{ chokeLabel(selectedSegment.chokepoint?.level) }}<template v-if="selectedSegment.chokepoint?.score != null"> {{ scoreText(selectedSegment.chokepoint?.score) }}</template></span>
            <span>{{ pricingLabel(selectedSegment.pricing_power_level) }}</span>
            <span v-if="selectedSegment.chokepoint?.price_outlook && selectedSegment.chokepoint.price_outlook !== 'insufficient'">{{ priceOutlookLabel(selectedSegment.chokepoint.price_outlook) }}</span>
          </div>
          <p v-if="selectedSegment.pricing_logic" class="pricing-copy">{{ selectedSegment.pricing_logic }}</p>

          <div class="metric-grid">
            <div><span>營收 YoY 中位數</span><strong class="num" :class="tone(selectedSegment.metrics?.revenue_yoy_median)">{{ fmtPct(selectedSegment.metrics?.revenue_yoy_median) }}</strong></div>
            <div><span>台股 20 日動能</span><strong class="num" :class="tone(selectedSegment.metrics?.tw_momentum_20d)">{{ fmtPct(selectedSegment.metrics?.tw_momentum_20d) }}</strong></div>
            <div><span>近 5 日法人淨買</span><strong class="num" :class="tone(selectedSegment.capital_flow?.institutional_net_million)">{{ money(selectedSegment.capital_flow?.institutional_net_million) }}</strong></div>
            <div><span>資金／成交額</span><strong class="num" :class="tone(selectedSegment.capital_flow?.flow_intensity_pct)">{{ fmtPct(selectedSegment.capital_flow?.flow_intensity_pct, 2) }}</strong></div>
            <div class="metric-wide"><span>海外龍頭趨勢</span><strong>{{ trendLabel(selectedSegment.metrics?.leader_trend_summary) }}</strong></div>
          </div>

          <section class="detail-section">
            <div class="detail-title"><h4>台股代表公司</h4><span class="num">共 {{ displayedStocks.length }} 檔</span></div>
            <div v-if="displayedStocks.length" class="company-list">
              <button v-for="stock in displayedStocks" :key="stock.stock_id" type="button" :class="{ active: stock.stock_id === selectedStockId }" @click="selectedStockId = stock.stock_id">
                <strong class="num">{{ stock.stock_id }} {{ stock.name }}</strong>
                <span>{{ stock.product_role || (stock.is_primary ? "主要環節" : "相關環節") }}</span>
              </button>
            </div>
            <p v-else class="muted small">此環節目前以海外指標為主，尚無對應台股代表公司。</p>
          </section>

          <section v-if="selectedStock" class="company-profile">
            <header>
              <h4 class="num">{{ selectedStock.stock_id }} {{ selectedStock.name }}</h4>
              <router-link :to="`/chart?stock_id=${selectedStock.stock_id}&auto=1`" title="開啟 K 線 AI"><LineChart :size="15" /><span>個股分析</span></router-link>
            </header>
            <strong v-if="selectedStockPositioning" class="positioning">{{ selectedStockPositioning }}</strong>
            <p v-if="selectedStockSummary && selectedStockSummary !== selectedStockPositioning">{{ selectedStockSummary }}</p>
            <div v-if="selectedStock.profile?.products?.length" class="product-tags">
              <span v-for="product in selectedStock.profile.products" :key="product">{{ product }}</span>
            </div>
            <div v-if="selectedStockThemes.length" class="theme-evidence">
              <div v-for="theme in selectedStockThemes" :key="theme.name">
                <span :class="themeStatusClass(theme.status)">{{ themeStatusLabel(theme.status) }}</span>
                <strong>{{ theme.name }}</strong>
                <p>{{ theme.note }}</p>
              </div>
            </div>
            <details v-if="selectedSources.length" class="ui-disclosure map-disclosure">
              <summary>資料來源（{{ selectedSources.length }}）</summary>
              <div class="ui-disclosure__body source-links">
                <a v-for="source in selectedSources" :key="source.url" :href="source.url" target="_blank" rel="noopener noreferrer"><ExternalLink :size="13" />{{ source.title || "資料來源" }}</a>
              </div>
            </details>
          </section>

          <section class="analysis-cards">
            <div class="chokepoint-summary">
              <header>
                <div><span>供應鏈瓶頸</span><strong>{{ chokeLabel(selectedSegment.chokepoint?.level) }}</strong></div>
                <div class="choke-score num"><b>{{ selectedSegment.chokepoint?.score ?? "—" }}</b><small>信心 {{ pct(selectedSegment.chokepoint?.confidence) }}</small></div>
              </header>
              <div class="choke-components">
                <span>結構 <strong class="num">{{ scoreText(selectedSegment.chokepoint?.structural_score) }}</strong></span>
                <span>週期 <strong class="num" :class="tone(selectedSegment.chokepoint?.cyclical_score)">{{ signedScore(selectedSegment.chokepoint?.cyclical_score) }}</strong></span>
                <span>價格 <strong>{{ priceOutlookLabel(selectedSegment.chokepoint?.price_outlook) }}</strong></span>
              </div>
              <details v-if="selectedSegment.chokepoint?.factors?.length || selectedSegment.chokepoint?.evidence?.length || selectedSegment.chokepoint?.sources?.length" class="ui-disclosure map-disclosure">
                <summary>瓶頸因子與來源</summary>
                <div class="ui-disclosure__body">
                  <div v-if="selectedSegment.chokepoint?.factors?.length" class="factor-list">
                    <div v-for="factor in selectedSegment.chokepoint.factors" :key="factor.id">
                      <span>{{ factor.label }}</span><i><b :style="{ width: `${Math.round(Number(factor.value || 0) * 100)}%` }"></b></i><strong class="num">{{ factor.value == null ? "—" : Math.round(Number(factor.value) * 100) }}</strong>
                    </div>
                  </div>
                  <div v-if="selectedSegment.chokepoint?.evidence?.length" class="choke-evidence">
                    <p v-for="item in selectedSegment.chokepoint.evidence.slice(0, 3)" :key="item">{{ item }}</p>
                  </div>
                  <div v-if="selectedSegment.chokepoint?.sources?.length" class="choke-sources">
                    <a v-for="source in selectedSegment.chokepoint.sources.slice(0, 3)" :key="source.url" :href="source.url" target="_blank" rel="noopener noreferrer"><ExternalLink :size="13" />{{ source.title }}</a>
                  </div>
                </div>
              </details>
              <p v-else class="muted small card-empty">暫無瓶頸評分資料。</p>
            </div>

            <div :class="['signal-summary', signalClass(selectedSegment.signal?.direction)]">
              <header>
                <div><span>綜合訊號</span><strong>{{ signalLabel(selectedSegment.signal?.direction) }}</strong></div>
                <div class="signal-score num"><b>{{ selectedSegment.signal?.score == null ? "—" : Math.round(selectedSegment.signal.score) }}</b><small>信心 {{ pct(selectedSegment.signal?.confidence) }}</small></div>
              </header>
              <details v-if="selectedSegment.signal?.drivers?.length" class="ui-disclosure map-disclosure">
                <summary>訊號組成拆解</summary>
                <div class="ui-disclosure__body">
                  <div class="signal-drivers">
                    <div v-for="driver in selectedSegment.signal.drivers.slice(0, 4)" :key="driver.id">
                      <span>{{ driver.label }}</span>
                      <strong class="num" :class="tone(driver.contribution)">{{ driverValue(driver) }}</strong>
                    </div>
                  </div>
                  <p class="signal-footnote">由法人資金、動能、營收、海外與供需事件合成，僅供方向參考，非投資建議。</p>
                </div>
              </details>
              <p v-else class="muted small card-empty">資料不足，尚未產生方向判斷。</p>
            </div>
          </section>

          <section class="detail-section">
            <h4>近期供需事件</h4>
            <div v-if="selectedSegment.events?.length" class="event-list">
              <a v-for="event in selectedSegment.events" :key="event.event_id" :href="event.source_url" target="_blank" rel="noopener noreferrer">
                <span :class="['event-direction', event.direction]">{{ eventLabel(event.event_type) }}</span>
                <strong>{{ event.title }}</strong>
                <small class="num">{{ event.effective_date || formatDate(event.published_at) }} · 信心 {{ pct(event.confidence) }}<template v-if="event.is_stale"> · 已過期</template></small>
              </a>
            </div>
            <p v-else class="muted small">近 30 日無重大供需事件。</p>
          </section>

          <section v-if="(selectedSegment.leaders || []).length" class="detail-section">
            <h4>海外指標</h4>
            <div class="leader-list">
              <template v-for="leader in selectedSegment.leaders" :key="leader.symbol">
                <router-link v-if="globalLeaderChartLink(leader)" :to="globalLeaderChartLink(leader)"><strong>{{ leader.name }}</strong>{{ leader.symbol }} · {{ leader.role }}<small>查看 K 線 →</small></router-link>
                <span v-else><strong>{{ leader.name }}</strong>{{ leader.symbol }} · {{ leader.role }}</span>
              </template>
            </div>
          </section>
        </template>
      </aside>
    </section>

    <section v-if="!loading && !error" class="mobile-stage-list">
      <p v-if="!visibleSegments.length" class="muted">目前篩選沒有相符環節。</p>
      <template v-else>
        <div v-for="stage in ['上游', '中游', '下游']" :key="stage" class="stage-band">
          <h3>{{ stage }}</h3>
          <button v-for="segment in visibleSegments.filter((row) => row.stage === stage)" :key="segment.id" type="button" :class="{ active: segment.id === selectedSegmentId }" @click="selectSegment(segment.id)">
            <strong>{{ segment.name }}</strong><span class="num">{{ mapMode === "capital" ? money(segment.capital_flow?.institutional_net_million) : signalLabel(segment.signal?.direction) }}</span>
          </button>
        </div>
      </template>
    </section>

  </div>
</template>

<script setup>
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { Clock, ExternalLink, Landmark, LineChart, Network, Search, X } from "@lucide/vue";
import { cachedFetch, fetchJson } from "../stores/apiCache";
import {
  cleanStockPositioning,
  cleanStockSummary,
  sanitizeMapSegments,
  validSourceItems,
  verifiedSegmentStocks,
  verifiedStockThemes,
} from "../utils/industryMapFilter";

const IndustryFlowGraph = defineAsyncComponent(() => import("../components/IndustryFlowGraph.vue"));

const route = useRoute();
const router = useRouter();
const loading = ref(true);
const error = ref("");
const mapData = shallowRef(null);
const topicId = ref(String(route.query.topic || "networking-equipment"));
const query = ref("");
const debouncedQuery = ref("");
const stageFilter = ref("all");
const signalFilter = ref("all");
const freshOnly = ref(false);
const selectedSegmentId = ref(String(route.query.segment || ""));
const selectedStockId = ref(String(route.query.stock_id || ""));
const selectedEdge = ref(null);
const mapMode = ref("structure");
const isMobile = ref(false);
let queryDebounceTimer = null;

const topics = computed(() => mapData.value?.topics || []);
const activeTopic = computed(() => topics.value.find((item) => item.id === topicId.value) || topics.value[0] || null);
const segments = computed(() => sanitizeMapSegments(mapData.value?.segments || []));
const segmentIndex = computed(() => Object.fromEntries(segments.value.map((item) => [item.id, item])));
const selectedSegment = computed(() => {
  const current = segmentIndex.value[selectedSegmentId.value];
  if (current && !current.is_abstract) return current;
  return visibleSegments.value[0] || null;
});
const displayedStocks = computed(() => verifiedSegmentStocks(selectedSegment.value));
const selectedStock = computed(() =>
  displayedStocks.value.find((item) => item.stock_id === selectedStockId.value) || displayedStocks.value[0] || null
);
const selectedStockPositioning = computed(() => cleanStockPositioning(selectedStock.value, selectedSegment.value?.name));
const selectedStockSummary = computed(() => cleanStockSummary(selectedStock.value));
const selectedStockThemes = computed(() => verifiedStockThemes(selectedStock.value));
const selectedSources = computed(() => {
  const rows = [
    ...validSourceItems(selectedStock.value?.sources),
    ...validSourceItems(selectedStock.value?.profile?.sources),
  ];
  const seen = new Set();
  return rows.filter((item) => item?.url && !seen.has(item.url) && seen.add(item.url));
});

function freshEvents(segment) {
  return (segment?.events || []).filter((event) => !event.is_stale);
}

const visibleSegments = computed(() => {
  const topic = activeTopic.value;
  const q = debouncedQuery.value.toLowerCase();
  return segments.value.filter((segment) => {
    if (segment.is_abstract) return false;
    if (!q && topic && !(segment.topic_ids || []).includes(topic.id)) return false;
    if (stageFilter.value !== "all" && segment.stage !== stageFilter.value) return false;
    if (freshOnly.value && !freshEvents(segment).length) return false;
    if (signalFilter.value === "event" && !(segment.signal?.types || []).includes("recent_event")) return false;
    if (signalFilter.value === "price_rising" && segment.chokepoint?.price_outlook !== "rising") return false;
    if (signalFilter.value === "chokepoint_high" && !["critical", "high"].includes(segment.chokepoint?.level)) return false;
    if (["bullish", "bearish", "insufficient"].includes(signalFilter.value) && segment.signal?.direction !== signalFilter.value) return false;
    if (["capital_inflow", "capital_outflow"].includes(signalFilter.value) && !(segment.signal?.types || []).includes(signalFilter.value)) return false;
    if (!q) return true;
    const hay = [segment.id, segment.name, ...verifiedSegmentStocks(segment).flatMap((stock) => [stock.stock_id, stock.name])].join(" ").toLowerCase();
    return hay.includes(q);
  });
});

const visibleRelations = computed(() => {
  const allowed = new Set(visibleSegments.value.map((item) => item.id));
  return (mapData.value?.relations || []).filter((relation) => allowed.has(relation.source) && allowed.has(relation.target));
});

const hasActiveFilters = computed(() =>
  Boolean(query.value || stageFilter.value !== "all" || signalFilter.value !== "all" || freshOnly.value)
);

function resetFilters() {
  if (queryDebounceTimer != null) window.clearTimeout(queryDebounceTimer);
  query.value = "";
  debouncedQuery.value = "";
  stageFilter.value = "all";
  signalFilter.value = "all";
  freshOnly.value = false;
}

function selectSegment(id) {
  selectedSegmentId.value = String(id || "");
  selectedStockId.value = "";
  selectedEdge.value = null;
  router.replace({ query: { ...route.query, topic: topicId.value, segment: selectedSegmentId.value || undefined } });
}
function onEdgeSelect(edge) { selectedEdge.value = edge; }
function applyTopic() {
  const roots = activeTopic.value?.root_segment_ids || [];
  selectedSegmentId.value = roots.find((id) => segmentIndex.value[id] && !segmentIndex.value[id].is_abstract)
    || visibleSegments.value[0]?.id
    || "";
  selectedEdge.value = null;
  router.replace({ query: { topic: topicId.value, segment: selectedSegmentId.value || undefined } });
}

function applyRouteSelection() {
  if (!mapData.value) return;
  if (route.query.topic && topics.value.some((topic) => topic.id === String(route.query.topic))) {
    topicId.value = String(route.query.topic);
  } else if (!topics.value.some((topic) => topic.id === topicId.value)) {
    topicId.value = topics.value[0]?.id || "";
  }
  if (route.query.stock_id) selectedStockId.value = String(route.query.stock_id);
  if (route.query.segment) {
    const requested = segmentIndex.value[String(route.query.segment)];
    selectedSegmentId.value = requested && !requested.is_abstract ? requested.id : "";
  } else if (!selectedSegmentId.value && route.query.stock_id) {
    selectedSegmentId.value = segments.value.find((segment) =>
      !segment.is_abstract
      && verifiedSegmentStocks(segment).some((stock) => String(stock.stock_id) === String(route.query.stock_id))
    )?.id || "";
  }
  const requestedSegment = segmentIndex.value[selectedSegmentId.value];
  if (requestedSegment && !requestedSegment.is_abstract && !(requestedSegment.topic_ids || []).includes(topicId.value)) {
    topicId.value = requestedSegment.topic_ids?.[0] || topicId.value;
  }
  if (!selectedSegmentId.value || segmentIndex.value[selectedSegmentId.value]?.is_abstract) applyTopic();
}

function pricingLabel(value) { return ({ strong: "議價力強", medium: "議價力中", weak: "議價力弱" }[value] || "議價力待觀察"); }
function relationTypeLabel(value) {
  return ({
    input_to: "供應投入",
    demand_to: "需求傳導",
    substitute: "替代關係",
    manufactures_for: "晶圓／製造服務",
    enables: "技術賦能",
    designs_for: "設計服務",
    capacity_enabler: "產能關鍵設備",
    verification_service: "分析／驗證服務",
  }[value] || "產業關係");
}
function eventLabel(value) { return ({ price_increase: "漲價", price_decrease: "降價", shortage: "缺貨", capacity_expansion: "擴產", inventory_adjustment: "庫存", demand_signal: "需求" }[value] || "事件"); }
function trendLabel(value) { return ({ bullish: "偏多", bearish: "偏空", neutral: "中性", pending: "待更新" }[value] || "資料不足"); }
function signalLabel(value) { return ({ bullish: "綜合偏多", bearish: "綜合偏空", mixed: "多空分歧", neutral: "方向中性", insufficient: "資料不足" }[value] || "資料不足"); }
function signalClass(value) { return `signal-${value || "insufficient"}`; }
function chokeLabel(value) { return ({ critical: "關鍵瓶頸", high: "高瓶頸", watch: "持續觀察", low: "低瓶頸", insufficient: "證據不足" }[value] || "證據不足"); }
function priceOutlookLabel(value) { return ({ rising: "價格壓力升高", easing: "供應壓力緩解", latent: "結構瓶頸潛伏", balanced: "供需大致平衡", insufficient: "價格證據不足" }[value] || "價格證據不足"); }
function finite(value) {
  if (value == null || value === "" || typeof value === "boolean") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}
function scoreText(value) { const n = finite(value); return n == null ? "-" : String(Math.round(n)); }
function signedScore(value) { const n = finite(value); return n == null ? "-" : `${n > 0 ? "+" : ""}${n.toFixed(1)}`; }
function segmentName(id) { return segmentIndex.value[id]?.name || id || ""; }
function tone(value) { const n = finite(value); return n == null || n === 0 ? "" : n > 0 ? "positive" : "negative"; }
function globalLeaderChartLink(leader) {
  const symbol = String(leader?.symbol || "").trim();
  const market = String(leader?.market || "").toUpperCase();
  if (!symbol || market === "TW" || market === "COMEX") return "";
  return `/chart?stock_id=${encodeURIComponent(symbol)}&auto=1`;
}
function fmtPct(value, digits = 1) { const n = finite(value); return n == null ? "-" : `${n >= 0 ? "+" : ""}${n.toFixed(digits)}%`; }
function pct(value) { const n = finite(value); return n == null ? "-" : `${Math.round(n * 100)}%`; }
function formatDate(value) { return String(value || "").slice(0, 10) || "-"; }
function money(value) {
  const n = finite(value);
  if (n == null) return "-";
  const sign = n > 0 ? "+" : "";
  return Math.abs(n) >= 100
    ? `${sign}${(n / 100).toFixed(1)} 億`
    : `${sign}${n.toLocaleString("zh-TW", { maximumFractionDigits: 1 })} 百萬`;
}
function themeStatusLabel(value) {
  return ({
    company_disclosed: "公司揭露",
    confirmed_product_exposure: "產品曝險已確認",
    qualification_and_ramp_watch: "驗證／放量觀察",
  }[value] || "觀察題材");
}
function themeStatusClass(value) { return value === "qualification_and_ramp_watch" ? "watch" : "confirmed"; }
function driverValue(driver) {
  const value = driver?.value;
  if (driver?.id === "institutional_flow" || driver?.id === "price_momentum" || driver?.id === "revenue_yoy" || driver?.id === "revenue_acceleration") {
    return fmtPct(value, 1);
  }
  if (driver?.id === "overseas_leader") return trendLabel(value);
  return String(value ?? "-");
}

watch(query, (value) => {
  if (queryDebounceTimer != null) window.clearTimeout(queryDebounceTimer);
  queryDebounceTimer = window.setTimeout(() => {
    debouncedQuery.value = value;
    queryDebounceTimer = null;
  }, 150);
});
watch(visibleSegments, (rows) => {
  if (!rows.some((row) => row.id === selectedSegmentId.value)) selectedSegmentId.value = rows[0]?.id || "";
});
watch(selectedSegment, (segment) => {
  const stocks = verifiedSegmentStocks(segment);
  if (!stocks.some((item) => item.stock_id === selectedStockId.value)) {
    selectedStockId.value = stocks[0]?.stock_id || "";
  }
});
watch(() => [route.query.topic, route.query.segment, route.query.stock_id], applyRouteSelection);

function syncViewport() { isMobile.value = window.innerWidth <= 760; }

onMounted(async () => {
  syncViewport();
  window.addEventListener("resize", syncViewport);
  try {
    mapData.value = await cachedFetch("/api/market/supply-chain-map", () => fetchJson("/api/market/supply-chain-map"));
    applyRouteSelection();
  } catch (event) {
    error.value = event?.message || "產業地圖載入失敗";
  } finally {
    loading.value = false;
  }
});
onBeforeUnmount(() => {
  window.removeEventListener("resize", syncViewport);
  if (queryDebounceTimer != null) window.clearTimeout(queryDebounceTimer);
});
</script>

<style scoped>
.industry-map-page { min-width: 0; }
.map-header { display: flex; justify-content: space-between; align-items: center; gap: 1rem; margin-bottom: 0.75rem; }
.map-title-group { display: flex; align-items: baseline; gap: 0.75rem; flex-wrap: wrap; }
.map-header h2 { margin: 0; font-size: 1.35rem; letter-spacing: -0.01em; }
.header-actions { display: flex; align-items: center; gap: 0.75rem; }
.view-switch { display: flex; padding: 3px; border: 1px solid var(--border); border-radius: 8px; background: var(--panel); }
.view-switch button { display: flex; align-items: center; gap: 0.35rem; min-height: 32px; padding: 0.3rem 0.7rem; border-radius: 6px; background: transparent; color: var(--muted); font-size: 0.8rem; font-weight: 600; box-shadow: none; }
.view-switch button.active { background: var(--card); color: var(--text); box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
.freshness { display: inline-flex; align-items: center; gap: 0.3rem; color: var(--muted); font-size: 0.8rem; }
.num { font-variant-numeric: tabular-nums; }
.map-toolbar { display: flex; align-items: end; gap: 0.65rem; flex-wrap: wrap; margin-bottom: 0.9rem; padding: 0.7rem 0; border-block: 1px solid var(--border); }
.map-toolbar label { display: grid; gap: 0.28rem; color: var(--muted); font-size: 0.76rem; font-weight: 600; }
.map-toolbar select { min-width: 132px; }
.map-search { position: relative; flex: 1; min-width: 220px; }
.map-search svg { position: absolute; left: 0.65rem; bottom: 0.62rem; color: var(--muted); pointer-events: none; }
.map-search input { width: 100%; padding-left: 2rem; }
.check-filter { display: flex !important; grid-auto-flow: column; align-items: center; gap: 0.4rem; padding-bottom: 0.55rem; color: var(--text-2) !important; font-size: 0.8rem !important; }
.check-filter input { width: auto; }
.reset-filter-btn { padding: 0.46rem 0.75rem; font-size: 0.8rem; }
.map-shell { display: grid; grid-template-columns: minmax(0, 1fr) 390px; min-height: 680px; border: 1px solid var(--border); border-radius: var(--radius-sm); overflow: hidden; background: var(--card); box-shadow: var(--shadow); }
.graph-pane { min-width: 0; display: flex; flex-direction: column; border-right: 1px solid var(--border); }
.graph-legend { display: flex; flex-wrap: wrap; gap: 0.5rem 0.9rem; align-items: center; min-height: 40px; padding: 0.45rem 0.85rem; border-bottom: 1px solid var(--border); background: var(--card); font-size: 0.78rem; color: var(--text-2); }
.graph-legend span { display: inline-flex; align-items: center; gap: 0.32rem; }
.graph-legend .muted { margin-left: auto; font-size: 0.76rem; }
.graph-legend i { width: 10px; height: 10px; border-radius: 2px; }
.graph-legend .up { background: #168a4a; }.graph-legend .mid { background: #2875c7; }.graph-legend .down { background: #b96818; }
.graph-legend .flow-out { background: #4f9d8a; }.graph-legend .flow-flat { background: #d8d9d5; }.graph-legend .flow-in { background: #d35a53; }
.graph-legend .edge-active { width: 14px; height: 3px; border-radius: 2px; background: #c86b18; }
.detail-pane { position: relative; overflow: auto; max-height: 680px; padding: 1.1rem 1.15rem; }
.detail-pane h3 { margin: 0.2rem 0 0.55rem; font-size: 1.2rem; line-height: 1.3; letter-spacing: -0.01em; }
.detail-kicker-row { display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; }
.detail-kicker { margin: 0; color: var(--accent); font-size: 0.76rem; font-weight: 700; }
.detail-date { color: var(--muted); font-size: 0.75rem; }
.close-detail { position: absolute; right: 0.8rem; top: 0.8rem; width: 1.9rem; height: 1.9rem; padding: 0; border-radius: 6px; background: var(--panel); color: var(--text); box-shadow: none; }
.segment-meta { display: flex; gap: 0.35rem; flex-wrap: wrap; }
.segment-meta span, .relation-type { padding: 0.22rem 0.52rem; border-radius: 6px; background: var(--panel); color: var(--text-2); font-size: 0.75rem; font-weight: 600; }
.segment-meta .signal-pill.signal-bullish { background: #f8dedb; color: #a82e2a; }
.segment-meta .signal-pill.signal-bearish { background: #dceee9; color: #187663; }
.segment-meta .signal-pill.signal-mixed { background: #faead0; color: #8f570d; }
.segment-meta .choke-critical { background: #f8d9d5; color: #9f2f2b; }.segment-meta .choke-high { background: #fae8d0; color: #8d560e; }.segment-meta .choke-watch { background: #e8edf4; color: #405d7a; }.segment-meta .choke-low { background: #dfeee8; color: #236a59; }
.pricing-copy { margin: 0.65rem 0 0; color: var(--text-2); font-size: 0.82rem; line-height: 1.55; }
.metric-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0.45rem; margin-top: 0.8rem; padding: 0.7rem 0; border-block: 1px solid var(--border); }
.metric-grid div { display: grid; gap: 0.16rem; padding: 0.42rem 0.55rem; border-radius: 7px; background: var(--panel); }
.metric-grid .metric-wide { grid-column: 1 / -1; display: flex; align-items: center; justify-content: space-between; }
.metric-grid span { color: var(--muted); font-size: 0.74rem; }
.metric-grid strong { font-size: 0.92rem; }
.detail-section { padding-top: 0.9rem; }
.detail-section h4 { margin: 0 0 0.5rem; font-size: 0.88rem; }
.detail-title { display: flex; align-items: baseline; justify-content: space-between; gap: 0.5rem; margin-bottom: 0.45rem; }
.detail-title h4 { margin: 0; }
.detail-title span { color: var(--muted); font-size: 0.76rem; }
.company-list, .event-list, .leader-list { display: grid; gap: 0.4rem; }
.company-list button, .event-list a { display: grid; grid-template-columns: 1fr; gap: 0.16rem 0.45rem; padding: 0.55rem 0.65rem; border: 1px solid var(--border); border-radius: 7px; background: var(--card); color: var(--text); text-align: left; text-decoration: none; box-shadow: none; }
.company-list button:hover, .company-list button.active, .event-list a:hover { border-color: var(--accent); background: var(--accent-weak); }
.company-list strong, .event-list strong { font-size: 0.84rem; }
.company-list span, .event-list small { color: var(--muted); font-size: 0.76rem; line-height: 1.4; }
.company-profile { margin-top: 0.85rem; padding: 0.85rem; border: 1px solid var(--border); border-radius: 8px; background: color-mix(in srgb, var(--panel) 45%, var(--card)); }
.company-profile header { display: flex; justify-content: space-between; align-items: center; gap: 0.6rem; }
.company-profile header h4 { margin: 0; font-size: 0.96rem; }
.company-profile header a { display: inline-flex; align-items: center; gap: 0.3rem; padding: 0.36rem 0.62rem; border: 1px solid var(--accent); border-radius: 6px; color: var(--accent); font-size: 0.76rem; font-weight: 700; text-decoration: none; white-space: nowrap; }
.company-profile header a:hover { background: var(--accent-weak); }
.company-profile .positioning { display: block; margin-top: 0.55rem; color: #1d637a; font-size: 0.84rem; line-height: 1.45; }
.company-profile > p { margin: 0.35rem 0 0.55rem; color: var(--text-2); font-size: 0.8rem; line-height: 1.55; }
.product-tags { display: flex; flex-wrap: wrap; gap: 0.32rem; margin-top: 0.45rem; }
.product-tags span { padding: 0.2rem 0.48rem; border-radius: 5px; background: #edf1f2; color: #425056; font-size: 0.74rem; }
.theme-evidence { display: grid; gap: 0.5rem; margin-top: 0.65rem; }
.theme-evidence > div { display: grid; grid-template-columns: auto 1fr; gap: 0.2rem 0.45rem; padding-left: 0.55rem; border-left: 3px solid #4d8798; }
.theme-evidence span { align-self: start; padding: 0.14rem 0.4rem; border-radius: 4px; background: #dfeff1; color: #236475; font-size: 0.72rem; font-weight: 700; }
.theme-evidence span.watch { background: #faead0; color: #925608; }
.theme-evidence strong { font-size: 0.82rem; }
.theme-evidence p { grid-column: 1 / -1; margin: 0; color: var(--muted); font-size: 0.76rem; line-height: 1.45; }
.analysis-cards { display: grid; gap: 0.65rem; margin-top: 0.9rem; }
.chokepoint-summary { padding: 0.75rem 0.85rem; border: 1px solid #d8d3c7; border-left: 4px solid #b07a2e; border-radius: 7px; background: #fcfaf5; }
.chokepoint-summary header,
.signal-summary header { display: flex; justify-content: space-between; align-items: center; gap: 0.6rem; }
.chokepoint-summary header > div:first-child,
.signal-summary header > div:first-child { display: grid; gap: 0.12rem; }
.chokepoint-summary header span,
.signal-summary header span { color: var(--muted); font-size: 0.74rem; }
.chokepoint-summary header strong,
.signal-summary header strong { font-size: 0.92rem; }
.choke-score, .signal-score { display: grid; justify-items: end; }
.choke-score b, .signal-score b { font-size: 1.15rem; line-height: 1.1; }
.choke-score small, .signal-score small { color: var(--muted); font-size: 0.72rem; }
.choke-components { display: grid; grid-template-columns: repeat(3, 1fr); gap: 0.4rem; margin-top: 0.55rem; padding-top: 0.45rem; border-top: 1px solid #ddd7ca; }
.choke-components span { display: grid; gap: 0.12rem; color: var(--muted); font-size: 0.72rem; }
.choke-components strong { color: var(--text); font-size: 0.8rem; }
.signal-summary { padding: 0.75rem 0.85rem; border: 1px solid var(--border); border-left: 4px solid #92979a; border-radius: 7px; background: #f7f7f5; }
.signal-summary.signal-bullish { border-left-color: #c8443d; background: #fff7f6; }
.signal-summary.signal-bearish { border-left-color: #23836e; background: #f4fbf9; }
.signal-summary.signal-mixed { border-left-color: #c28125; background: #fffaf2; }
.map-disclosure { margin-top: 0.6rem; }
.map-disclosure summary { font-size: 0.78rem; padding: 0.4rem 0.6rem; min-height: 34px; }
.factor-list { display: grid; gap: 0.4rem; }
.factor-list > div { display: grid; grid-template-columns: 112px 1fr 28px; align-items: center; gap: 0.45rem; }
.factor-list span, .factor-list strong { font-size: 0.75rem; }
.factor-list span { color: var(--text-2); }
.factor-list strong { text-align: right; }
.factor-list i { height: 6px; overflow: hidden; border-radius: 3px; background: #e4e0d7; }
.factor-list b { display: block; height: 100%; border-radius: inherit; background: #b07a2e; }
.choke-evidence { display: grid; gap: 0.3rem; margin-top: 0.6rem; padding-top: 0.5rem; border-top: 1px solid #ddd7ca; }
.choke-evidence p { margin: 0; color: var(--text-2); font-size: 0.76rem; line-height: 1.5; }
.choke-evidence p::before { content: "· "; color: #9a681f; }
.choke-sources, .source-links { display: grid; gap: 0.35rem; margin-top: 0.5rem; }
.choke-sources { padding-top: 0.5rem; border-top: 1px solid #ddd7ca; }
.choke-sources a, .source-links a { display: flex; align-items: flex-start; gap: 0.32rem; color: var(--accent); font-size: 0.76rem; line-height: 1.4; text-decoration: none; }
.choke-sources a:hover, .source-links a:hover { text-decoration: underline; }
.signal-drivers { display: grid; grid-template-columns: 1fr 1fr; gap: 0.45rem; }
.signal-drivers div { display: grid; gap: 0.14rem; padding: 0.4rem 0.5rem; border-radius: 6px; background: var(--card); border: 1px solid var(--border); }
.signal-drivers span { color: var(--muted); font-size: 0.74rem; }
.signal-drivers strong { font-size: 0.84rem; }
.signal-footnote { margin: 0.55rem 0 0; color: var(--muted); font-size: 0.74rem; line-height: 1.45; }
.card-empty { margin: 0.45rem 0 0; }
.event-list a { grid-template-columns: auto 1fr; }
.event-list small { grid-column: 2; }
.event-direction { align-self: start; padding: 0.15rem 0.42rem; border-radius: 4px; background: var(--warn-weak); color: var(--warn); font-size: 0.72rem; font-weight: 700; }
.event-direction.down { background: var(--positive-weak); color: var(--positive); }
.leader-list span, .leader-list a { display: grid; gap: 0.12rem; padding: 0.45rem 0; border-bottom: 1px solid var(--border); color: var(--muted); font-size: 0.78rem; text-decoration: none; }
.leader-list strong { color: var(--text); font-size: 0.84rem; }
.leader-list a:hover strong, .leader-list a small { color: var(--accent); }
.edge-event { display: grid; gap: 0.25rem; margin-top: 0.75rem; padding: 0.7rem; border-left: 3px solid var(--warn); border-radius: 6px; background: var(--warn-weak); color: var(--text); text-decoration: none; }
.edge-event strong { font-size: 0.84rem; }
.edge-event span { color: var(--muted); font-size: 0.76rem; }
.edge-note { margin-top: 0.75rem; }
.small { font-size: 0.78rem; line-height: 1.5; }
.empty-graph { display: grid; place-content: center; justify-items: center; gap: 0.6rem; flex: 1; min-height: 600px; color: var(--muted); font-size: 0.88rem; }
.mobile-stage-list { display: none; }

@media (max-width: 960px) {
  .map-shell { grid-template-columns: minmax(0, 1fr) 340px; }
}

@media (max-width: 760px) {
  .map-header { align-items: flex-start; flex-direction: column; }
  .header-actions { width: 100%; justify-content: flex-start; }
  .map-toolbar { align-items: stretch; }
  .map-toolbar label { flex: 1 1 140px; }
  .check-filter { padding: 0; }
  .map-shell { display: block; min-height: 0; }
  .graph-pane { display: none; }
  .detail-pane { max-height: none; }
  .mobile-stage-list { display: grid; gap: 0.8rem; margin-top: 0.8rem; }
  .stage-band { border-top: 2px solid var(--border-strong); padding-top: 0.5rem; }
  .stage-band h3 { margin: 0 0 0.45rem; font-size: 0.9rem; }
  .stage-band button { display: flex; justify-content: space-between; width: 100%; margin-bottom: 0.35rem; padding: 0.6rem 0.7rem; border-radius: 6px; background: var(--card); color: var(--text); border: 1px solid var(--border); box-shadow: none; }
  .stage-band button.active { border-color: var(--accent); background: var(--accent-weak); }
  .stage-band span { color: var(--muted); font-size: 0.82rem; }
}
</style>
