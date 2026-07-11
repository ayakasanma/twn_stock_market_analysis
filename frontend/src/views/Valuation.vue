<template>
  <div class="valuation-page">
    <section class="valuation-toolbar">
      <div>
        <p class="eyebrow">VALUATION BOARD</p>
        <h2>台股價值估值總表</h2>
        <p class="muted">自身歷史 PE、同業 PE 與虧損股 P/S 分層估值；前瞻 EPS 優先採用經覆核法人共識。</p>
      </div>
      <form class="quick-search" @submit.prevent="loadStock">
        <StockSearch v-model="searchId" placeholder="輸入股票代號或名稱" @submit="loadStock" />
        <button type="submit" :disabled="loading">查估值</button>
        <button type="button" class="secondary" :disabled="listLoading" @click="loadValuations(true)">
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

    <div v-if="bootstrapLoading" class="progress-outer">
      <div class="progress-inner" :style="{ width: bootstrapPct + '%' }"></div>
    </div>
    <p v-if="error" class="error status-line">{{ error }}</p>
    <p v-if="message" class="positive status-line">{{ message }}</p>

    <section class="market-strip">
      <div>
        <span>全市場</span>
        <strong>{{ summary.total }}</strong>
      </div>
      <div>
        <span>有 EPS</span>
        <strong>{{ summary.withEps }}</strong>
      </div>
      <div>
        <span>估值帶可用</span>
        <strong>{{ summary.withBand }}</strong>
      </div>
      <div>
        <span>特價/便宜</span>
        <strong class="positive">{{ summary.cheap }}</strong>
      </div>
      <div>
        <span>昂貴/瘋狂</span>
        <strong class="negative">{{ summary.expensive }}</strong>
      </div>
      <div>
        <span>中位 PE</span>
        <strong>{{ fmt(summary.medianPe, 1) }}</strong>
      </div>
    </section>

    <section v-if="detail" class="detail-panel valuation-terminal">
      <div class="detail-head">
        <div>
          <p class="eyebrow">{{ detail.industry || "未分類" }}</p>
          <h2>
            <router-link :to="chartLink(detail.stock_id)" class="detail-stock-link">
              {{ detail.name || "-" }}（{{ detail.stock_id }}）
            </router-link>
          </h2>
          <div class="tag-row">
            <span v-if="detail.precise_group" class="group-chip">{{ detail.precise_group }}</span>
            <span v-for="tag in detail.hot_tags || []" :key="tag" class="topic-chip">{{ tag }}</span>
          </div>
        </div>
        <div class="quote-box">
          <span>目前價</span>
          <strong>{{ fmt(detail.snapshot?.current_close, 2) }}</strong>
          <em :class="tierClass(activeValuation?.tier)">{{ activeValuation?.tier || detail.snapshot?.tier || "-" }}</em>
        </div>
      </div>

      <div v-if="scenarioOptions.length" class="scenario-switch" role="group" aria-label="前瞻 EPS 算法">
        <button
          v-for="scenario in scenarioOptions"
          :key="scenario.id"
          type="button"
          :class="{ active: activeScenarioId === scenario.id }"
          @click="activeScenarioId = scenario.id"
        >
          <span>{{ scenario.label }}</span>
          <strong>{{ scenario.band_metric === "ps" ? "P/S" : fmt(scenario.eps, 2) }}</strong>
          <small>{{ scenario.target_period || "-" }} · {{ forecastConfidenceLabel(scenario.confidence) }}</small>
        </button>
      </div>

      <div v-if="detail.primary_valuation?.reason" class="valuation-reason">
        <strong>{{ valuationMethodLabel(detail.primary_valuation) }}</strong>
        <span>{{ detail.primary_valuation.reason }}</span>
      </div>

      <div class="headline-metrics">
        <div><span>{{ activeBandMetric === "ps" ? "估值方法" : "選用前瞻 EPS" }}</span><strong class="accent-number">{{ activeBandMetric === "ps" ? "同業 P/S" : fmt(activeValuation?.eps, 2) }}</strong></div>
        <div><span>近四季 EPS（TTM）</span><strong>{{ fmt(detail.estimates?.ttm, 2) }}</strong></div>
        <div><span>目前本益比</span><strong>{{ activeBandMetric === "pe" ? `${fmt(activeValuation?.current_pe, 1)}x` : "不適用" }}</strong></div>
        <div><span>歷史 PE 百分位</span><strong>{{ fmt(detail.snapshot?.pe_percentile, 1) }}%</strong></div>
        <div><span>近月營收 YoY</span><strong :class="metricClass(detail.estimates?.revenue_avg_yoy)">{{ fmtSigned(detail.estimates?.revenue_avg_yoy, 1) }}</strong></div>
        <div><span>最新單季 EPS</span><strong>{{ fmt(detail.estimates?.latest_quarter_eps, 2) }}</strong></div>
      </div>

      <div class="tier-bar" v-if="scenarioBounds.length === 5">
        <div
          v-for="(t, i) in tierNames"
          :key="t"
          class="tier-seg"
          :class="['tier-' + i, { active: activeValuation?.tier === t }]"
        >
          <span class="tier-label">{{ t }}</span>
          <span class="tier-price">{{ tierRangeLabel(i, scenarioBounds) }}</span>
        </div>
        <div v-if="detail.snapshot.current_close" class="price-marker" :style="{ left: markerLeft + '%' }">
          <span>目前 {{ fmt(detail.snapshot.current_close, 1) }}</span>
        </div>
      </div>

      <div class="valuation-grid">
        <div class="valuation-matrix-wrap">
          <table class="valuation-matrix">
            <thead>
              <tr>
                <th>估值檔位</th>
                <th v-for="(tier, i) in tierNames" :key="tier" :class="'matrix-tier-' + i">{{ tier }}</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <th>{{ activeBandMetric.toUpperCase() }} 錨點</th>
                <td v-for="(_, i) in tierNames" :key="'metric-' + i">{{ metricRangeLabel(i) }}</td>
              </tr>
              <tr class="selected-row">
                <th>{{ activeValuation?.label || "選用模型" }}<small>{{ activeBandMetric === "ps" ? "TTM 營收基準" : `EPS ${fmt(activeValuation?.eps, 2)}` }}</small></th>
                <td v-for="(_, i) in tierNames" :key="'active-' + i">{{ tierRangeLabel(i, scenarioBounds) }}</td>
              </tr>
              <tr v-if="activeBandMetric === 'pe'">
                <th>TTM 對照<small>EPS {{ fmt(detail.estimates?.ttm, 2) }}</small></th>
                <td v-for="(_, i) in tierNames" :key="'ttm-' + i">{{ tierRangeLabel(i, ttmBounds) }}</td>
              </tr>
            </tbody>
          </table>
          <div v-if="activeBandMetric === 'pe' && detail.snapshot?.pe_percentile != null" class="percentile-line">
            <span>目前 PE {{ fmt(activeValuation?.current_pe, 1) }}x</span>
            <div><i :style="{ width: percentileWidth + '%' }"></i></div>
            <span>P{{ Math.round(detail.snapshot?.pe_percentile || 0) }}</span>
          </div>
          <p class="forecast-note">
            <strong>適用：</strong>{{ activeValuation?.applicability || "依目前可用資料選擇" }}；
            <strong>限制：</strong>{{ activeValuation?.limitations || "資料不足時不作推薦" }}。
            六個錨點以 robust 低高端平均建立；缺值不會轉成零。
          </p>
        </div>

        <div class="eps-chart" v-if="epsBars.length">
          <div class="eps-chart-head">
            <h3>單季 EPS 與前瞻路徑</h3>
            <span><i></i>實績 <i class="estimated-key"></i>預估</span>
          </div>
          <div class="bars">
            <div v-for="q in epsBars" :key="q.key" class="bar-wrap">
              <span class="bar-value">{{ fmt(q.eps, 2) }}</span>
              <div
                class="bar"
                :class="{ estimated: q.estimated, negative: Number(q.eps) < 0 }"
                :style="{ height: epsBarHeight(q.eps) + 'px' }"
                :title="`${q.label}: ${q.eps}`"
              ></div>
              <span class="bar-label">{{ q.label }}</span>
            </div>
          </div>
        </div>
      </div>

      <div v-if="detail.consensus" class="evidence-section">
        <div class="evidence-head">
          <div><p class="eyebrow">FORWARD CONSENSUS</p><h3>{{ detail.consensus.target_year }} 法人 EPS 共識</h3></div>
          <strong>{{ fmt(detail.consensus.median_eps, 2) }}</strong>
        </div>
        <p class="muted">區間 {{ fmt(detail.consensus.low_eps, 2) }}–{{ fmt(detail.consensus.high_eps, 2) }}，{{ detail.consensus.source_count }} 家具名機構；少於 3 家只顯示、不影響推薦。</p>
        <div class="source-list">
          <a v-for="source in detail.consensus.sources || []" :key="source.estimate_id" :href="source.url" target="_blank" rel="noreferrer">
            <span>{{ source.institution }}</span><strong>EPS {{ fmt(source.eps, 2) }}</strong><small>{{ source.published_at }}</small>
          </a>
        </div>
      </div>

      <div v-if="detail.catalyst_scenarios?.length" class="evidence-section catalyst-section">
        <div class="evidence-head"><div><p class="eyebrow">CATALYST SCENARIO</p><h3>新產品／訂單題材情境</h3></div><span class="warning-chip">不納入自動推薦</span></div>
        <article v-for="scenario in detail.catalyst_scenarios" :key="scenario.scenario_id" class="catalyst-row">
          <div><strong>{{ scenario.title }}</strong><span>{{ scenario.target_period }} · 起始 {{ scenario.shipment_start_quarter }}</span></div>
          <div class="case-grid">
            <div v-for="caseName in ['low', 'base', 'high']" :key="caseName"><span>{{ catalystCaseLabel(caseName) }}</span><strong>+{{ fmt(scenario.cases?.[caseName]?.incremental_eps, 2) }} EPS</strong><small>增量營收 {{ fmtBillion(scenario.cases?.[caseName]?.incremental_revenue) }}</small></div>
          </div>
          <p>{{ scenario.warning }} {{ scenario.notes }}</p>
          <a :href="scenario.source_url" target="_blank" rel="noreferrer">{{ scenario.source_name }} · {{ scenario.published_at }}</a>
        </article>
      </div>

      <div v-if="scenarioBounds.length !== 5" class="no-band">
        <strong>目前無法建立估值帶</strong>
        <span>{{ detail.primary_valuation?.reason || statusLabel(detail.snapshot?.status) }}</span>
      </div>
    </section>

    <section class="valuation-board">
      <div class="board-head">
        <div>
          <h2>全市場估值列表</h2>
          <p class="muted">{{ visibleItems.length }} / {{ allItems.length }} 檔符合條件</p>
        </div>
        <div class="filters">
          <input v-model.trim="tableSearch" placeholder="搜尋代號、名稱、族群、題材" />
          <select v-model="activeTier">
            <option value="ALL">全部估值帶</option>
            <option v-for="t in tierNames" :key="t" :value="t">{{ t }}</option>
            <option value="未知">未知</option>
          </select>
          <select v-model="activeGroup">
            <option value="ALL">全部可比族群</option>
            <option v-for="group in groupOptions" :key="group" :value="group">{{ group }}</option>
          </select>
          <select v-model="activeGrade">
            <option value="ALL">全部 EPS</option>
            <option v-for="g in grades" :key="g" :value="g">{{ g }}級</option>
            <option value="無">無 EPS 分級</option>
          </select>
          <select v-model="activeStatus">
            <option value="ALL">全部狀態</option>
            <option value="ok_own_pe">自身 PE</option>
            <option value="ok_peer_pe">同業 PE</option>
            <option value="ok_peer_ps">同業 P/S</option>
            <option value="insufficient_peers">同業不足</option>
            <option value="no_eps">缺 EPS</option>
            <option value="no_shares">缺股本</option>
            <option value="no_price">缺價格</option>
          </select>
        </div>
      </div>

      <div class="sort-row">
        <label>
          排序
          <select v-model="sortKey">
            <option value="tier_rank">估值帶</option>
            <option value="current_pe">本益比</option>
            <option value="pe_percentile">PE 百分位</option>
            <option value="annual_eps_est">預估 EPS</option>
            <option value="current_close">股價</option>
            <option value="stock_id">代碼</option>
          </select>
        </label>
        <button type="button" class="secondary compact" @click="toggleSortDir">
          {{ sortDir === "asc" ? "低到高" : "高到低" }}
        </button>
        <button
          v-for="t in ['特價', '便宜', '合理', '偏高', '昂貴', '瘋狂']"
          :key="t"
          type="button"
          class="tier-filter"
          :class="[tierClass(t), { active: activeTier === t }]"
          @click="activeTier = activeTier === t ? 'ALL' : t"
        >
          {{ t }}
        </button>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th @click="setSort('stock_id')">代碼</th>
              <th>名稱 / 題材</th>
              <th @click="setSort('tier_rank')">估值帶</th>
              <th @click="setSort('current_pe')">估值指標</th>
              <th @click="setSort('annual_eps_est')">EPS</th>
              <th>合理區間</th>
              <th @click="setSort('pe_percentile')">PE%</th>
              <th>狀態</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in pagedItems" :key="r.stock_id" @click="selectRow(r)">
              <td class="stock-id">{{ r.stock_id }}</td>
              <td class="stock-cell">
                <router-link :to="chartLink(r.stock_id)" class="stock-name-link" @click.stop>{{ r.name || "-" }}</router-link>
                <span>{{ r.precise_group || r.industry || "-" }}</span>
                <div v-if="r.hot_tags?.length" class="mini-tags">
                  <em v-for="tag in r.hot_tags.slice(0, 4)" :key="tag">{{ tag }}</em>
                </div>
              </td>
              <td><span class="tier-pill" :class="tierClass(r.tier)">{{ r.tier || "-" }}</span></td>
              <td>{{ r.band_metric === "ps" ? "P/S 替代" : `${fmt(rowPe(r), 1)}x` }}</td>
              <td>{{ fmt(r.annual_eps_est ?? r.forecast_eps, 2) }}</td>
              <td>{{ rangeLabel(r) }}</td>
              <td>{{ fmt(r.pe_percentile, 1) }}%</td>
              <td><span class="status-pill" :class="'status-' + (r.status || 'unknown')">{{ statusLabel(r.status) }}</span></td>
              <td><button type="button" class="linkish" @click.stop="selectRow(r)">估值卡</button></td>
            </tr>
          </tbody>
        </table>
        <div v-if="visibleItems.length > pagedItems.length" class="load-more">
          <span class="muted">已顯示 {{ pagedItems.length }} / {{ visibleItems.length }} 檔</span>
          <button type="button" class="secondary" @click="displayLimit += 200">載入更多</button>
        </div>
        <p v-if="!listLoading && !visibleItems.length" class="muted empty">沒有符合條件的股票。</p>
        <p v-if="listLoading" class="muted empty">載入估值資料中...</p>
      </div>
    </section>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { cachedFetch, fetchJson, isStaticApiMode, invalidate } from "../stores/apiCache";
