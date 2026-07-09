<template>
  <div class="valuation">
    <div class="card">
      <h2>量化估值表</h2>
      <p class="muted">
        以歷史月均本益比六等分位 × 預估 EPS，計算六階合理價區間（仿 freemanstock 方法論）。
      </p>
      <form class="search-row" @submit.prevent="loadStock">
        <input
          v-model.trim="searchId"
          type="text"
          inputmode="numeric"
          placeholder="股票代號，例如 2330"
          maxlength="8"
        />
        <button type="submit" :disabled="loading">查詢估值</button>
        <button v-if="!isStaticApiMode" type="button" class="secondary" :disabled="rebuildLoading" @click="rebuildAll">
          {{ rebuildLoading ? "重建中..." : "重建全市場估值" }}
        </button>
        <button v-if="!isStaticApiMode" type="button" class="secondary" :disabled="bootstrapLoading" @click="bootstrapFree">
          {{ bootstrapLoading ? bootstrapStage : "一鍵載入免費資料（K線+EPS）" }}
        </button>
      </form>
      <div v-if="bootstrapLoading" class="progress-outer">
        <div class="progress-inner" :style="{ width: bootstrapPct + '%' }"></div>
      </div>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-if="message" class="positive">{{ message }}</p>
    </div>

    <div v-if="detail" class="card valuation-card">
      <h2>{{ detail.name }}（{{ detail.stock_id }}）</h2>
      <p class="muted">基準日 {{ detail.as_of }} · 預估法 {{ detail.estimates?.forecast_method }}</p>

      <div class="tier-bar" v-if="detail.snapshot?.tier">
        <div
          v-for="(t, i) in detail.tiers"
          :key="t"
          class="tier-seg"
          :class="['tier-' + i, { active: detail.snapshot.tier === t }]"
        >
          <span class="tier-label">{{ t }}</span>
          <span class="tier-price" v-if="priceLabels[i]">{{ priceLabels[i] }}</span>
        </div>
        <div
          v-if="detail.snapshot.current_close"
          class="price-marker"
          :style="{ left: markerLeft + '%' }"
        >
          ▲ {{ detail.snapshot.current_close }}
        </div>
      </div>

      <div class="metrics">
        <div><span class="muted">目前價</span><strong>{{ detail.snapshot?.current_close ?? "-" }}</strong></div>
        <div><span class="muted">估值帶</span><strong :class="tierClass(detail.snapshot?.tier)">{{ detail.snapshot?.tier ?? "-" }}</strong></div>
        <div><span class="muted">預估 EPS</span><strong>{{ fmt(detail.snapshot?.forecast_eps) }}</strong></div>
        <div><span class="muted">TTM EPS</span><strong>{{ fmt(detail.estimates?.ttm) }}</strong></div>
        <div><span class="muted">EPS 分級</span><strong>{{ detail.snapshot?.eps_grade ?? "-" }}</strong></div>
        <div><span class="muted">PE 百分位</span><strong>{{ fmt(detail.snapshot?.pe_percentile, 1) }}%</strong></div>
      </div>

      <div class="eps-methods">
        <button
          v-for="m in methods"
          :key="m.key"
          :class="{ active: forecastMethod === m.key }"
          @click="forecastMethod = m.key"
        >
          {{ m.label }}: {{ fmt(methodValue(m.key)) }}
        </button>
      </div>

      <div class="eps-chart" v-if="detail.estimates?.recent_quarters?.length">
        <h3>近季 EPS</h3>
        <div class="bars">
          <div
            v-for="q in detail.estimates.recent_quarters"
            :key="q.date"
            class="bar-wrap"
          >
            <div
              class="bar"
              :style="{ height: barHeight(q.eps) + 'px' }"
              :title="`${q.date}: ${q.eps}`"
            />
            <span class="bar-label">{{ q.quarter ? 'Q'+q.quarter : q.date.slice(5) }}</span>
          </div>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>EPS 精選排行榜</h2>
      <div class="tabs">
        <button
          v-for="g in grades"
          :key="g"
          :class="{ active: activeGrade === g }"
          @click="setGrade(g)"
        >
          {{ g === "ALL" ? "全部" : g + "級" }}
        </button>
      </div>
      <table v-if="rankItems.length">
        <thead>
          <tr>
            <th>代碼</th>
            <th>名稱</th>
            <th>EPS 分級</th>
            <th>預估 EPS</th>
            <th>目前價</th>
            <th>估值帶</th>
            <th>PE 百分位</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in rankItems" :key="r.stock_id" @click="selectRow(r.stock_id)">
            <td>{{ r.stock_id }}</td>
            <td>{{ r.name || "-" }}</td>
            <td>{{ r.eps_grade || "-" }}</td>
            <td>{{ fmt(r.forecast_eps) }}</td>
            <td>{{ fmt(r.current_close) }}</td>
            <td :class="tierClass(r.tier)">{{ r.tier || "-" }}</td>
            <td>{{ fmt(r.pe_percentile, 1) }}%</td>
            <td><button class="linkish" @click.stop="selectRow(r.stock_id)">估值卡</button></td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="isStaticApiMode" class="muted">尚無估值資料，等待下一次靜態資料排程更新。</p>
      <p v-else class="muted">尚無估值資料，請先按「重建全市場估值」。</p>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from "vue";
