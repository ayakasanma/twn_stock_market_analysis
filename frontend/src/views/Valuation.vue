<template>
  <div class="valuation-page">
    <section class="valuation-toolbar">
      <div>
        <p class="eyebrow">VALUATION BOARD</p>
        <h2>台股價值估值總表</h2>
        <p class="muted">以五年月均本益比分位與預估 EPS 建立六階估值帶。</p>
      </div>
      <form class="quick-search" @submit.prevent="loadStock">
        <input
          v-model.trim="searchId"
          type="text"
          inputmode="numeric"
          placeholder="輸入股票代號"
          maxlength="8"
        />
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

    <section v-if="detail" class="detail-panel">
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
          <em :class="tierClass(detail.snapshot?.tier)">{{ detail.snapshot?.tier || "-" }}</em>
        </div>
      </div>

      <div class="tier-bar" v-if="detail.snapshot?.tier">
        <div
          v-for="(t, i) in tierNames"
          :key="t"
          class="tier-seg"
          :class="['tier-' + i, { active: detail.snapshot.tier === t }]"
        >
          <span class="tier-label">{{ t }}</span>
          <span class="tier-price" v-if="priceLabels[i]">{{ priceLabels[i] }}</span>
        </div>
        <div v-if="detail.snapshot.current_close" class="price-marker" :style="{ left: markerLeft + '%' }">
          ▲ {{ fmt(detail.snapshot.current_close, 1) }}
        </div>
      </div>

      <div class="metrics-grid">
        <div><span>前瞻 EPS（基準）</span><strong>{{ fmt(detail.snapshot?.forecast_eps, 2) }}</strong></div>
        <div><span>景氣上緣 EPS</span><strong>{{ fmt(detail.snapshot?.forecast_high_eps, 2) }}</strong></div>
        <div><span>TTM EPS</span><strong>{{ fmt(detail.snapshot?.ttm_eps ?? detail.estimates?.ttm, 2) }}</strong></div>
        <div><span>目前 PE</span><strong>{{ fmt(detail.snapshot?.current_pe, 1) }}</strong></div>
        <div><span>PE 百分位</span><strong>{{ fmt(detail.snapshot?.pe_percentile, 1) }}%</strong></div>
        <div><span>估值情境</span><strong>{{ detail.snapshot?.tier || "-" }}<small v-if="detail.snapshot?.cycle_tier"> / 上緣 {{ detail.snapshot.cycle_tier }}</small></strong></div>
        <div><span>模型信心</span><strong>{{ forecastConfidenceLabel(detail.snapshot?.forecast_confidence) }}</strong></div>
      </div>

      <p v-if="detail.snapshot?.forecast_method" class="forecast-note">
        {{ forecastMethodLabel(detail.snapshot.forecast_method) }}
        <span v-if="detail.snapshot?.forecast_low_eps != null && detail.snapshot?.forecast_high_eps != null">
          ｜情境區間 {{ fmt(detail.snapshot.forecast_low_eps, 2) }} - {{ fmt(detail.snapshot.forecast_high_eps, 2) }} EPS
        </span>
      </p>

      <div class="eps-chart" v-if="detail.estimates?.recent_quarters?.length">
        <h3>近季 EPS</h3>
        <div class="bars">
          <div v-for="q in detail.estimates.recent_quarters" :key="q.date" class="bar-wrap">
            <div class="bar" :style="{ height: barHeight(q.eps) + 'px' }" :title="`${q.date}: ${q.eps}`" />
            <span class="bar-label">{{ q.quarter ? "Q" + q.quarter : q.date.slice(5) }}</span>
          </div>
        </div>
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
            <option value="ok">可估</option>
            <option value="insufficient_history">歷史不足</option>
            <option value="no_eps">缺 EPS</option>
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
              <th @click="setSort('current_pe')">PE</th>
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
              <td>{{ fmt(rowPe(r), 1) }}</td>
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

const route = useRoute();
const router = useRouter();

const tierNames = ["特價", "便宜", "合理", "偏高", "昂貴", "瘋狂"];
const tierRank = Object.fromEntries(tierNames.map((x, i) => [x, i]));
const grades = ["S", "AA", "A", "B"];

const searchId = ref("2330");
const tableSearch = ref("");
const detail = ref(null);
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
    withBand: rows.filter((r) => r.status === "ok" && tierRank[r.tier] != null).length,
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