import StockSearch from "../components/StockSearch.vue";

const route = useRoute();
const router = useRouter();

const tierNames = ["特價", "便宜", "合理", "偏高", "昂貴", "瘋狂"];
const tierRank = Object.fromEntries(tierNames.map((x, i) => [x, i]));
const grades = ["S", "AA", "A", "B"];

const searchId = ref("2330");
const tableSearch = ref("");
const detail = ref(null);
const activeScenarioId = ref("base");
const allItems = ref([]);
const detailIndex = ref({});
const loading = ref(false);
const listLoading = ref(false);
const rebuildLoading = ref(false);
const bootstrapLoading = ref(false);
const bootstrapStage = ref("");
const bootstrapPct = ref(0);
const error = ref("");
const message = ref("");
const activeTier = ref("ALL");
const activeGroup = ref("ALL");
const activeGrade = ref("ALL");
const activeStatus = ref("ALL");
const sortKey = ref("tier_rank");
const sortDir = ref("asc");
const displayLimit = ref(240);

const summary = computed(() => {
  const rows = allItems.value;
  const peVals = rows.map(rowPe).filter((v) => Number.isFinite(v)).sort((a, b) => a - b);
  const mid = peVals.length ? peVals[Math.floor(peVals.length / 2)] : null;
  return {
    total: rows.length,
    withEps: rows.filter((r) => Number(r.annual_eps_est ?? r.forecast_eps) > 0).length,
    withBand: rows.filter((r) => String(r.status || "").startsWith("ok_") && tierRank[r.tier] != null).length,
    cheap: rows.filter((r) => r.tier === "特價" || r.tier === "便宜").length,
    expensive: rows.filter((r) => r.tier === "昂貴" || r.tier === "瘋狂").length,
    medianPe: mid,
  };
});

