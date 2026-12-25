<template>
  <div class="home-page">
    <header class="home-header">
      <div>
        <p class="eyebrow">TAIWAN MARKET INTELLIGENCE</p>
        <h2>先看資金，再找機會</h2>
        <p>把產業資金、籌碼訊號與個股分析放在同一個工作入口。</p>
      </div>
      <div class="market-status">
        <span :class="['status-dot', marketStatusClass]"></span>
        <div><strong>{{ marketStatusTitle }}</strong><small>{{ asOfLabel }}</small></div>
      </div>
    </header>

    <section class="stock-jump" aria-label="個股快速搜尋">
      <Search :size="20" />
      <div>
        <strong>快速開啟個股全貌</strong>
        <span>支援股票代號、完整或部分名稱</span>
      </div>
      <StockSearch v-model="stockId" input-id="home-stock-search" placeholder="例如：2330、台積、群創" @submit="openStock" />
    </section>

    <section class="capital-section">
      <div class="section-heading">
        <div>
          <p class="eyebrow">CAPITAL RADAR</p>
          <h3>產業資金熱力圖</h3>
          <p>近 5 個交易日三大法人淨買金額，搭配成交額強度與 20 日動能。</p>
        </div>
        <div class="metric-switch" role="group" aria-label="熱力圖指標">
          <button :class="{ active: heatMetric === 'flow' }" type="button" @click="heatMetric = 'flow'">法人資金</button>
          <button :class="{ active: heatMetric === 'momentum' }" type="button" @click="heatMetric = 'momentum'">價格動能</button>
        </div>
      </div>

      <div v-if="error" class="state-message"><AlertTriangle :size="20" />{{ error }}</div>
      <div v-else-if="loading" class="heatmap-skeleton" aria-label="熱力圖載入中"><span v-for="n in 10" :key="n"></span></div>
      <div v-else class="capital-layout">
        <div class="heatmap-wrap">
          <div class="heatmap-legend">
            <span><i class="outflow"></i>資金流出／動能弱</span>
            <span><i class="neutral"></i>中性</span>
            <span><i class="inflow"></i>資金流入／動能強</span>
          </div>
          <div class="heatmap-grid">
            <button
              v-for="(segment, index) in heatSegments"
              :key="segment.id"
              type="button"
              :class="['heat-tile', { lead: index < 2 }]"
              :style="heatStyle(segment)"
              @click="openSegment(segment)"
            >
              <span>{{ segment.stage }} · {{ segment.stock_count || 0 }} 檔</span>
              <strong>{{ segment.name }}</strong>
              <b :class="tone(heatValue(segment))">{{ heatMetric === "flow" ? money(segment.capital_flow?.institutional_net_million) : percent(segment.metrics?.tw_momentum_20d) }}</b>
              <small v-if="heatMetric === 'flow'">成交額占比 {{ percent(segment.capital_flow?.flow_intensity_pct, 2) }}</small>
              <small v-else>法人 {{ money(segment.capital_flow?.institutional_net_million) }}</small>
            </button>
          </div>
          <p class="method-note"><Info :size="14" />同一家公司可屬多個經覆核環節，因此此圖用於比較題材資金方向，不等同全市場資金加總。</p>
        </div>

        <aside class="flow-ranking">
          <div class="ranking-head"><h4>資金集中排行</h4><span>{{ capitalDate }}</span></div>
          <button v-for="(segment, index) in flowLeaders" :key="segment.id" type="button" @click="openSegment(segment)">
            <em>{{ String(index + 1).padStart(2, "0") }}</em>
            <span><strong>{{ segment.name }}</strong><small>{{ segment.stock_count || 0 }} 檔 · 強度 {{ percent(segment.capital_flow?.flow_intensity_pct, 2) }}</small></span>
            <b :class="tone(segment.capital_flow?.institutional_net_million)">{{ money(segment.capital_flow?.institutional_net_million, true) }}</b>
          </button>
          <router-link class="map-link" to="/industry-map"><Network :size="17" />打開完整產業地圖<ArrowRight :size="16" /></router-link>
        </aside>
      </div>
    </section>

    <section class="tool-section">
      <div class="section-heading compact">
        <div><p class="eyebrow">WORKSPACE</p><h3>從問題直接進入工具</h3></div>
      </div>
      <div class="tool-groups">
        <div v-for="group in toolGroups" :key="group.title" class="tool-group">
          <header><component :is="group.icon" :size="20" /><div><h4>{{ group.title }}</h4><p>{{ group.subtitle }}</p></div></header>
          <router-link v-for="tool in group.items" :key="tool.to" :to="tool.to">
            <component :is="tool.icon" :size="18" />
            <span><strong>{{ tool.name }}</strong><small>{{ tool.description }}</small></span>
            <ChevronRight :size="17" />
          </router-link>
        </div>
      </div>
    </section>

    <section v-if="signals.length" class="signal-section">
      <div class="section-heading compact">
        <div><p class="eyebrow">TODAY'S WATCH</p><h3>今日系統訊號</h3></div>
        <router-link to="/dashboard">查看全部 <ArrowRight :size="15" /></router-link>
      </div>
      <div class="signal-row">
        <router-link v-for="item in signals" :key="`${item.kind}-${item.stock_id}`" :to="`/chart?stock_id=${item.stock_id}&auto=1`">
          <span :class="['signal-mark', item.tone]">{{ item.label }}</span>
          <strong>{{ item.stock_id }} {{ item.name || "" }}</strong>
          <small>{{ item.note }}</small>
        </router-link>
      </div>
    </section>
  </div>