const bounds = computed(() => {
  const s = detail.value?.snapshot || {};
  return [s.price_b1, s.price_b2, s.price_b3, s.price_b4, s.price_b5].filter((x) => x != null);
});

const priceLabels = computed(() => {
  const s = detail.value?.snapshot || {};
  return [s.price_b1, s.price_b2, s.price_b3, s.price_b4, s.price_b5].map((x) =>
    x != null ? Number(x).toFixed(0) : ""
  );
});

const markerLeft = computed(() => {
  const price = detail.value?.snapshot?.current_close;
  const b = bounds.value;
  if (!price || !b.length) return 50;
  const lo = Math.min(...b, price) * 0.9;
  const hi = Math.max(...b, price) * 1.1;
  return Math.min(98, Math.max(2, ((price - lo) / (hi - lo)) * 100));
});

function fmt(v, digits = 2) {
  if (v == null || Number.isNaN(Number(v))) return "-";
  return Number(v).toFixed(digits);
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
    ok: "可估",
    insufficient_history: "歷史不足",
    no_eps: "缺 EPS",
    no_price: "缺價格",
  }[status] || "未知";
}

function rangeLabel(r) {
  const lo = r.price_b2;
  const hi = r.price_b3;
  if (lo == null || hi == null) return "-";
  return `${fmt(lo, 0)} - ${fmt(hi, 0)}`;
}

function barHeight(eps) {
  const vals = detail.value?.estimates?.recent_quarters || [];
  const max = Math.max(...vals.map((q) => Math.abs(q.eps)), 1);
  return Math.max(4, (Math.abs(eps) / max) * 80);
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
  }[method] || method;
}

function forecastConfidenceLabel(value) {
  return { medium: "中", low_medium: "低至中", low: "低" }[value] || "-";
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
    estimates: {
      forecast_method: row.forecast_method || "",
      ttm: row.ttm_eps,
      forecast_low_eps: row.forecast_low_eps,
      forecast_high_eps: row.forecast_high_eps,
      forecast_confidence: row.forecast_confidence,
      recent_quarters: index.recent_quarters || [],
    },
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
  if (isStaticApiMode) {
    if (!row) error.value = "靜態快取尚未包含這檔股票的估值資料";
    router.replace({ query: { stock_id: sid } });
    loading.value = false;
    return;
  }
  try {
    const payload = await cachedFetch(`/api/valuation/${encodeURIComponent(sid)}`, () =>
      fetchJson(`/api/valuation/${encodeURIComponent(sid)}`)
    );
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
    router.replace({ query: { stock_id: sid } });
  } catch (e) {
    if (!row) error.value = e.message || "載入估值卡失敗";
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
.tier-bar {
  position: relative;
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: 3px;
  margin: 1.5rem 0 1rem;
  min-height: 58px;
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
  top: -1.25rem;
  transform: translateX(-50%);
  color: var(--warn);
  font-size: 0.76rem;
  font-weight: 700;
  white-space: nowrap;
}
.metrics-grid {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 0.65rem;
}
.eps-chart { margin-top: 1rem; }
.eps-chart h3 { margin: 0 0 0.5rem; font-size: 0.95rem; }
.bars { display: flex; align-items: flex-end; gap: 0.5rem; height: 100px; }
.bar { width: 26px; background: var(--accent); border-radius: 5px 5px 0 0; }
.bar-wrap { display: flex; flex-direction: column; align-items: center; }
.bar-label { font-size: 0.65rem; color: var(--muted); }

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
.status-ok { color: var(--positive); background: var(--positive-weak); }
.status-insufficient_history { color: var(--warn); background: var(--warn-weak); }
.status-no_eps, .status-no_price, .status-unknown { color: var(--muted); background: var(--panel); }
button.linkish { background: transparent; color: var(--accent); padding: 0; }
.empty { padding: 1rem; margin: 0; }

@media (max-width: 1080px) {
  .valuation-toolbar,
  .board-head,
  .detail-head { flex-direction: column; }
  .quick-search,
  .filters { justify-content: flex-start; }
  .market-strip,
  .metrics-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .quote-box { text-align: left; }
}

@media (max-width: 640px) {
  .market-strip,
  .metrics-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .tier-bar { grid-template-columns: repeat(3, 1fr); min-height: 112px; margin-top: 1rem; }
  .price-marker { display: none; }
  .quick-search input,
  .filters input,
  .filters select,
  .sort-row select { width: 100%; }
}
</style>