const groupOptions = computed(() =>
  Array.from(new Set(allItems.value.map((r) => String(r.precise_group || "").trim()).filter(Boolean))).sort()
);

const visibleItems = computed(() => {
  const q = tableSearch.value.trim().toLowerCase();
  const rows = allItems.value.filter((r) => {
    if (activeTier.value !== "ALL" && String(r.tier || "未知") !== activeTier.value) return false;
    if (activeGroup.value !== "ALL" && String(r.precise_group || "") !== activeGroup.value) return false;
    if (activeGrade.value !== "ALL" && String(r.eps_grade || "無") !== activeGrade.value) return false;
    if (activeStatus.value !== "ALL" && String(r.status || "") !== activeStatus.value) return false;
    if (!q) return true;
    const hay = [
      r.stock_id,
      r.name,
      r.industry,
      r.precise_group,
      ...(r.hot_tags || []),
    ].join(" ").toLowerCase();
    return hay.includes(q);
  });

  return rows.slice().sort((a, b) => compareRows(a, b, sortKey.value, sortDir.value));
});

const pagedItems = computed(() => visibleItems.value.slice(0, displayLimit.value));

const scenarioOptions = computed(() => {
  const rows = detail.value?.scenario_valuations || [];
  if (rows.length) return rows;
  const s = detail.value?.snapshot || {};
  return s.forecast_eps > 0
    ? [{
        id: "base",
        label: "自動推薦",
        eps: s.forecast_eps,
        method: s.forecast_method,
        confidence: s.forecast_confidence,
        current_pe: s.current_pe,
        tier: s.tier,
        price_bounds: [s.price_b1, s.price_b2, s.price_b3, s.price_b4, s.price_b5],
        future_quarters: detail.value?.estimates?.future_quarters || [],
        band_metric: s.band_metric || "pe",
        metric_anchors: parseNumberList(s.anchor_values_json),
      }]
    : [];
});

