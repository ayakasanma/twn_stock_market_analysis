<template>
  <div class="industry-map-page">
    <header class="map-header">
      <div>
        <p class="eyebrow">INDUSTRY INTELLIGENCE</p>
        <h2>電子與 AI 產業地圖</h2>
        <p class="muted">沿供應關係追蹤環節、資金流、公司角色與可核對證據。</p>
      </div>
      <div class="header-actions">
        <div class="view-switch" role="group" aria-label="地圖檢視模式">
          <button :class="{ active: mapMode === 'structure' }" type="button" @click="mapMode = 'structure'"><Network :size="15" />供應鏈</button>
          <button :class="{ active: mapMode === 'capital' }" type="button" @click="mapMode = 'capital'"><Landmark :size="15" />資金熱度</button>
        </div>
        <span class="freshness"><Clock :size="16" />{{ mapData?.generated_at ? formatDate(mapData.generated_at) : "載入中" }}</span>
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
        <Search :size="17" />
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
      <label class="check-filter"><input v-model="freshOnly" type="checkbox" />只看 30 日內事件</label>
    </section>

    <p v-if="error" class="error">{{ error }}</p>
    <p v-else-if="loading" class="loading">產業地圖載入中...</p>

    <section v-if="!loading && !error" class="map-shell">
      <div class="graph-pane">
        <div class="graph-legend">
          <template v-if="mapMode === 'structure'"><span><i class="up"></i>上游</span><span><i class="mid"></i>中游</span><span><i class="down"></i>下游</span></template>
          <template v-else><span><i class="flow-out"></i>流出</span><span><i class="flow-flat"></i>中性</span><span><i class="flow-in"></i>流入</span></template>
          <span class="muted">節點 {{ visibleSegments.length }} · 關係 {{ graphEdges.length }}</span>
        </div>
        <VueFlow
          v-if="graphNodes.length && !isMobile"
          class="industry-flow"
          :nodes="graphNodes"
          :edges="graphEdges"
          :fit-view-on-init="true"
          :min-zoom="0.25"
          :max-zoom="1.6"
          @node-click="onNodeClick"
          @edge-click="onEdgeClick"
        >
          <Background pattern-color="#d8d8de" :gap="24" />
          <Controls position="bottom-left" />
          <template #node-default="{ data }">
            <div :class="['segment-node', mapMode === 'structure' ? stageClass(data.segment.stage) : 'capital-node', { selected: data.segment.id === selectedSegmentId }]" :style="mapMode === 'capital' ? nodeFlowStyle(data.segment) : undefined">
              <span>{{ data.segment.stage }}</span>
              <strong>{{ data.segment.name }}</strong>
              <small v-if="mapMode === 'structure'">{{ data.segment.verified_stock_count || 0 }} 檔已覆核 · {{ chokeShort(data.segment.chokepoint) }}</small>
              <small v-else>{{ data.segment.stock_count || 0 }} 檔 · 強度 {{ fmtPct(data.segment.capital_flow?.flow_intensity_pct, 2) }}</small>
              <em v-if="mapMode === 'capital'" :class="tone(data.segment.capital_flow?.institutional_net_million)">{{ money(data.segment.capital_flow?.institutional_net_million) }}</em>
              <em v-else :class="['signal-badge', signalClass(data.segment.signal?.direction)]">{{ signalLabel(data.segment.signal?.direction) }}</em>
            </div>
          </template>
        </VueFlow>
        <div v-else class="empty-graph">目前篩選沒有相符環節。</div>
      </div>

      <aside class="detail-pane">
        <template v-if="selectedEdge">
          <button type="button" class="close-detail" title="關閉關係詳情" @click="selectedEdge = null"><X :size="16" /></button>
          <p class="eyebrow">TRANSMISSION PATH</p>
          <h3>{{ segmentName(selectedEdge.source) }} → {{ segmentName(selectedEdge.target) }}</h3>
          <p class="relation-type">{{ relationTypeLabel(selectedEdge.data?.relation?.type) }}</p>
          <div class="confidence-row"><span>關係信心</span><strong>{{ pct(selectedEdge.data?.relation?.confidence) }}</strong></div>
          <a v-if="selectedEdge.data?.event" class="edge-event" :href="selectedEdge.data.event.source_url" target="_blank" rel="noopener noreferrer">
            <strong>{{ eventLabel(selectedEdge.data.event.event_type) }}：{{ selectedEdge.data.event.title }}</strong>
            <span>{{ selectedEdge.data.event.effective_date }} · 觀察訊號</span>
          </a>
          <p class="muted small">這條邊代表供應投入方向，不等同價格必然同步。事件與議價力需共同判讀。</p>
        </template>

        <template v-else-if="selectedSegment">
          <p class="eyebrow">{{ selectedSegment.stage }} · {{ activeTopic?.name }}</p>
          <h3>{{ selectedSegment.name }}</h3>
          <div class="segment-meta">
            <span>{{ pricingLabel(selectedSegment.pricing_power_level) }}</span>
            <span :class="`choke-${selectedSegment.chokepoint?.level || 'insufficient'}`">{{ chokeLabel(selectedSegment.chokepoint?.level) }} {{ scoreText(selectedSegment.chokepoint?.score) }}</span>
            <span>{{ priceOutlookLabel(selectedSegment.chokepoint?.price_outlook) }}</span>
          </div>
          <p class="pricing-copy">{{ selectedSegment.pricing_logic || "尚無價格傳導說明。" }}</p>

          <section class="chokepoint-summary">
            <header>
              <div><span>供應鏈瓶頸判讀</span><strong>{{ chokeLabel(selectedSegment.chokepoint?.level) }}</strong></div>
              <div class="choke-score"><b>{{ selectedSegment.chokepoint?.score ?? "-" }}</b><small>信心 {{ pct(selectedSegment.chokepoint?.confidence) }}</small></div>
            </header>
            <div class="choke-components">
              <span>結構 <strong>{{ scoreText(selectedSegment.chokepoint?.structural_score) }}</strong></span>
              <span>週期 <strong :class="tone(selectedSegment.chokepoint?.cyclical_score)">{{ signedScore(selectedSegment.chokepoint?.cyclical_score) }}</strong></span>
              <span>價格 <strong>{{ priceOutlookLabel(selectedSegment.chokepoint?.price_outlook) }}</strong></span>
            </div>
            <div v-if="selectedSegment.chokepoint?.factors?.length" class="factor-list">
              <div v-for="factor in selectedSegment.chokepoint.factors" :key="factor.id">
                <span>{{ factor.label }}</span><i><b :style="{ width: `${Math.round(Number(factor.value || 0) * 100)}%` }"></b></i><strong>{{ Math.round(Number(factor.value || 0) * 100) }}</strong>
              </div>
            </div>
            <p v-if="selectedSegment.chokepoint?.factor_count" class="evidence-coverage">第一方證據覆蓋 {{ selectedSegment.chokepoint.supported_factor_count }}/{{ selectedSegment.chokepoint.factor_count }} 項結構因子</p>
            <div v-if="selectedSegment.chokepoint?.evidence?.length" class="choke-evidence">
              <p v-for="item in selectedSegment.chokepoint.evidence.slice(0, 3)" :key="item">{{ item }}</p>
            </div>
            <p v-else class="muted small">缺少結構化瓶頸因子或近期供需證據，暫不給分。</p>
            <div v-if="selectedSegment.chokepoint?.sources?.length" class="choke-sources">
              <a v-for="source in selectedSegment.chokepoint.sources.slice(0, 3)" :key="source.url" :href="source.url" target="_blank" rel="noopener noreferrer"><ExternalLink :size="12" />{{ source.title }}</a>
            </div>
          </section>

          <section :class="['signal-summary', signalClass(selectedSegment.signal?.direction)]">
            <header>
              <div><span>資料庫綜合訊號</span><strong>{{ signalLabel(selectedSegment.signal?.direction) }}</strong></div>
              <div class="signal-score"><b>{{ selectedSegment.signal?.score == null ? "-" : Math.round(selectedSegment.signal.score) }}</b><small>信心 {{ pct(selectedSegment.signal?.confidence) }}</small></div>
            </header>
            <div v-if="selectedSegment.signal?.drivers?.length" class="signal-drivers">
              <div v-for="driver in selectedSegment.signal.drivers.slice(0, 4)" :key="driver.id">
                <span>{{ driver.label }}</span>
                <strong :class="tone(driver.contribution)">{{ driverValue(driver) }}</strong>
              </div>
            </div>
            <p v-else>目前可用資料不足，尚未產生方向判斷。</p>
            <small>訊號由法人資金、價格動能、營收、海外龍頭與供需事件合成，只代表資料方向，不是投資建議。</small>
          </section>

          <div class="metric-grid">
            <div><span>營收 YoY 中位數</span><strong :class="tone(selectedSegment.metrics?.revenue_yoy_median)">{{ fmtPct(selectedSegment.metrics?.revenue_yoy_median) }}</strong></div>
            <div><span>台股 20 日動能</span><strong :class="tone(selectedSegment.metrics?.tw_momentum_20d)">{{ fmtPct(selectedSegment.metrics?.tw_momentum_20d) }}</strong></div>
            <div><span>近 5 日法人淨買</span><strong :class="tone(selectedSegment.capital_flow?.institutional_net_million)">{{ money(selectedSegment.capital_flow?.institutional_net_million) }}</strong></div>
            <div><span>資金／成交額</span><strong :class="tone(selectedSegment.capital_flow?.flow_intensity_pct)">{{ fmtPct(selectedSegment.capital_flow?.flow_intensity_pct, 2) }}</strong></div>
            <div><span>海外趨勢</span><strong>{{ trendLabel(selectedSegment.metrics?.leader_trend_summary) }}</strong></div>
            <div><span>資料日</span><strong>{{ selectedSegment.metrics?.date || "-" }}</strong></div>
          </div>

          <section class="detail-section">
            <div class="detail-title"><h4>台股公司與角色</h4><span>已覆核 {{ selectedSegment.verified_stock_count || 0 }} / 全部 {{ selectedSegment.mapped_stock_count || 0 }}<template v-if="selectedSegment.candidate_stock_count">（候選 {{ selectedSegment.candidate_stock_count }}）</template></span></div>
            <div v-if="selectedSegment.stocks?.length" class="company-list">
              <button v-for="stock in selectedSegment.stocks" :key="stock.stock_id" type="button" :class="{ active: stock.stock_id === selectedStockId }" @click="selectedStockId = stock.stock_id">
                <strong>{{ stock.stock_id }} {{ stock.name }}</strong>
                <span>{{ stock.product_role || (stock.is_primary ? "主要環節" : "相關環節") }}</span>
                <em :class="stockVerified(stock) ? 'verified' : 'review'">{{ stockReviewLabel(stock) }}</em>
              </button>
            </div>
            <p v-else class="muted small">目前沒有已映射的台股。</p>
          </section>

          <section v-if="selectedStock" class="company-profile">
            <header>
              <div><p class="eyebrow">COMPANY PROFILE</p><h4>{{ selectedStock.stock_id }} {{ selectedStock.name }}</h4></div>
              <router-link :to="`/chart?stock_id=${selectedStock.stock_id}&auto=1`" title="開啟 K 線 AI"><LineChart :size="17" /><span>個股分析</span></router-link>
            </header>
            <strong class="positioning">{{ selectedStock.profile?.positioning || selectedStock.product_role || "業務定位待補" }}</strong>
            <p>{{ selectedStock.profile?.summary || "目前僅完成環節映射，公司業務概述仍待第一方資料覆核。" }}</p>
            <aside v-if="selectedStock.profile?.external_reference_summary" class="reference-summary">
              <strong>AI 產業地圖外部參考（未逐檔覆核）</strong>
              <p>{{ selectedStock.profile.external_reference_summary }}</p>
            </aside>
            <div v-if="selectedStock.profile?.external_reference_classifications?.length || selectedStock.profile?.reference_classifications?.length" class="reference-classifications">
              <small>AI 候選分類（不進入訊號）</small>
              <div><span v-for="item in (selectedStock.profile.external_reference_classifications || selectedStock.profile.reference_classifications)" :key="`${item.name}-${item.exposure}`">{{ item.name }}<em v-if="item.exposure">／{{ item.exposure }}</em></span></div>
            </div>
            <div v-if="selectedStock.profile?.tpex_reference_classifications?.length" class="reference-classifications">
              <small>TPEx 產業階層參考（不進入訊號）</small>
              <div><span v-for="item in selectedStock.profile.tpex_reference_classifications" :key="item.code">{{ item.path_label }}</span></div>
              <small v-if="selectedStock.profile.tpex_reference_more_count">另有 {{ selectedStock.profile.tpex_reference_more_count }} 項未展開</small>
            </div>
            <div v-if="selectedStock.profile?.products?.length" class="product-tags">
              <span v-for="product in selectedStock.profile.products" :key="product">{{ product }}</span>
            </div>
            <div v-if="selectedStock.themes?.length" class="theme-evidence">
              <div v-for="theme in selectedStock.themes" :key="theme.name">
                <span :class="themeStatusClass(theme.status)">{{ themeStatusLabel(theme.status) }}</span>
                <strong>{{ theme.name }}</strong>
                <p>{{ theme.note }}</p>
              </div>
            </div>
            <div class="source-links">
              <a v-for="source in selectedSources" :key="source.url" :href="source.url" target="_blank" rel="noopener noreferrer"><ExternalLink :size="13" />{{ source.title || "資料來源" }}</a>
              <span v-if="!selectedSources.length">尚待補充第一方證據</span>
            </div>
          </section>

          <section class="detail-section">
            <h4>近期價格與供需事件</h4>
            <div v-if="selectedSegment.events?.length" class="event-list">
              <a v-for="event in selectedSegment.events" :key="event.event_id" :href="event.source_url" target="_blank" rel="noopener noreferrer">
                <span :class="['event-direction', event.direction]">{{ eventLabel(event.event_type) }}</span>
                <strong>{{ event.title }}</strong>
                <small>{{ event.effective_date || formatDate(event.published_at) }} · 信心 {{ pct(event.confidence) }}<template v-if="event.is_stale"> · 已過期</template></small>
              </a>
            </div>
            <p v-else class="muted small">近 30 日沒有可稽核事件，不以「中性」代替資料不足。</p>
          </section>

          <section class="detail-section">
            <h4>海外指標</h4>
            <div class="leader-list">
              <template v-for="leader in selectedSegment.leaders || []" :key="leader.symbol">
                <router-link v-if="globalLeaderChartLink(leader)" :to="globalLeaderChartLink(leader)"><strong>{{ leader.name }}</strong>{{ leader.symbol }} · {{ leader.role }}<small>查看 K 線 →</small></router-link>
                <span v-else><strong>{{ leader.name }}</strong>{{ leader.symbol }} · {{ leader.role }}</span>
              </template>
            </div>
          </section>
        </template>
      </aside>
    </section>

    <section v-if="!loading && !error" class="mobile-stage-list">
      <div v-for="stage in ['上游', '中游', '下游']" :key="stage" class="stage-band">
        <h3>{{ stage }}</h3>
        <button v-for="segment in visibleSegments.filter((row) => row.stage === stage)" :key="segment.id" type="button" :class="{ active: segment.id === selectedSegmentId }" @click="selectSegment(segment.id)">
          <strong>{{ segment.name }}</strong><span>{{ mapMode === "capital" ? money(segment.capital_flow?.institutional_net_million) : signalLabel(segment.signal?.direction) }}</span>
        </button>
      </div>
    </section>

  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import dagre from "@dagrejs/dagre";