import { useRoute, useRouter } from "vue-router";
import { cachedFetch, fetchJson, isStaticApiMode } from "../stores/apiCache";

const route = useRoute();
const router = useRouter();

const searchId = ref("2330");
const detail = ref(null);
const rankItems = ref([]);
const loading = ref(false);
const rebuildLoading = ref(false);
const bootstrapLoading = ref(false);
const bootstrapStage = ref("");
const bootstrapPct = ref(0);
const error = ref("");
const message = ref("");
const activeGrade = ref("ALL");
const forecastMethod = ref("ttm");
const grades = ["ALL", "S", "AA", "A", "B"];

const methods = [
  { key: "ttm", label: "TTM" },
  { key: "ytd_annualized", label: "YTD年化" },
  { key: "revenue_adjusted", label: "營收修正" },
];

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

function methodValue(key) {
  const e = detail.value?.estimates || {};
  if (key === "ttm") return e.ttm;
  if (key === "ytd_annualized") return e.ytd_annualized;
  return e.revenue_adjusted;
}

function tierClass(tier) {
  if (!tier) return "muted";
  if (tier === "特價" || tier === "便宜") return "positive";
  if (tier === "昂貴" || tier === "瘋狂") return "negative";
  return "";
}

function barHeight(eps) {
  const max = Math.max(...(detail.value?.estimates?.recent_quarters || []).map((q) => Math.abs(q.eps)), 1);
  return Math.max(4, (Math.abs(eps) / max) * 80);
}

async function loadStock() {
  const sid = searchId.value.trim();
  if (!sid) return;
  loading.value = true;
  error.value = "";
  try {
    detail.value = await cachedFetch(`/api/valuation/${encodeURIComponent(sid)}`, () =>
      fetchJson(`/api/valuation/${encodeURIComponent(sid)}`)
    );
    router.replace({ query: { stock_id: sid } });
  } catch (e) {
    error.value = e.message || "載入失敗";
  } finally {
    loading.value = false;
  }
}

async function loadRank() {
  const q = new URLSearchParams({ sort: "annual_eps_est", limit: "200" });
  if (activeGrade.value !== "ALL") q.set("grade", activeGrade.value);
  if (activeGrade.value === "ALL") q.set("min_eps", "10");
  const url = `/api/valuation?${q}`;
  rankItems.value = (await cachedFetch(url, () => fetchJson(url))).items || [];
}

function setGrade(g) {
  activeGrade.value = g;
  loadRank();
}