</template>

<script setup>
import { computed, markRaw, onMounted, ref, shallowRef } from "vue";
import { useRouter } from "vue-router";
import {
  AlertTriangle, ArrowRight, BookOpenCheck, Bot, BriefcaseBusiness, ChevronRight,
  CircleDollarSign, Crosshair, Info, Layers3, LineChart, ListFilter, Network, Radar, Radio, Search,
  ShieldAlert, Star, UsersRound,
} from "@lucide/vue";
import StockSearch from "../components/StockSearch.vue";
import { cachedFetch, fetchJson, fetchStaticManifest } from "../stores/apiCache";
import { taipeiCalendarAgeDays } from "../utils/intradayBoard";

const router = useRouter();
const loading = ref(true);
const error = ref("");
const mapData = shallowRef(null);
const dashboard = shallowRef(null);
const manifest = shallowRef(null);
const stockId = ref("");
const heatMetric = ref("flow");

const toolGroups = [
  {
    title: "找出機會", subtitle: "從全市場訊號快速縮小範圍", icon: markRaw(Radar),
    items: [
      { to: "/intraday", name: "盤中速覽", description: "上櫃盤中排行與延遲行情入口", icon: markRaw(Radio) },
      { to: "/rising", name: "飆風向上股", description: "量價與籌碼同步轉強", icon: markRaw(LineChart) },
      { to: "/pattern-rankings", name: "技術型態排行", description: "日線與週線型態掃描", icon: markRaw(ListFilter) },
      { to: "/seven-factors", name: "七因子模型", description: "多維度交叉驗證", icon: markRaw(BookOpenCheck) },
    ],
  },
  {
    title: "判讀籌碼", subtitle: "辨識法人、分點與 ETF 動向", icon: markRaw(UsersRound),
    items: [
      { to: "/key-branch", name: "關鍵分點", description: "追蹤主力成本與角力", icon: markRaw(Crosshair) },
      { to: "/etf-flow", name: "ETF 工作台", description: "盤面排序、配息、績效與持股比較", icon: markRaw(BriefcaseBusiness) },
      { to: "/high-risk", name: "高風險警示", description: "辨認拉高出貨與賣壓", icon: markRaw(ShieldAlert) },
    ],
  },
  {
    title: "建立觀點", subtitle: "整合產業、估值與個股全貌", icon: markRaw(Layers3),
    items: [
      { to: "/chart", name: "K 線 AI", description: "技術、籌碼與基本面", icon: markRaw(Bot) },
      { to: "/valuation", name: "估值表", description: "多模型前瞻 EPS 與估值帶", icon: markRaw(CircleDollarSign) },
      { to: "/industry-map", name: "產業地圖", description: "供應鏈、證據與價格傳導", icon: markRaw(Network) },
      { to: "/watchlist", name: "自選股", description: "持續追蹤與快速建倉", icon: markRaw(Star) },
    ],
  },
];