import { MarkerType, VueFlow } from "@vue-flow/core";
import { Background } from "@vue-flow/background";
import { Controls } from "@vue-flow/controls";
import { Clock, ExternalLink, Landmark, LineChart, Network, Search, X } from "@lucide/vue";
import "@vue-flow/core/dist/style.css";
import "@vue-flow/core/dist/theme-default.css";
import "@vue-flow/controls/dist/style.css";
import { cachedFetch, fetchJson } from "../stores/apiCache";

const route = useRoute();
const router = useRouter();
const loading = ref(true);
const error = ref("");
const mapData = ref(null);
const topicId = ref(String(route.query.topic || "networking-equipment"));
const query = ref("");
const stageFilter = ref("all");
const signalFilter = ref("all");
const freshOnly = ref(false);
const selectedSegmentId = ref(String(route.query.segment || ""));
const selectedStockId = ref(String(route.query.stock_id || ""));
const selectedEdge = ref(null);
const mapMode = ref("structure");
const isMobile = ref(false);

const topics = computed(() => mapData.value?.topics || []);
const activeTopic = computed(() => topics.value.find((item) => item.id === topicId.value) || topics.value[0] || null);
const segments = computed(() => mapData.value?.segments || []);
const segmentIndex = computed(() => Object.fromEntries(segments.value.map((item) => [item.id, item])));
const selectedSegment = computed(() => segmentIndex.value[selectedSegmentId.value] || visibleSegments.value[0] || null);
const selectedStock = computed(() => (selectedSegment.value?.stocks || []).find((item) => item.stock_id === selectedStockId.value) || selectedSegment.value?.stocks?.[0] || null);
const selectedSources = computed(() => {
  const rows = [...(selectedStock.value?.sources || []), ...(selectedStock.value?.profile?.sources || [])];
  const seen = new Set();
  return rows.filter((item) => item?.url && !seen.has(item.url) && seen.add(item.url));
});