const activeValuation = computed(() =>
  scenarioOptions.value.find((x) => x.id === activeScenarioId.value) || scenarioOptions.value[0] || null
);

const scenarioBounds = computed(() => (activeValuation.value?.price_bounds || [])
  .filter((value) => value != null && value !== "")
  .map(Number)
  .filter(Number.isFinite));

const activeBandMetric = computed(() => activeValuation.value?.band_metric || detail.value?.primary_valuation?.band_metric || "pe");
const metricAnchors = computed(() => {
  const direct = activeValuation.value?.metric_anchors;
  if (Array.isArray(direct) && direct.length === 6) return direct.map(Number);
  const primary = detail.value?.primary_valuation?.metric_anchors;
  return Array.isArray(primary) ? primary.map(Number) : [];
});

const ttmBounds = computed(() => {
  const eps = Number(detail.value?.estimates?.ttm);
  const pe = detail.value?.pe_quantiles || [];
  return eps > 0 && pe.length === 5 ? pe.map((x) => Number(x) * eps) : [];
});

const markerLeft = computed(() => {
  const price = detail.value?.snapshot?.current_close;
  const b = scenarioBounds.value;
  if (!price || b.length !== 5) return 50;
  let segment = 0;
  let ratio = 0;
  if (price <= b[0]) {
    ratio = price / Math.max(b[0], 1);
  } else if (price > b[4]) {
    segment = 5;
    const span = Math.max(b[4] - b[3], b[4] * 0.2, 1);
    ratio = (price - b[4]) / span;
  } else {
    for (let i = 1; i < b.length; i += 1) {
      if (price <= b[i]) {
        segment = i;
        ratio = (price - b[i - 1]) / Math.max(b[i] - b[i - 1], 1);
        break;
      }
    }
  }
  return Math.min(98.5, Math.max(1.5, ((segment + Math.min(1, Math.max(0, ratio))) / 6) * 100));
});

const percentileWidth = computed(() => Math.min(100, Math.max(0, Number(detail.value?.snapshot?.pe_percentile || 0))));

const epsBars = computed(() => {
  const actual = (detail.value?.estimates?.recent_quarters || []).map((q) => ({
    ...q,
    key: `actual-${q.date}`,
    label: `${String(q.year || "").slice(-2)}\nQ${q.quarter || ""}`,
    estimated: false,
  }));
  const future = (activeValuation.value?.future_quarters || []).map((q, i) => ({
    ...q,
    key: `forecast-${q.year}-${q.quarter}-${i}`,
    label: `${String(q.year || "").slice(-2)}\nQ${q.quarter || ""}E`,
    estimated: true,
  }));
  return [...actual, ...future];
});

function fmt(v, digits = 2) {
  if (v == null || Number.isNaN(Number(v))) return "-";
  return Number(v).toFixed(digits);
}

function fmtSigned(v, digits = 1) {
  if (v == null || Number.isNaN(Number(v))) return "-";
  const n = Number(v);
  return `${n > 0 ? "+" : ""}${n.toFixed(digits)}%`;
}

function fmtBillion(value) {
  if (value == null || Number.isNaN(Number(value))) return "-";
  return `${(Number(value) / 100000000).toFixed(1)} 億`;
}

function parseNumberList(value) {
  if (Array.isArray(value)) return value.filter((x) => x != null).map(Number).filter(Number.isFinite);
  try {
    const parsed = JSON.parse(value || "[]");
    return Array.isArray(parsed) ? parsed.filter((x) => x != null).map(Number).filter(Number.isFinite) : [];
  } catch {
    return [];
  }
}

function metricClass(v) {
  if (v == null || Number.isNaN(Number(v))) return "";
  return Number(v) >= 0 ? "positive" : "negative";
}

function rowPe(r) {
  if (r?.current_pe != null) return Number(r.current_pe);
  const eps = Number(r?.annual_eps_est ?? r?.forecast_eps);
  const close = Number(r?.current_close);
  return eps > 0 && close > 0 ? close / eps : null;
}

function sortValue(r, key) {
  if (key === "current_pe") return rowPe(r);
  if (key === "tier_rank") return r.tier_rank ?? tierRank[r.tier] ?? 99;
  if (key === "stock_id") return Number(r.stock_id);
  return r[key];
}

function compareRows(a, b, key, dir) {
  const av = sortValue(a, key);
  const bv = sortValue(b, key);
  const aBad = av == null || Number.isNaN(Number(av));
  const bBad = bv == null || Number.isNaN(Number(bv));
  if (aBad && bBad) return Number(a.stock_id) - Number(b.stock_id);
  if (aBad) return 1;
  if (bBad) return -1;
  const delta = Number(av) - Number(bv);
  if (delta !== 0) return dir === "asc" ? delta : -delta;
  return Number(a.stock_id) - Number(b.stock_id);
}

function setSort(key) {
  if (sortKey.value === key) {
    toggleSortDir();
  } else {
    sortKey.value = key;
    sortDir.value = key === "current_pe" || key === "tier_rank" || key === "pe_percentile" ? "asc" : "desc";
  }
}

function resetDisplayLimit() {
  displayLimit.value = 240;
}