const segments = computed(() => (mapData.value?.segments || []).filter((item) => item.stock_count > 0));
const heatSegments = computed(() => [...segments.value]
  .sort((a, b) => Math.abs(heatValue(b)) - Math.abs(heatValue(a)))
  .slice(0, 14));
const flowLeaders = computed(() => [...segments.value]
  .filter((item) => item.capital_flow?.data_status === "ok")
  .sort((a, b) => Number(b.capital_flow?.institutional_net_million || 0) - Number(a.capital_flow?.institutional_net_million || 0))
  .slice(0, 7));
const capitalDate = computed(() => flowLeaders.value[0]?.capital_flow?.as_of || "-");
const manifestFullDate = computed(() => String(manifest.value?.production_freshness?.target_date || manifest.value?.as_of || "").slice(0, 10));
const manifestKlineDate = computed(() => String(manifest.value?.incremental_updates?.kline?.as_of || "").slice(0, 10));
const effectiveDataDate = computed(() => {
  const candidates = [manifestKlineDate.value, manifestFullDate.value, capitalDate.value !== "-" ? capitalDate.value : ""]
    .filter((d) => /^\d{4}-\d{2}-\d{2}$/.test(d));
  return candidates.sort().slice(-1)[0] || "";
});
const dataAgeDays = computed(() => taipeiCalendarAgeDays(effectiveDataDate.value));
const isDataStale = computed(() => dataAgeDays.value != null && dataAgeDays.value > 3);
const marketStatusClass = computed(() => {
  if (loading.value || error.value) return "";
  return isDataStale.value ? "stale" : "ready";
});
const marketStatusTitle = computed(() => {
  if (loading.value) return "同步中";
  if (error.value) return "資料異常";
  if (isDataStale.value) return "盤後資料待更新";
  return "盤後資料就緒";
});
const asOfLabel = computed(() => {
  if (!effectiveDataDate.value) return "等待盤後排程";
  if (manifestKlineDate.value && manifestFullDate.value && manifestKlineDate.value > manifestFullDate.value) {
    return `K 線 ${manifestKlineDate.value} · 全站 ${manifestFullDate.value}`;
  }
  const staleSuffix = isDataStale.value ? `（已間隔 ${dataAgeDays.value} 天）` : "";
  return `資料日 ${effectiveDataDate.value}${staleSuffix}`;
});
const signals = computed(() => {
  const rising = (dashboard.value?.rising_storm || []).slice(0, 2).map((item) => ({ ...item, kind: "rising", label: "量價轉強", tone: "hot", note: "飆風向上候選" }));
  const swing = (dashboard.value?.swing_main || []).slice(0, 2).map((item) => ({ ...item, kind: "swing", label: "主力波段", tone: "focus", note: "近 20 日籌碼集中" }));
  const risk = (dashboard.value?.high_risk || []).slice(0, 1).map((item) => ({ ...item, kind: "risk", label: "風險", tone: "risk", note: "留意出貨壓力" }));
  return [...rising, ...swing, ...risk];
});

function finite(value) {
  if (value == null || value === "" || typeof value === "boolean") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}