function freshEvents(segment) {
  return (segment?.events || []).filter((event) => !event.is_stale);
}

const visibleSegments = computed(() => {
  const topic = activeTopic.value;
  const q = query.value.toLowerCase();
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
    const hay = [segment.id, segment.name, ...(segment.stocks || []).flatMap((stock) => [stock.stock_id, stock.name])].join(" ").toLowerCase();
    return hay.includes(q);
  });
});

function layoutGraph(nodes, edges) {
  const graph = new dagre.graphlib.Graph().setDefaultEdgeLabel(() => ({}));
  graph.setGraph({ rankdir: "LR", ranksep: 105, nodesep: 38, marginx: 30, marginy: 30 });
  nodes.forEach((node) => graph.setNode(node.id, { width: 190, height: 92 }));
  edges.forEach((edge) => graph.setEdge(edge.source, edge.target));
  dagre.layout(graph);
  return nodes.map((node) => {
    const position = graph.node(node.id);
    return { ...node, position: { x: position.x - 95, y: position.y - 46 } };
  });
}

const graphEdges = computed(() => {
  const allowed = new Set(visibleSegments.value.map((item) => item.id));
  return (mapData.value?.relations || [])
    .filter((relation) => allowed.has(relation.source) && allowed.has(relation.target))
    .map((relation) => {
      const event = freshEvents(segmentIndex.value[relation.source])[0];
      const stroke = event?.direction === "up" ? "#c86b18" : event?.direction === "down" ? "#268b55" : "#9a9aa1";
      return {
        id: relation.id || `${relation.source}-${relation.target}`,
        source: relation.source,
        target: relation.target,
        data: { relation, event },
        markerEnd: { type: MarkerType.ArrowClosed, color: stroke },
        animated: Boolean(event),
        style: { stroke, strokeWidth: event ? 2.2 : 1.5 },
      };
    });
});
const graphNodes = computed(() => layoutGraph(
  visibleSegments.value.map((segment) => ({ id: segment.id, data: { segment }, position: { x: 0, y: 0 } })),
  graphEdges.value
));