function selectRow(sid) {
  searchId.value = sid;
  loadStock();
}

async function bootstrapFree() {
  bootstrapLoading.value = true;
  bootstrapStage.value = "啟動中...";
  bootstrapPct.value = 0;
  message.value = "";
  error.value = "";
  try {
    const r = await fetch(`/api/data/bootstrap-free`, { method: "POST" });
    const data = await r.json();
    if (!r.ok) throw new Error(data?.detail || "初始化失敗");
    const jobId = data.job_id;
    // 全市場載入約需數分鐘，輪詢最多 30 分鐘
    for (let i = 0; i < 900; i++) {
      await new Promise((res) => setTimeout(res, 2000));
      const st = await fetchJson(`/api/jobs/${jobId}`);
      bootstrapStage.value = st.message || "執行中...";
      bootstrapPct.value = st.progress || 0;
      if (st.status === "completed") {
        message.value = "免費資料初始化完成，估值表已可使用";
        await loadRank();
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
    const r = await fetch(`/api/valuation/rebuild?background=true`, { method: "POST" });
    const data = await r.json();
    if (!r.ok) throw new Error(data?.detail || "重建失敗");
    const jobId = data.job_id;
    message.value = `背景重建中（job: ${jobId}）...`;
    for (let i = 0; i < 120; i++) {
      await new Promise((res) => setTimeout(res, 2000));
      const st = await fetchJson(`/api/jobs/${jobId}`);
      if (st.status === "completed") {
        message.value = "估值快照重建完成";
        await loadRank();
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
  await loadRank();
  if (searchId.value) await loadStock();
});
</script>

<style scoped>
.search-row, .tabs { display: flex; gap: 0.5rem; flex-wrap: wrap; margin-bottom: 0.75rem; }
.search-row input { flex: 1; min-width: 140px; }
button.active { outline: 3px solid var(--accent-weak); border: 1px solid var(--accent); }
.tier-bar { position: relative; display: grid; grid-template-columns: repeat(6, 1fr); gap: 3px; margin: 1rem 0; min-height: 56px; }
.tier-seg { padding: 0.5rem 0.25rem; text-align: center; border-radius: 8px; font-size: 0.75rem; color: #fff; }
.tier-0 { background: #2f9e55; }
.tier-1 { background: #48b06e; }
.tier-2 { background: #6cbf8b; }
.tier-3 { background: #c99a5b; }
.tier-4 { background: #a45fdd; }
.tier-5 { background: #e0355a; }
.tier-seg.active { outline: 2.5px solid var(--text); font-weight: 700; }
.tier-label { display: block; }
.tier-price { display: block; font-size: 0.65rem; opacity: 0.9; }
.price-marker { position: absolute; top: -1.2rem; transform: translateX(-50%); font-size: 0.75rem; color: var(--warn); font-weight: 600; white-space: nowrap; }
.metrics { display: grid; grid-template-columns: repeat(3, 1fr); gap: 0.75rem; margin: 1rem 0; }
.metrics div { background: var(--panel); padding: 0.6rem; border-radius: var(--radius-sm); }
.eps-methods { display: flex; gap: 0.5rem; flex-wrap: wrap; margin-bottom: 1rem; }
.bars { display: flex; align-items: flex-end; gap: 0.5rem; height: 100px; }
.bar { width: 28px; background: var(--accent); border-radius: 6px 6px 0 0; }
.bar-wrap { display: flex; flex-direction: column; align-items: center; }
.bar-label { font-size: 0.65rem; color: var(--muted); }
button.linkish { background: transparent; color: var(--accent); padding: 0; }
tr { cursor: pointer; }
.progress-outer { height: 8px; background: var(--panel-2); border-radius: 4px; overflow: hidden; margin-top: 0.5rem; }
.progress-inner { height: 100%; background: var(--positive); transition: width 0.5s; }
</style>