function heatValue(segment) {
  const raw = heatMetric.value === "flow" ? segment.capital_flow?.heat_score : segment.metrics?.tw_momentum_20d;
  return finite(raw) ?? 0;
}
function heatStyle(segment) {
  const value = heatValue(segment);
  const strength = Math.min(1, Math.abs(value) / (heatMetric.value === "flow" ? 80 : 20));
  if (value > 0) return { "--tile-bg": `rgba(207, 65, 57, ${0.06 + strength * 0.18})`, "--tile-border": `rgba(184, 52, 48, ${0.22 + strength * 0.45})` };
  if (value < 0) return { "--tile-bg": `rgba(31, 134, 112, ${0.05 + strength * 0.16})`, "--tile-border": `rgba(24, 118, 99, ${0.2 + strength * 0.4})` };
  return { "--tile-bg": "#f5f5f2", "--tile-border": "rgba(49, 53, 55, 0.14)" };
}
function tone(value) {
  const n = finite(value);
  return n == null || n === 0 ? "" : n > 0 ? "positive" : "negative";
}
function percent(value, digits = 1) {
  const n = finite(value);
  return n == null ? "-" : `${n >= 0 ? "+" : ""}${n.toFixed(digits)}%`;
}
function money(value, compact = false) {
  const n = finite(value);
  if (n == null) return "-";
  const sign = n > 0 ? "+" : "";
  if (Math.abs(n) >= 100) return `${sign}${(n / 100).toFixed(1)} 億`;
  return `${sign}${n.toLocaleString("zh-TW", { maximumFractionDigits: compact ? 0 : 1 })} 百萬`;
}
function openSegment(segment) {
  const topic = segment.topic_ids?.[0] || "ai-infrastructure";
  router.push({ path: "/industry-map", query: { topic, segment: segment.id } });
}
function openStock(item) {
  const sid = item?.stock_id || stockId.value;
  if (sid) router.push({ path: "/chart", query: { stock_id: sid, auto: "1" } });
}

onMounted(async () => {
  try {
    const [chainResult, overviewResult, manifestResult] = await Promise.allSettled([
      cachedFetch("/api/market/supply-chain-map", () => fetchJson("/api/market/supply-chain-map")),
      cachedFetch("/api/dashboard", () => fetchJson("/api/dashboard")),
      fetchStaticManifest(),
    ]);
    if (chainResult.status === "fulfilled") {
      mapData.value = chainResult.value;
    } else {
      error.value = chainResult.reason?.message || "首頁資料載入失敗";
    }
    if (overviewResult.status === "fulfilled") {
      dashboard.value = overviewResult.value;
    }
    if (manifestResult.status === "fulfilled") {
      manifest.value = manifestResult.value;
    }
  } finally {
    loading.value = false;
  }
});
</script>