function toggleSortDir() {
  sortDir.value = sortDir.value === "asc" ? "desc" : "asc";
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

function statusLabel(status) {
  return {
    ok_own_pe: "自身 PE",
    ok_peer_pe: "同業 PE",
    ok_peer_ps: "同業 P/S",
    insufficient_peers: "同業不足",
    no_eps: "缺 EPS",
    no_shares: "缺股本",
    no_price: "缺價格",
  }[status] || "未知";
}

function rangeLabel(r) {
  const lo = r.price_b2;
  const hi = r.price_b3;
  if (lo == null || hi == null) return "-";
  return `${fmt(lo, 0)} - ${fmt(hi, 0)}`;
}

function epsBarHeight(eps) {
  const max = Math.max(...epsBars.value.map((q) => Math.abs(Number(q.eps) || 0)), 1);
  return Math.max(5, (Math.abs(Number(eps) || 0) / max) * 112);
}

function tierRangeLabel(index, values) {
  if (!Array.isArray(values) || values.length !== 5) return "-";
  const b = values.map(Number);
  if (index === 0) return `≤ ${fmt(b[0], 0)}`;
  if (index === 5) return `> ${fmt(b[4], 0)}`;
  return `${fmt(b[index - 1], 0)}–${fmt(b[index], 0)}`;
}

function metricRangeLabel(index) {
  const anchors = metricAnchors.value;
  if (anchors.length !== 6) return "-";
  const suffix = "x";
  if (index === 0) return `≤ ${fmt(anchors[1], 1)}${suffix}`;
  if (index === 5) return `> ${fmt(anchors[5], 1)}${suffix}`;
  return `${fmt(anchors[index], 1)}–${fmt(anchors[index + 1], 1)}${suffix}`;
}

function chartLink(stockId) {
  return `/chart?stock_id=${encodeURIComponent(stockId)}`;
}

function forecastMethodLabel(method) {
  return {
    ttm: "以近四季 TTM 為基準",
    ytd_annualized: "以已公告年度累計年化",
    reported_run_rate: "以已公告單季 run-rate 校正",
    revenue_adjusted: "以最新營收動能校正",
    revenue_run_rate: "以營收年增與已公告 EPS 校正",
    cyclical_revenue_run_rate: "以景氣循環營收動能與已公告 EPS 校正",
    cycle_high: "景氣上緣壓力測試",
  }[method] || method;
}

function forecastConfidenceLabel(value) {
  return { reported: "已公告", medium: "中", low_medium: "低至中", low: "低", reference_only: "僅參考" }[value] || "-";
}

function valuationMethodLabel(primary) {
  return {
    own_pe: "自身歷史 PE",
    peer_pe: "同業前瞻 PE",
    peer_ps: "同業 P/S 替代估值",
  }[primary?.method] || "估值資料狀態";
}

function catalystCaseLabel(value) {
  return { low: "保守", base: "基準", high: "樂觀" }[value] || value;
}

function detailFromRow(row) {
  if (!row) return null;
  const index = detailIndex.value[String(row.stock_id)] || {};
  return {
    stock_id: row.stock_id,
    name: row.name || "",
    industry: row.industry || "",
    precise_group: row.precise_group || "",
    hot_tags: row.hot_tags || [],
    as_of: row.as_of || "",
    tiers: tierNames,
    snapshot: { ...row, current_pe: rowPe(row) },
    primary_valuation: {
      status: row.status,
      reason: row.status_reason,
      method: row.valuation_method,
      band_metric: row.band_metric,
      target_period: row.target_period,
      band_source: row.band_source,
      metric_anchors: parseNumberList(row.anchor_values_json),
      price_anchors: parseNumberList(row.price_anchors_json),
      price_boundaries: parseNumberList(row.price_anchors_json).slice(1),
      peer_count: row.peer_count || 0,
    },
    estimates: {
      forecast_method: row.forecast_method || "",
      ttm: row.ttm_eps,
      forecast_low_eps: row.forecast_low_eps,
      forecast_high_eps: row.forecast_high_eps,
      forecast_confidence: row.forecast_confidence,
      recent_quarters: index.recent_quarters || [],
    },
    pe_quantiles: [row.pe_q1, row.pe_q2, row.pe_q3, row.pe_q4, row.pe_q5],
    scenario_valuations: [],
    consensus: null,
    catalyst_scenarios: [],
  };
}

async function loadDetailIndex(force = false) {
  const url = "/api/valuation/detail-index?quarters=8";
  try {
    if (force) invalidate(url);
    const payload = await cachedFetch(url, () => fetchJson(url), { force });
    detailIndex.value = Object.fromEntries(
      (payload.items || []).map((item) => [String(item.stock_id), item])
    );
  } catch (e) {
    // The summary table remains usable if a partial static export lacks this index.
    detailIndex.value = {};
  }
}

async function loadValuations(force = false) {
  listLoading.value = true;
  error.value = "";
  const url = "/api/valuation?sort=stock_id&direction=asc&limit=5000";
  try {
    if (force) invalidate(url);
    const payload = await cachedFetch(url, () => fetchJson(url), { force });
    allItems.value = (payload.items || []).map((x) => ({
      ...x,
      hot_tags: Array.isArray(x.hot_tags) ? x.hot_tags : [],
      current_pe: x.current_pe ?? rowPe(x),
      tier_rank: x.tier_rank ?? tierRank[x.tier] ?? 99,
    }));
    resetDisplayLimit();
  } catch (e) {
    error.value = e.message || "載入估值列表失敗";
  } finally {
    listLoading.value = false;
  }
}

async function loadStock() {
  const sid = searchId.value.trim();
  if (!sid) return;
  loading.value = true;
  error.value = "";
  const row = allItems.value.find((x) => String(x.stock_id) === sid);
  if (row) detail.value = detailFromRow(row);
  try {
    const analysisUrl = `/api/stocks/${encodeURIComponent(sid)}/analysis`;
    const analysis = await cachedFetch(analysisUrl, () => fetchJson(analysisUrl));
    const payload = analysis?.valuation || {};
    const mergedRow = row || {};
    detail.value = {
      ...payload,
      precise_group: payload.precise_group || mergedRow.precise_group || "",
      hot_tags: payload.hot_tags?.length ? payload.hot_tags : mergedRow.hot_tags || [],
      snapshot: {
        ...(payload.snapshot || {}),
        current_pe: payload.snapshot?.current_pe ?? rowPe(payload.snapshot || mergedRow),
      },
    };
    activeScenarioId.value = detail.value.scenario_valuations?.some((x) => x.id === "base")
      ? "base"
      : detail.value.scenario_valuations?.[0]?.id || "base";
    router.replace({ query: { stock_id: sid } });
  } catch (e) {
    if (!row) error.value = e.message || "載入估值卡失敗";
    else activeScenarioId.value = "base";
  } finally {
    loading.value = false;
  }
}

function selectRow(row) {
  searchId.value = row.stock_id;
  detail.value = detailFromRow(row);
  router.replace({ query: { stock_id: row.stock_id } });
  loadStock();
}

async function bootstrapFree() {
  bootstrapLoading.value = true;
  bootstrapStage.value = "啟動中";
  bootstrapPct.value = 0;
  message.value = "";
  error.value = "";
  try {
    const r = await fetch("/api/data/bootstrap-free", { method: "POST" });
    const data = await r.json();
    if (!r.ok) throw new Error(data?.detail || "初始化失敗");
    const jobId = data.job_id;
    for (let i = 0; i < 900; i++) {
      await new Promise((res) => setTimeout(res, 2000));
      const st = await fetchJson(`/api/jobs/${jobId}`);
      bootstrapStage.value = st.message || "執行中";
      bootstrapPct.value = st.progress || 0;
      if (st.status === "completed") {
        message.value = "資料補齊完成";
        await Promise.all([loadValuations(true), loadDetailIndex(true)]);
        if (searchId.value) await loadStock();
        break;
      }
      if (st.status === "failed") throw new Error(st.error || "初始化失敗");
    }
  } catch (e) {
    error.value = e.message || "初始化失敗";
  } finally {
    bootstrapLoading.value = false;
  }
}

async function rebuildAll() {
  rebuildLoading.value = true;
  message.value = "";
  error.value = "";
  try {
    const r = await fetch("/api/valuation/rebuild?background=true", { method: "POST" });
    const data = await r.json();
    if (!r.ok) throw new Error(data?.detail || "重建失敗");
    const jobId = data.job_id;
    message.value = `背景重建中：${jobId}`;
    for (let i = 0; i < 180; i++) {
      await new Promise((res) => setTimeout(res, 2000));
      const st = await fetchJson(`/api/jobs/${jobId}`);
      if (st.status === "completed") {
        message.value = "估值快照重建完成";
        await Promise.all([loadValuations(true), loadDetailIndex(true)]);
        if (searchId.value) await loadStock();
        break;
      }
      if (st.status === "failed") throw new Error(st.error || "重建失敗");
    }
  } catch (e) {
    error.value = e.message || "重建失敗";
  } finally {
    rebuildLoading.value = false;
  }
}

onMounted(async () => {
  const qid = route.query.stock_id;
  if (qid) searchId.value = String(qid);
  await Promise.all([loadValuations(), loadDetailIndex()]);
  if (!allItems.value.some((row) => String(row.stock_id) === searchId.value) && allItems.value.length) {
    searchId.value = String(allItems.value[0].stock_id);
  }
  if (searchId.value) await loadStock();
});

watch([tableSearch, activeTier, activeGroup, activeGrade, activeStatus, sortKey, sortDir], resetDisplayLimit);
</script>

<style scoped>
.valuation-page { display: flex; flex-direction: column; gap: 1rem; }
.valuation-toolbar,
.detail-panel,
.valuation-board {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 1rem;
  box-shadow: var(--shadow);
}
.valuation-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 1rem;
}
.eyebrow {
  margin: 0 0 0.2rem;
  font-size: 0.72rem;
  font-weight: 700;
  color: var(--accent);
  letter-spacing: 0.08em;
}
h2 { margin: 0 0 0.25rem; font-size: 1.18rem; }
.detail-stock-link,
.stock-name-link {
  color: inherit;
  text-decoration: none;
}
.detail-stock-link:hover,
.stock-name-link:hover { color: var(--accent); text-decoration: underline; }
.quick-search, .filters, .sort-row, .tag-row { display: flex; gap: 0.5rem; flex-wrap: wrap; }
.quick-search { justify-content: flex-end; }
.scenario-switch button small { display: block; margin-top: 0.12rem; color: var(--muted); font-size: 0.66rem; font-weight: 500; }
.valuation-reason { display: flex; gap: 0.55rem 1rem; align-items: baseline; padding: 0.7rem 0.85rem; margin: 0.8rem 0; background: var(--accent-weak); border-left: 3px solid var(--accent); }
.valuation-reason span { color: var(--muted); }
.forecast-note strong { color: var(--text); }
.evidence-section { margin-top: 1rem; padding-top: 1rem; border-top: 1px solid var(--border); }
.evidence-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 1rem; }
.evidence-head h3 { margin: 0; font-size: 1rem; }
.evidence-head > strong { color: var(--accent); font-size: 1.35rem; font-variant-numeric: tabular-nums; }
.source-list { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.5rem; margin-top: 0.7rem; }
.source-list a { display: grid; grid-template-columns: 1fr auto; gap: 0.2rem 0.5rem; padding: 0.65rem; color: inherit; text-decoration: none; border: 1px solid var(--border); border-radius: 6px; }
.source-list a:hover { border-color: var(--accent); }
.source-list small { grid-column: 1 / -1; color: var(--muted); }
.warning-chip { padding: 0.25rem 0.45rem; color: #9a5b00; background: #fff4d6; border: 1px solid #e2bd69; border-radius: 4px; font-size: 0.72rem; font-weight: 700; }
.catalyst-row { margin-top: 0.7rem; padding: 0.85rem; border: 1px solid var(--border); border-radius: 6px; }
.catalyst-row > div:first-child { display: flex; justify-content: space-between; gap: 1rem; }
.catalyst-row > div:first-child span, .catalyst-row p { color: var(--muted); }
.catalyst-row p { margin: 0.65rem 0 0.35rem; line-height: 1.55; font-size: 0.78rem; }
.catalyst-row > a { color: var(--accent); font-size: 0.76rem; }
.case-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 1px; margin-top: 0.7rem; background: var(--border); border: 1px solid var(--border); }
.case-grid > div { display: flex; flex-direction: column; gap: 0.12rem; padding: 0.55rem; background: var(--card); }
.case-grid span, .case-grid small { color: var(--muted); font-size: 0.7rem; }
.case-grid strong { font-variant-numeric: tabular-nums; }
.no-band { display: flex; gap: 0.8rem; padding: 0.8rem; margin-top: 0.8rem; color: var(--muted); background: var(--panel); border: 1px solid var(--border); }
.no-band strong { color: var(--text); }
.quick-search input { width: 150px; }
.valuation-page button { border-radius: 8px; padding: 0.48rem 0.8rem; }
.valuation-page button.compact { padding: 0.42rem 0.65rem; }
.status-line { margin: 0; }
.progress-outer { height: 8px; background: var(--panel-2); border-radius: 4px; overflow: hidden; }
.progress-inner { height: 100%; background: var(--positive); transition: width 0.5s; }