function selectSegment(id) {
  selectedSegmentId.value = String(id || "");
  selectedStockId.value = "";
  selectedEdge.value = null;
  router.replace({ query: { ...route.query, topic: topicId.value, segment: selectedSegmentId.value || undefined } });
}
function onNodeClick({ node }) { selectSegment(node.id); }
function onEdgeClick({ edge }) { selectedEdge.value = edge; }
function applyTopic() {
  const roots = activeTopic.value?.root_segment_ids || [];
  selectedSegmentId.value = roots.find((id) => segmentIndex.value[id]) || "";
  selectedEdge.value = null;
  router.replace({ query: { topic: topicId.value, segment: selectedSegmentId.value || undefined } });
}

function stageClass(stage) { return stage === "上游" ? "upstream" : stage === "下游" ? "downstream" : "midstream"; }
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
  }[value] || "產業關係");
}
function eventLabel(value) { return ({ price_increase: "漲價", price_decrease: "降價", shortage: "缺貨", capacity_expansion: "擴產", inventory_adjustment: "庫存", demand_signal: "需求" }[value] || "事件"); }
function trendLabel(value) { return ({ bullish: "偏多", bearish: "偏空", neutral: "中性", pending: "待更新" }[value] || "資料不足"); }
function signalLabel(value) { return ({ bullish: "綜合偏多", bearish: "綜合偏空", mixed: "多空分歧", neutral: "方向中性", insufficient: "資料不足" }[value] || "資料不足"); }
function signalClass(value) { return `signal-${value || "insufficient"}`; }
function chokeLabel(value) { return ({ critical: "關鍵瓶頸", high: "高瓶頸", watch: "持續觀察", low: "低瓶頸", insufficient: "證據不足" }[value] || "證據不足"); }
function priceOutlookLabel(value) { return ({ rising: "價格壓力升高", easing: "供應壓力緩解", latent: "結構瓶頸潛伏", balanced: "供需大致平衡", insufficient: "價格證據不足" }[value] || "價格證據不足"); }
function scoreText(value) { return value == null ? "-" : String(Math.round(Number(value))); }
function signedScore(value) { return value == null ? "-" : `${Number(value) > 0 ? "+" : ""}${Number(value).toFixed(1)}`; }
function chokeShort(value) { return value?.score == null ? "瓶頸待證" : `瓶頸 ${Math.round(Number(value.score))}`; }
function stockVerified(stock) {
  return Number(stock?.confidence || 0) >= 0.8
    && String(stock?.review_status || "").startsWith("verified")
    && Array.isArray(stock?.sources)
    && stock.sources.some((source) => source?.url);
}
function stockReviewLabel(stock) {
  if (stockVerified(stock)) return "已覆核";
  if (stock?.source === "aistockmap_reference" || stock?.review_status === "external_unverified") return "外部候選";
  return "待補證據";
}
function segmentName(id) { return segmentIndex.value[id]?.name || id || ""; }
function tone(value) { return Number(value) > 0 ? "positive" : Number(value) < 0 ? "negative" : ""; }
function globalLeaderChartLink(leader) {
  const symbol = String(leader?.symbol || "").trim();
  const market = String(leader?.market || "").toUpperCase();
  if (!symbol || market === "TW" || market === "COMEX") return "";
  return `/chart?stock_id=${encodeURIComponent(symbol)}&auto=1`;
}
function fmtPct(value, digits = 1) { return value == null ? "-" : `${Number(value) >= 0 ? "+" : ""}${Number(value).toFixed(digits)}%`; }
function pct(value) { return `${Math.round(Number(value || 0) * 100)}%`; }
function formatDate(value) { return String(value || "").slice(0, 10) || "-"; }
function money(value) {
  if (value == null) return "-";
  const n = Number(value);
  const sign = n > 0 ? "+" : "";
  return Math.abs(n) >= 100
    ? `${sign}${(n / 100).toFixed(1)} 億`
    : `${sign}${n.toLocaleString("zh-TW", { maximumFractionDigits: 1 })} 百萬`;
}
function nodeFlowStyle(segment) {
  const score = Number(segment.capital_flow?.heat_score || 0);
  const strength = Math.min(1, Math.abs(score) / 80);
  if (score > 0) return { "--node-flow-bg": `rgba(207, 65, 57, ${0.07 + strength * 0.2})`, "--node-flow-border": `rgba(184, 52, 48, ${0.3 + strength * 0.45})` };
  if (score < 0) return { "--node-flow-bg": `rgba(31, 134, 112, ${0.06 + strength * 0.18})`, "--node-flow-border": `rgba(24, 118, 99, ${0.28 + strength * 0.42})` };
  return { "--node-flow-bg": "#f5f5f2", "--node-flow-border": "#cfd1ce" };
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

watch(visibleSegments, (rows) => {
  if (!rows.some((row) => row.id === selectedSegmentId.value)) selectedSegmentId.value = rows[0]?.id || "";
});
watch(selectedSegment, (segment) => {
  if (!(segment?.stocks || []).some((item) => item.stock_id === selectedStockId.value)) {
    selectedStockId.value = segment?.stocks?.[0]?.stock_id || "";
  }
});

function syncViewport() { isMobile.value = window.innerWidth <= 760; }

onMounted(async () => {
  syncViewport();
  window.addEventListener("resize", syncViewport);
  try {
    mapData.value = await cachedFetch("/api/market/supply-chain-map", () => fetchJson("/api/market/supply-chain-map"));
    if (!topics.value.some((topic) => topic.id === topicId.value)) topicId.value = topics.value[0]?.id || "";
    if (!selectedSegmentId.value && route.query.stock_id) {
      selectedSegmentId.value = segments.value.find((segment) =>
        (segment.stocks || []).some((stock) => String(stock.stock_id) === String(route.query.stock_id))
      )?.id || "";
    }
    const requestedSegment = segmentIndex.value[selectedSegmentId.value];
    if (requestedSegment && !(requestedSegment.topic_ids || []).includes(topicId.value)) {
      topicId.value = requestedSegment.topic_ids?.[0] || topicId.value;
    }
    if (!selectedSegmentId.value) applyTopic();
  } catch (event) {
    error.value = event?.message || "產業地圖載入失敗";
  } finally {
    loading.value = false;
  }
});
onBeforeUnmount(() => window.removeEventListener("resize", syncViewport));
</script>

<style scoped>
.industry-map-page { min-width: 0; }
.map-header { display: flex; justify-content: space-between; align-items: flex-end; gap: 1rem; margin-bottom: 1rem; }
.map-header h2 { margin: 0.1rem 0 0.3rem; font-size: 1.65rem; letter-spacing: 0; }
.header-actions { display: flex; align-items: center; gap: 0.8rem; }
.view-switch { display: flex; padding: 3px; border: 1px solid var(--border); border-radius: 6px; background: var(--panel); }
.view-switch button { display: flex; align-items: center; gap: 0.3rem; min-height: 29px; padding: 0.25rem 0.55rem; border-radius: 4px; background: transparent; color: var(--muted); font-size: 0.68rem; }
.view-switch button.active { background: var(--card); color: var(--text); box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
.freshness { display: flex; align-items: center; gap: 0.35rem; color: var(--muted); font-size: 0.78rem; }
.map-toolbar { display: flex; align-items: end; gap: 0.75rem; flex-wrap: wrap; margin-bottom: 1rem; padding: 0.8rem 0; border-block: 1px solid var(--border); }
.map-toolbar label { display: grid; gap: 0.3rem; color: var(--muted); font-size: 0.72rem; font-weight: 700; }
.map-toolbar select { min-width: 130px; }
.map-search { position: relative; flex: 1; min-width: 220px; }
.map-search svg { position: absolute; left: 0.65rem; bottom: 0.58rem; color: var(--muted); }
.map-search input { width: 100%; padding-left: 2rem; }
.check-filter { display: flex !important; grid-auto-flow: column; align-items: center; padding-bottom: 0.55rem; }
.check-filter input { width: auto; }
.map-shell { display: grid; grid-template-columns: minmax(0, 1fr) 350px; min-height: 680px; border: 1px solid var(--border); background: var(--card); }
.graph-pane { min-width: 0; position: relative; border-right: 1px solid var(--border); }
.graph-legend { position: absolute; z-index: 5; top: 0.7rem; left: 0.8rem; right: 0.8rem; display: flex; gap: 0.8rem; align-items: center; padding: 0.35rem 0.5rem; background: rgba(255,255,255,0.9); font-size: 0.72rem; }
.graph-legend span { display: flex; align-items: center; gap: 0.3rem; }
.graph-legend .muted { margin-left: auto; }
.graph-legend i { width: 9px; height: 9px; border-radius: 2px; }
.graph-legend .up { background: #168a4a; }.graph-legend .mid { background: #2875c7; }.graph-legend .down { background: #b96818; }
.graph-legend .flow-out { background: #4f9d8a; }.graph-legend .flow-flat { background: #d8d9d5; }.graph-legend .flow-in { background: #d35a53; }
.industry-flow { height: 680px; background: #fbfbfc; }
.segment-node { width: 190px; min-height: 88px; display: grid; gap: 0.24rem; padding: 0.65rem; border: 1px solid; border-radius: 6px; background: #fff; box-shadow: 0 2px 9px rgba(0,0,0,0.06); }
.segment-node span { font-size: 0.62rem; font-weight: 800; }.segment-node strong { font-size: 0.86rem; }.segment-node small { color: var(--muted); font-size: 0.66rem; }
.segment-node em { justify-self: start; padding: 0.1rem 0.3rem; border-radius: 3px; background: var(--warn-weak); color: var(--warn); font-size: 0.6rem; font-style: normal; }
.segment-node em.signal-badge.signal-bullish { background: #f8dedb; color: #a82e2a; }.segment-node em.signal-badge.signal-bearish { background: #dceee9; color: #187663; }.segment-node em.signal-badge.signal-mixed { background: #faead0; color: #8f570d; }.segment-node em.signal-badge.signal-neutral, .segment-node em.signal-badge.signal-insufficient { background: #ececea; color: #707276; }
.segment-node.upstream { border-color: #52a875; }.segment-node.midstream { border-color: #669bd2; }.segment-node.downstream { border-color: #ce985f; }
.segment-node.capital-node { border-color: var(--node-flow-border); background: var(--node-flow-bg); }
.segment-node.capital-node em { background: rgba(255,255,255,0.62); color: var(--text-2); }.segment-node.capital-node em.positive { color: #ad322d; }.segment-node.capital-node em.negative { color: #187862; }
.segment-node.selected { outline: 3px solid var(--accent-weak); border-color: var(--accent); }
.detail-pane { position: relative; overflow: auto; max-height: 680px; padding: 1.1rem; }
.detail-pane h3 { margin: 0.15rem 0 0.55rem; font-size: 1.25rem; letter-spacing: 0; }
.close-detail { position: absolute; right: 0.7rem; top: 0.7rem; width: 1.7rem; height: 1.7rem; padding: 0; border-radius: 4px; background: var(--panel); color: var(--text); }
.segment-meta { display: flex; gap: 0.35rem; flex-wrap: wrap; }.segment-meta span, .relation-type { padding: 0.2rem 0.4rem; border-radius: 4px; background: var(--panel); color: var(--text-2); font-size: 0.7rem; }
.pricing-copy { margin: 0.75rem 0; color: var(--text-2); font-size: 0.8rem; line-height: 1.55; }
.segment-meta .choke-critical { background: #f8d9d5; color: #9f2f2b; }.segment-meta .choke-high { background: #fae8d0; color: #8d560e; }.segment-meta .choke-watch { background: #e8edf4; color: #405d7a; }.segment-meta .choke-low { background: #dfeee8; color: #236a59; }
.chokepoint-summary { margin: 0.75rem 0; padding: 0.75rem; border: 1px solid #d8d3c7; border-left: 4px solid #b07a2e; border-radius: 5px; background: #fcfaf5; }
.chokepoint-summary header { display: flex; justify-content: space-between; align-items: center; gap: 0.6rem; }.chokepoint-summary header > div:first-child { display: grid; gap: 0.15rem; }.chokepoint-summary header span { color: var(--muted); font-size: 0.6rem; }.chokepoint-summary header strong { font-size: 0.86rem; }
.choke-score { display: grid; justify-items: end; }.choke-score b { font-size: 1.15rem; }.choke-score small { color: var(--muted); font-size: 0.58rem; }
.choke-components { display: grid; grid-template-columns: repeat(3, 1fr); gap: 0.35rem; margin: 0.55rem 0; }.choke-components span { display: grid; gap: 0.12rem; padding-top: 0.35rem; border-top: 1px solid #ddd7ca; color: var(--muted); font-size: 0.58rem; }.choke-components strong { color: var(--text); font-size: 0.68rem; }
.factor-list { display: grid; gap: 0.32rem; }.factor-list > div { display: grid; grid-template-columns: 108px 1fr 22px; align-items: center; gap: 0.4rem; }.factor-list span, .factor-list strong { font-size: 0.6rem; }.factor-list span { color: var(--text-2); }.factor-list strong { text-align: right; }.factor-list i { height: 5px; overflow: hidden; border-radius: 3px; background: #e4e0d7; }.factor-list b { display: block; height: 100%; border-radius: inherit; background: #b07a2e; }
.evidence-coverage { margin: 0.5rem 0 0; color: var(--muted); font-size: 0.58rem; }
.choke-evidence { display: grid; gap: 0.25rem; margin-top: 0.55rem; padding-top: 0.5rem; border-top: 1px solid #ddd7ca; }.choke-evidence p { margin: 0; color: var(--text-2); font-size: 0.62rem; line-height: 1.45; }.choke-evidence p::before { content: "· "; color: #9a681f; }
.choke-sources { display: grid; gap: 0.28rem; margin-top: 0.55rem; padding-top: 0.5rem; border-top: 1px solid #ddd7ca; }.choke-sources a { display: flex; align-items: flex-start; gap: 0.28rem; color: var(--accent); font-size: 0.6rem; line-height: 1.35; text-decoration: none; }
.signal-summary { margin: 0.75rem 0; padding: 0.7rem; border: 1px solid var(--border); border-left: 4px solid #92979a; border-radius: 5px; background: #f7f7f5; }.signal-summary.signal-bullish { border-left-color: #c8443d; background: #fff7f6; }.signal-summary.signal-bearish { border-left-color: #23836e; background: #f4fbf9; }.signal-summary.signal-mixed { border-left-color: #c28125; background: #fffaf2; }
.signal-summary header { display: flex; justify-content: space-between; align-items: center; gap: 0.6rem; }.signal-summary header > div:first-child { display: grid; gap: 0.15rem; }.signal-summary header span { color: var(--muted); font-size: 0.6rem; }.signal-summary header strong { font-size: 0.88rem; }.signal-score { display: grid; justify-items: end; }.signal-score b { font-size: 1.15rem; }.signal-score small, .signal-summary > small { color: var(--muted); font-size: 0.58rem; }
.signal-drivers { display: grid; grid-template-columns: 1fr 1fr; gap: 0.35rem; margin: 0.55rem 0; }.signal-drivers div { display: grid; gap: 0.12rem; padding-top: 0.35rem; border-top: 1px solid var(--border); }.signal-drivers span { color: var(--muted); font-size: 0.57rem; }.signal-drivers strong { font-size: 0.68rem; }.signal-summary > p { margin: 0.5rem 0; color: var(--muted); font-size: 0.68rem; }
.metric-grid { display: grid; grid-template-columns: 1fr 1fr; border-block: 1px solid var(--border); }
.metric-grid div { display: grid; gap: 0.2rem; padding: 0.65rem 0.35rem; }.metric-grid span { color: var(--muted); font-size: 0.64rem; }.metric-grid strong { font-size: 0.82rem; }
.detail-section { padding-top: 0.9rem; }.detail-section h4 { margin: 0 0 0.5rem; font-size: 0.82rem; }
.detail-title { display: flex; align-items: baseline; justify-content: space-between; gap: 0.5rem; }.detail-title span { color: var(--muted); font-size: 0.62rem; }
.company-list, .event-list, .leader-list { display: grid; gap: 0.4rem; }
.company-list button, .event-list a { display: grid; grid-template-columns: 1fr auto; gap: 0.18rem 0.4rem; padding: 0.5rem; border: 1px solid var(--border); border-radius: 5px; background: var(--card); color: var(--text); text-align: left; text-decoration: none; }
.company-list button:hover, .company-list button.active, .event-list a:hover { border-color: var(--accent); background: var(--accent-weak); }.company-list strong, .event-list strong { font-size: 0.75rem; }.company-list span, .event-list small { color: var(--muted); font-size: 0.64rem; }
.company-list em { grid-column: 2; grid-row: 1 / span 2; align-self: center; font-size: 0.58rem; font-style: normal; }.company-list em.verified { color: var(--positive); }.company-list em.review { color: var(--warn); }
.event-list a { grid-template-columns: auto 1fr; }.event-list small { grid-column: 2; }.event-direction { align-self: start; padding: 0.12rem 0.3rem; border-radius: 3px; background: var(--warn-weak); color: var(--warn); font-size: 0.58rem; }
.event-direction.down { background: var(--positive-weak); color: var(--positive); }
.leader-list span, .leader-list a { display: grid; padding-bottom: 0.4rem; border-bottom: 1px solid var(--border); color: var(--muted); font-size: 0.65rem; text-decoration: none; }.leader-list strong { color: var(--text); font-size: 0.75rem; }.leader-list a:hover strong, .leader-list a small { color: var(--accent); }
.company-profile { margin-top: 0.9rem; padding: 0.8rem 0; border-block: 1px solid var(--border-strong); }
.company-profile header { display: flex; justify-content: space-between; align-items: center; gap: 0.6rem; }.company-profile header h4 { margin: 0.14rem 0 0; font-size: 0.92rem; }.company-profile header a { display: flex; align-items: center; gap: 0.25rem; padding: 0.38rem 0.48rem; border: 1px solid var(--accent); border-radius: 4px; color: var(--accent); font-size: 0.66rem; font-weight: 700; text-decoration: none; }
.company-profile .positioning { display: block; margin-top: 0.65rem; color: #1d637a; font-size: 0.76rem; }.company-profile > p { margin: 0.35rem 0 0.55rem; color: var(--text-2); font-size: 0.72rem; line-height: 1.55; }
.reference-summary { margin: .55rem 0; padding: .5rem .6rem; border-left: 3px solid var(--warn); background: var(--warn-weak); }.reference-summary strong { color: var(--warn); font-size: .64rem; }.reference-summary p { margin: .3rem 0 0; color: var(--text-2); font-size: .66rem; line-height: 1.5; }
.reference-classifications { margin: .55rem 0; }.reference-classifications > small { color: var(--muted); font-size: .58rem; font-weight: 700; }.reference-classifications > div { display: flex; flex-wrap: wrap; gap: .25rem; margin-top: .3rem; }.reference-classifications span { padding: .16rem .32rem; border: 1px dashed var(--warn); color: var(--text-2); font-size: .58rem; }.reference-classifications em { color: var(--muted); font-size: .55rem; font-style: normal; }
.product-tags { display: flex; flex-wrap: wrap; gap: 0.28rem; }.product-tags span { padding: 0.18rem 0.34rem; border-radius: 3px; background: #edf1f2; color: #4c5b61; font-size: 0.6rem; }
.theme-evidence { display: grid; gap: 0.45rem; margin-top: 0.65rem; }.theme-evidence > div { display: grid; grid-template-columns: auto 1fr; gap: 0.15rem 0.35rem; padding-left: 0.5rem; border-left: 3px solid #4d8798; }.theme-evidence span { align-self: start; padding: 0.12rem 0.28rem; border-radius: 3px; background: #dfeff1; color: #236475; font-size: 0.55rem; font-weight: 700; }.theme-evidence span.watch { background: #faead0; color: #925608; }.theme-evidence strong { font-size: 0.7rem; }.theme-evidence p { grid-column: 1 / -1; margin: 0; color: var(--muted); font-size: 0.62rem; line-height: 1.45; }
.source-links { display: grid; gap: 0.3rem; margin-top: 0.7rem; }.source-links a { display: flex; align-items: flex-start; gap: 0.28rem; color: var(--accent); font-size: 0.62rem; text-decoration: none; }.source-links span { color: var(--warn); font-size: 0.62rem; }
.confidence-row { display: flex; justify-content: space-between; padding: 0.7rem 0; border-bottom: 1px solid var(--border); font-size: 0.8rem; }
.edge-event { display: grid; gap: 0.2rem; margin-top: 0.7rem; padding: 0.6rem; border-left: 3px solid var(--warn); background: var(--warn-weak); color: var(--text); text-decoration: none; }
.edge-event strong { font-size: 0.75rem; }.edge-event span { color: var(--muted); font-size: 0.65rem; }
.empty-graph { display: grid; place-items: center; height: 680px; color: var(--muted); }
.mobile-stage-list { display: none; }

@media (max-width: 760px) {
  .map-header { align-items: flex-start; flex-direction: column; }.header-actions { width: 100%; justify-content: space-between; }.map-toolbar { align-items: stretch; }.map-toolbar label { flex: 1 1 140px; }.check-filter { padding: 0; }
  .map-shell { display: block; min-height: 0; }.graph-pane { display: none; }.detail-pane { max-height: none; border: 1px solid var(--border); }
  .mobile-stage-list { display: grid; gap: 0.8rem; margin-top: 0.8rem; }.stage-band { border-top: 2px solid var(--border-strong); }.stage-band h3 { font-size: 0.86rem; }
  .stage-band button { display: flex; justify-content: space-between; width: 100%; margin-bottom: 0.35rem; padding: 0.55rem; border-radius: 5px; background: var(--card); color: var(--text); border: 1px solid var(--border); }.stage-band button.active { border-color: var(--accent); background: var(--accent-weak); }.stage-band span { color: var(--muted); }
}
</style>