<style scoped>
.home-page { min-width: 0; display: grid; gap: 1.4rem; }
.home-header { display: flex; align-items: flex-end; justify-content: space-between; gap: 1.5rem; }
.home-header h2 { margin: 0.12rem 0 0.35rem; font-size: clamp(1.75rem, 3vw, 2.55rem); letter-spacing: 0; }
.home-header > div > p:last-child { margin: 0; color: var(--text-2); }
.eyebrow { margin: 0; color: #52606a; font-size: 0.68rem; font-weight: 800; letter-spacing: 0.12em; }
.market-status { display: flex; align-items: center; gap: 0.65rem; min-width: 170px; padding: 0.65rem 0.8rem; border: 1px solid var(--border); border-radius: 6px; background: var(--card); }
.market-status div { display: grid; gap: 0.12rem; }.market-status strong { font-size: 0.78rem; }.market-status small { color: var(--muted); font-size: 0.68rem; }
.status-dot { width: 9px; height: 9px; border-radius: 50%; background: #d19a38; box-shadow: 0 0 0 4px rgba(209,154,56,0.12); }.status-dot.ready { background: #23866f; box-shadow: 0 0 0 4px rgba(35,134,111,0.12); }.status-dot.stale { background: #d19a38; box-shadow: 0 0 0 4px rgba(209,154,56,0.18); }
.stock-jump { position: relative; z-index: 20; display: grid; grid-template-columns: auto minmax(170px, 1fr) minmax(280px, 420px); align-items: center; gap: 0.8rem; padding: 0.85rem 1rem; border: 1px solid #cbd2d5; border-left: 4px solid #1f6f8b; border-radius: 6px; background: #f9fbfb; }
.stock-jump > svg { color: #1f6f8b; }.stock-jump > div { display: grid; gap: 0.15rem; }.stock-jump strong { font-size: 0.86rem; }.stock-jump span { color: var(--muted); font-size: 0.7rem; }
.capital-section { padding: 1rem; border: 1px solid var(--border); border-radius: 8px; background: var(--card); box-shadow: 0 5px 20px rgba(32, 38, 40, 0.05); }
.section-heading { display: flex; align-items: end; justify-content: space-between; gap: 1rem; margin-bottom: 0.9rem; }.section-heading h3 { margin: 0.12rem 0 0.25rem; font-size: 1.2rem; letter-spacing: 0; }.section-heading p:last-child { margin: 0; color: var(--muted); font-size: 0.76rem; }
.section-heading.compact { align-items: center; margin-bottom: 0.7rem; }.section-heading.compact h3 { margin-bottom: 0; }.section-heading > a { display: flex; align-items: center; gap: 0.3rem; color: var(--accent); font-size: 0.78rem; text-decoration: none; }
.metric-switch { display: flex; padding: 3px; border: 1px solid var(--border); border-radius: 6px; background: var(--panel); }.metric-switch button { min-height: 30px; padding: 0.25rem 0.65rem; border-radius: 4px; background: transparent; color: var(--muted); font-size: 0.72rem; }.metric-switch button.active { background: var(--card); color: var(--text); box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
.capital-layout { display: grid; grid-template-columns: minmax(0, 1fr) 300px; border-top: 1px solid var(--border); }
.heatmap-wrap { min-width: 0; padding: 0.8rem 0.9rem 0 0; border-right: 1px solid var(--border); }
.heatmap-legend { display: flex; justify-content: flex-end; gap: 0.8rem; margin-bottom: 0.55rem; color: var(--muted); font-size: 0.62rem; }.heatmap-legend span { display: flex; align-items: center; gap: 0.28rem; }.heatmap-legend i { width: 16px; height: 6px; border-radius: 2px; }.heatmap-legend .outflow { background: #4f9d8a; }.heatmap-legend .neutral { background: #d8d9d5; }.heatmap-legend .inflow { background: #d35a53; }
.heatmap-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); grid-auto-rows: 112px; gap: 6px; }
.heat-tile { display: grid; align-content: space-between; min-width: 0; padding: 0.65rem; overflow: hidden; border: 1px solid var(--tile-border); border-radius: 5px; background: var(--tile-bg); color: var(--text); text-align: left; transition: transform 0.15s, box-shadow 0.15s; }.heat-tile:hover { transform: translateY(-2px); box-shadow: 0 5px 14px rgba(0,0,0,0.08); }.heat-tile.lead { grid-row: span 2; }.heat-tile span, .heat-tile small { overflow: hidden; color: #667075; font-size: 0.62rem; white-space: nowrap; text-overflow: ellipsis; }.heat-tile strong { overflow: hidden; font-size: 0.82rem; white-space: nowrap; text-overflow: ellipsis; }.heat-tile b { font-size: 0.94rem; }.heat-tile.lead b { font-size: 1.35rem; }
.positive { color: #b7332e !important; }.negative { color: #187b67 !important; }
.method-note { display: flex; align-items: flex-start; gap: 0.35rem; margin: 0.65rem 0 0; color: var(--muted); font-size: 0.65rem; line-height: 1.45; }
.flow-ranking { padding: 0.8rem 0 0 0.9rem; }.ranking-head { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 0.4rem; }.ranking-head h4 { margin: 0; font-size: 0.85rem; }.ranking-head span { color: var(--muted); font-size: 0.64rem; }
.flow-ranking > button { display: grid; grid-template-columns: 25px minmax(0, 1fr) auto; align-items: center; gap: 0.45rem; width: 100%; padding: 0.55rem 0; border-bottom: 1px solid var(--border); border-radius: 0; background: transparent; color: var(--text); text-align: left; }.flow-ranking > button:hover strong { color: var(--accent); }.flow-ranking em { color: #9b9da0; font-size: 0.62rem; font-style: normal; }.flow-ranking button span { display: grid; gap: 0.12rem; min-width: 0; }.flow-ranking button strong { overflow: hidden; font-size: 0.74rem; white-space: nowrap; text-overflow: ellipsis; }.flow-ranking button small { color: var(--muted); font-size: 0.6rem; }.flow-ranking button b { font-size: 0.7rem; white-space: nowrap; }
.map-link { display: flex; align-items: center; gap: 0.4rem; margin-top: 0.65rem; padding: 0.6rem; border-radius: 5px; background: #173b4b; color: #fff; font-size: 0.73rem; font-weight: 700; text-decoration: none; }.map-link svg:last-child { margin-left: auto; }
.heatmap-skeleton { display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; min-height: 360px; }.heatmap-skeleton span { border-radius: 5px; background: linear-gradient(90deg, #f0f0ed, #fafaf8, #f0f0ed); background-size: 200% 100%; animation: pulse 1.5s infinite; }.state-message { display: flex; align-items: center; gap: 0.5rem; min-height: 220px; justify-content: center; color: var(--negative); }
.tool-section, .signal-section { padding-top: 0.25rem; }
.tool-groups { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); border-block: 1px solid var(--border); }.tool-group { padding: 1rem; }.tool-group + .tool-group { border-left: 1px solid var(--border); }.tool-group header { display: flex; align-items: flex-start; gap: 0.55rem; margin-bottom: 0.65rem; }.tool-group header > svg { color: #1f6f8b; }.tool-group h4, .tool-group p { margin: 0; }.tool-group h4 { font-size: 0.86rem; }.tool-group p { margin-top: 0.15rem; color: var(--muted); font-size: 0.65rem; }
.tool-group > a { display: grid; grid-template-columns: auto 1fr auto; align-items: center; gap: 0.55rem; padding: 0.62rem 0.2rem; border-top: 1px solid var(--border); color: var(--text); text-decoration: none; }.tool-group > a > svg:first-child { color: #687278; }.tool-group > a > svg:last-child { color: #a0a3a5; }.tool-group > a:hover strong { color: var(--accent); }.tool-group a span { display: grid; gap: 0.12rem; }.tool-group a strong { font-size: 0.76rem; }.tool-group a small { color: var(--muted); font-size: 0.62rem; }
.signal-row { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 0.55rem; }.signal-row a { display: grid; gap: 0.35rem; padding: 0.75rem; border: 1px solid var(--border); border-radius: 6px; background: var(--card); color: var(--text); text-decoration: none; }.signal-row strong { overflow: hidden; font-size: 0.8rem; white-space: nowrap; text-overflow: ellipsis; }.signal-row small { color: var(--muted); font-size: 0.63rem; }.signal-mark { justify-self: start; padding: 0.14rem 0.35rem; border-radius: 3px; font-size: 0.58rem; font-weight: 700; }.signal-mark.hot { background: #f8e1de; color: #a92e29; }.signal-mark.focus { background: #dcecf2; color: #1b627c; }.signal-mark.risk { background: #faead0; color: #975a08; }
@keyframes pulse { to { background-position: -200% 0; } }

@media (max-width: 1100px) {
  .capital-layout { grid-template-columns: 1fr; }.heatmap-wrap { padding-right: 0; border-right: 0; }.flow-ranking { display: grid; grid-template-columns: 1fr 1fr; gap: 0 0.8rem; padding-left: 0; }.ranking-head, .map-link { grid-column: 1 / -1; }.heatmap-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .signal-row { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .home-header { align-items: flex-start; flex-direction: column; }.market-status { width: 100%; }.stock-jump { grid-template-columns: auto 1fr; }.stock-jump :deep(.stock-search) { grid-column: 1 / -1; width: 100%; }
  .section-heading { align-items: flex-start; flex-direction: column; }.metric-switch { width: 100%; }.metric-switch button { flex: 1; }
  .capital-section { padding: 0.75rem; }.heatmap-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); grid-auto-rows: 105px; }.heat-tile.lead { grid-row: span 1; }.heat-tile.lead b { font-size: 0.94rem; }.heatmap-legend { justify-content: flex-start; flex-wrap: wrap; }
  .flow-ranking { display: block; }.tool-groups { grid-template-columns: 1fr; }.tool-group + .tool-group { border-left: 0; border-top: 1px solid var(--border); }.signal-row { grid-template-columns: 1fr 1fr; }
}
@media (max-width: 430px) { .signal-row { grid-template-columns: 1fr; } }
</style>