.market-strip {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 0.65rem;
}
.market-strip div,
.metrics-grid div,
.quote-box {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0.75rem;
}
.market-strip span,
.metrics-grid span,
.quote-box span {
  display: block;
  color: var(--muted);
  font-size: 0.78rem;
}
.market-strip strong,
.metrics-grid strong,
.quote-box strong {
  display: block;
  margin-top: 0.2rem;
  font-size: 1.2rem;
}
.metrics-grid small { color: var(--muted); font-weight: 600; }
.forecast-note {
  margin: 0.75rem 0 0;
  color: var(--muted);
  font-size: 0.82rem;
  line-height: 1.5;
}

.detail-head {
  display: flex;
  justify-content: space-between;
  gap: 1rem;
  align-items: flex-start;
}
.group-chip,
.topic-chip,
.tier-pill,
.status-pill,
.mini-tags em {
  display: inline-flex;
  align-items: center;
  border-radius: 6px;
  font-style: normal;
  white-space: nowrap;
}
.group-chip { padding: 0.18rem 0.48rem; background: var(--accent-weak); color: var(--accent); font-weight: 700; }
.topic-chip { padding: 0.18rem 0.46rem; background: var(--panel); color: var(--text-2); }
.quote-box { min-width: 130px; text-align: right; }
.quote-box em { display: block; margin-top: 0.1rem; font-style: normal; font-weight: 700; }
.scenario-switch {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(128px, 1fr));
  margin: 1rem 0;
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow: hidden;
}
.scenario-switch button {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.5rem;
  min-height: 48px;
  border: 0;
  border-right: 1px solid var(--border);
  border-radius: 0;
  background: var(--card);
  color: var(--text-2);
}
.scenario-switch button:last-child { border-right: 0; }
.scenario-switch button.active { background: var(--accent-weak); color: var(--accent); box-shadow: inset 0 -3px 0 var(--accent); }
.scenario-switch button span { font-size: 0.78rem; }
.scenario-switch button strong { font-size: 0.96rem; }
.headline-metrics {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow: hidden;
}
.headline-metrics > div { padding: 0.75rem; border-right: 1px solid var(--border); background: var(--panel); }
.headline-metrics > div:last-child { border-right: 0; }
.headline-metrics span { display: block; color: var(--muted); font-size: 0.72rem; }
.headline-metrics strong { display: block; margin-top: 0.28rem; font-size: 1.08rem; }
.headline-metrics .accent-number { color: var(--accent); }
.tier-bar {
  position: relative;
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: 3px;
  margin: 2rem 0 1rem;
  min-height: 66px;
}
.tier-seg {
  padding: 0.55rem 0.25rem;
  text-align: center;
  border-radius: 6px;
  font-size: 0.75rem;
  color: #fff;
}
.tier-0 { background: #1f8a4c; }
.tier-1 { background: #55a95e; }
.tier-2 { background: #798b3d; }
.tier-3 { background: #b7791f; }
.tier-4 { background: #b4535a; }
.tier-5 { background: #8f3a78; }
.tier-seg.active { outline: 2px solid var(--text); font-weight: 800; }
.tier-label, .tier-price { display: block; }
.tier-price { font-size: 0.66rem; opacity: 0.92; }
.price-marker {
  position: absolute;
  top: -1.65rem;
  transform: translateX(-50%);
  color: var(--warn);
  font-size: 0.76rem;
  font-weight: 700;
  white-space: nowrap;
}
.price-marker span {
  display: block;
  padding: 0.18rem 0.38rem;
  border-radius: 5px;
  background: var(--text);
  color: #fff;
}
.price-marker::after {
  content: "";
  display: block;
  width: 0;
  height: 0;
  margin: 0 auto;
  border-left: 5px solid transparent;
  border-right: 5px solid transparent;
  border-top: 6px solid var(--text);
}
.valuation-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) minmax(330px, 0.75fr);
  gap: 1rem;
  align-items: stretch;
}
.valuation-matrix-wrap { min-width: 0; }
.valuation-matrix { table-layout: fixed; border: 1px solid var(--border); }
.valuation-matrix th,
.valuation-matrix td { padding: 0.62rem 0.45rem; text-align: center; font-variant-numeric: tabular-nums; }
.valuation-matrix th:first-child { width: 150px; text-align: left; background: var(--panel); }
.valuation-matrix thead th { color: var(--text); font-weight: 800; }
.valuation-matrix thead th:not(:first-child) { border-top: 3px solid transparent; }
.valuation-matrix thead .matrix-tier-0 { border-top-color: #1f8a4c; }
.valuation-matrix thead .matrix-tier-1 { border-top-color: #55a95e; }
.valuation-matrix thead .matrix-tier-2 { border-top-color: #798b3d; }
.valuation-matrix thead .matrix-tier-3 { border-top-color: #b7791f; }
.valuation-matrix thead .matrix-tier-4 { border-top-color: #b4535a; }
.valuation-matrix thead .matrix-tier-5 { border-top-color: #8f3a78; }
.valuation-matrix .selected-row td { background: var(--accent-weak); color: var(--accent); font-weight: 800; }
.valuation-matrix th small { display: block; margin-top: 0.15rem; color: var(--muted); font-weight: 500; }
.percentile-line { display: grid; grid-template-columns: auto 1fr auto; gap: 0.6rem; align-items: center; margin-top: 0.75rem; font-size: 0.75rem; color: var(--muted); }
.percentile-line > div { height: 7px; border-radius: 4px; background: var(--panel-2); overflow: hidden; }
.percentile-line i { display: block; height: 100%; background: var(--accent); }
.metrics-grid {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 0.65rem;
}
.eps-chart { min-width: 0; padding: 0.85rem; border: 1px solid var(--border); background: var(--panel); }
.eps-chart-head { display: flex; justify-content: space-between; gap: 0.75rem; align-items: center; }
.eps-chart h3 { margin: 0; font-size: 0.9rem; }
.eps-chart-head > span { display: flex; gap: 0.35rem; align-items: center; color: var(--muted); font-size: 0.66rem; }
.eps-chart-head i { width: 12px; height: 8px; background: var(--accent); }
.eps-chart-head .estimated-key { background: transparent; border: 1px dashed var(--accent); }
.bars { display: flex; align-items: flex-end; gap: 0.2rem; height: 172px; overflow-x: auto; padding: 1.5rem 0 0; }
.bar { width: 18px; min-height: 5px; background: var(--accent); border-radius: 4px 4px 0 0; }
.bar.estimated { background: rgba(0, 113, 227, 0.1); border: 2px dashed var(--accent); }
.bar.negative { background: var(--negative); }
.bar.estimated.negative { background: rgba(224, 39, 28, 0.08); border-color: var(--negative); }
.bar-wrap { position: relative; display: flex; min-width: 24px; flex: 1 0 24px; flex-direction: column; align-items: center; }
.bar-label { width: 24px; margin-top: 0.28rem; font-size: 0.56rem; line-height: 1.05; color: var(--muted); text-align: center; white-space: pre-line; }
.bar-value { font-size: 0.58rem; color: var(--text-2); font-variant-numeric: tabular-nums; }

.board-head {
  display: flex;
  justify-content: space-between;
  gap: 1rem;
  align-items: flex-start;
  margin-bottom: 0.75rem;
}
.filters { justify-content: flex-end; }
.filters input { width: min(330px, 100%); }
.sort-row {
  align-items: center;
  margin-bottom: 0.65rem;
}
.sort-row label { color: var(--muted); display: inline-flex; align-items: center; gap: 0.35rem; }
.tier-filter {
  background: var(--panel);
  color: var(--text);
  border: 1px solid var(--border);
}
.tier-filter.active { outline: 2px solid var(--accent); }
.table-wrap { overflow-x: auto; border: 1px solid var(--border); border-radius: 8px; }
.table-wrap table { min-width: 1050px; }
.load-more {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0.75rem;
  padding: 0.8rem;
  background: var(--card);
}
th { cursor: pointer; user-select: none; }
tbody tr { cursor: pointer; }
.stock-id { font-weight: 800; color: var(--text); }
.stock-cell strong,
.stock-cell .stock-name-link { display: block; font-weight: 700; }
.stock-cell span { display: block; color: var(--muted); font-size: 0.78rem; margin-top: 0.12rem; }
.mini-tags { display: flex; gap: 0.25rem; flex-wrap: wrap; margin-top: 0.28rem; }
.mini-tags em { padding: 0.08rem 0.32rem; background: var(--panel); color: var(--text-2); font-size: 0.68rem; }
.tier-pill, .status-pill { padding: 0.16rem 0.45rem; font-weight: 700; font-size: 0.78rem; }
.tier-special { color: #0b6e3b; background: rgba(31, 138, 76, 0.12); }
.tier-cheap { color: #2f7d32; background: rgba(85, 169, 94, 0.14); }
.tier-fair { color: #6f7729; background: rgba(121, 139, 61, 0.16); }
.tier-high { color: #9a5d00; background: rgba(183, 121, 31, 0.14); }
.tier-expensive { color: #a13d44; background: rgba(180, 83, 90, 0.14); }
.tier-crazy { color: #7a2f68; background: rgba(143, 58, 120, 0.14); }
.tier-unknown { color: var(--muted); background: var(--panel); }
.status-ok_own_pe, .status-ok_peer_pe, .status-ok_peer_ps { color: var(--positive); background: var(--positive-weak); }
.status-insufficient_peers { color: var(--warn); background: var(--warn-weak); }
.status-no_eps, .status-no_shares, .status-no_price, .status-unknown { color: var(--muted); background: var(--panel); }
button.linkish { background: transparent; color: var(--accent); padding: 0; }
.empty { padding: 1rem; margin: 0; }

@media (max-width: 1080px) {
  .valuation-toolbar,
  .board-head,
  .detail-head { flex-direction: column; }
  .quick-search,
  .filters { justify-content: flex-start; }
  .market-strip,
  .metrics-grid,
  .headline-metrics { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .headline-metrics > div:nth-child(3n) { border-right: 0; }
  .valuation-grid { grid-template-columns: 1fr; }
  .quote-box { text-align: left; }
}

@media (max-width: 640px) {
  .market-strip,
  .metrics-grid,
  .headline-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .headline-metrics > div:nth-child(3n) { border-right: 1px solid var(--border); }
  .headline-metrics > div:nth-child(2n) { border-right: 0; }
  .tier-bar { grid-template-columns: repeat(3, 1fr); min-height: 112px; margin-top: 1rem; }
  .price-marker { display: none; }
  .scenario-switch { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .source-list, .case-grid { grid-template-columns: 1fr; }
  .valuation-reason, .no-band, .catalyst-row > div:first-child { flex-direction: column; }
  .valuation-matrix-wrap { overflow-x: auto; }
  .valuation-matrix { min-width: 780px; }
  .quick-search input,
  .filters input,
  .filters select,
  .sort-row select { width: 100%; }
}
</style>
