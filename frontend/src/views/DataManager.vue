<template>
  <div class="data-manager">
    <div class="page-head">
      <div class="page-head-main">
        <div class="page-meta">
          <span v-if="status?.coverage?.kline?.latest_date" class="ui-pill accent num">
            最新交易日 {{ status.coverage.kline.latest_date }}
          </span>
          <span v-if="status?.storage?.bytes" class="ui-pill muted num">
            SQLite {{ fmtBytes(status.storage.bytes) }}
          </span>
          <span v-if="isStaticApiMode" class="ui-pill muted">排程自動更新・唯讀</span>
        </div>
      </div>
      <div class="page-actions">
        <button type="button" class="btn-ghost btn-sm" :disabled="loading" @click="loadAll(true)">
          {{ loading ? "更新中…" : "重新整理" }}
        </button>
      </div>
    </div>

    <p v-if="error" class="ui-note error">{{ error }}</p>

    <section class="metrics-grid">
      <div class="metric">
        <span>股票主檔</span>
        <strong class="num">{{ fmt(status?.tradable_stock_total) }}</strong>
        <small>可追蹤四碼標的</small>
      </div>
      <div class="metric">
        <span>K 線已滿 240 根</span>
        <strong class="num">{{ fmt(status?.coverage?.kline?.ready_240_stocks) }}</strong>
        <small class="num">缺 {{ fmt(status?.coverage?.kline?.missing_stocks) }} · 不足 {{ fmt(status?.coverage?.kline?.partial_stocks) }}</small>
      </div>
      <div class="metric">
        <span>K 線總筆數</span>
        <strong class="num">{{ fmt(status?.coverage?.kline?.rows) }}</strong>
        <small class="num">最新 {{ status?.coverage?.kline?.latest_date || "—" }}</small>
      </div>
      <div class="metric">
        <span>TDCC 集保</span>
        <strong class="num">{{ status?.coverage?.custodian?.latest_date || "—" }}</strong>
        <small class="num">{{ fmt(status?.coverage?.custodian?.stocks) }} 檔 · {{ fmt(status?.coverage?.custodian?.rows) }} 筆</small>
      </div>
      <div class="metric">
        <span>ETF 持股</span>
        <strong class="num">{{ status?.coverage?.etf_holdings?.latest_date || "—" }}</strong>
        <small>{{ status?.coverage?.etf_holdings?.can_compare ? "可比較進出變化" : "快照不足兩期" }}</small>
      </div>
      <div class="metric">
        <span>K 線品質稽核</span>
        <strong class="num">{{ status?.coverage?.data_quality?.run_at?.slice(0, 10) || "—" }}</strong>
        <small class="num">修復 {{ fmt(status?.coverage?.data_quality?.fixed_count || 0) }} · 異常 {{ fmt(status?.coverage?.data_quality?.affected_count || 0) }}</small>
      </div>
    </section>

    <section v-if="!isStaticApiMode" class="card update-panel">
      <div class="section-title">
        <h3>背景更新</h3>
        <span class="muted">後端背景執行並自動更新進度</span>
      </div>

      <div class="controls-grid">
        <label>
          K 線根數
          <input v-model.number="bars" type="number" min="60" max="1280" />
        </label>
        <label>
          股票上限
          <input v-model.number="stockLimit" type="number" min="0" max="5000" />
        </label>
        <label>
          並行數
          <input v-model.number="maxWorkers" type="number" min="1" max="10" />
        </label>
      </div>

      <div class="button-row">
        <button type="button" class="btn-sm" @click="startJob('補滿 K 線', klineJobUrl)">
          補滿 K 線
        </button>
        <button
          type="button"
          class="secondary btn-sm"
          @click="startJob('補到最新交易日', `/api/data/catch-up-latest-job?max_workers=${Math.max(1, Math.min(Number(maxWorkers) || 1, 8))}`)"
        >
          補到最新
        </button>
        <button type="button" class="secondary btn-sm" @click="startJob('更新 TDCC 集保', '/api/data/load-custodian-tdcc-job')">
          更新集保
        </button>
        <button
          type="button"
          class="secondary btn-sm"
          @click="startJob('更新 ETF 進出', `/api/etf/ensure-history-job?passive_limit=30&max_workers=${Math.max(1, Math.min(Number(maxWorkers) || 1, 6))}`)"
        >
          更新 ETF
        </button>
        <button type="button" class="secondary btn-sm" @click="startJob('稽核 K 線品質', '/api/data/audit-kline-job?fix=true&lookback_days=45')">
          稽核 K 線
        </button>
      </div>

      <div v-if="jobs.length" class="jobs">
        <div v-for="job in jobs" :key="job.id" class="job-row">
          <div class="job-head">
            <strong>{{ job.label }}</strong>
            <span :class="['job-status', job.status]">{{ jobStatusLabel(job.status) }}</span>
          </div>
          <div class="progress-track">
            <div class="progress-bar" :style="{ width: `${job.progress || 0}%` }"></div>
          </div>
          <div class="job-meta">
            <span>{{ job.message || job.name || "—" }}</span>
            <span class="num">{{ job.progress || 0 }}%</span>
          </div>
          <p v-if="job.error" class="error">{{ job.error }}</p>
        </div>
      </div>
    </section>

    <section class="card">
      <div class="section-title">
        <h3>資料分類</h3>
        <select v-model="categoryGroup" aria-label="篩選資料分類">
          <option value="all">全部分類</option>
          <option value="master">主檔</option>
          <option value="market">行情</option>
          <option value="chips">籌碼</option>
          <option value="etf">ETF</option>
          <option value="derivatives">衍生商品</option>
          <option value="analysis">分析</option>
        </select>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>分類</th>
              <th class="align-right">筆數</th>
              <th class="align-right">檔數</th>
              <th>起始日</th>
              <th>最新日</th>
              <th>狀態</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in filteredCategories" :key="row.key">
              <td>{{ row.label }}</td>
              <td class="num align-right">{{ fmt(row.rows) }}</td>
              <td class="num align-right">{{ fmt(row.stocks ?? row.etf_count) }}</td>
              <td class="num muted">{{ row.first_date || "—" }}</td>
              <td class="num">{{ row.latest_date || "—" }}</td>
              <td>{{ categoryState(row) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="card">
      <div class="section-title">
        <h3>逐股覆蓋率</h3>
        <span class="muted num">{{ filteredStocks.length.toLocaleString() }} / {{ (coverage?.total || 0).toLocaleString() }} 檔</span>
      </div>

      <div class="filters">
        <input v-model.trim="stockQuery" type="search" class="stock-filter-input" placeholder="搜尋代號、名稱或產業" />
        <select v-model="marketFilter" aria-label="篩選市場">
          <option value="all">全部市場</option>
          <option value="twse">上市</option>
          <option value="tpex">上櫃</option>
        </select>
        <div class="status-pills" role="group" aria-label="依 K 線狀態篩選">
          <button
            v-for="pill in statusFilterOptions"
            :key="pill.value"
            type="button"
            :class="['filter-pill', pill.tone, { active: klineFilter === pill.value }]"
            @click="klineFilter = pill.value"
          >
            {{ pill.label }} <span v-if="pill.count != null" class="num">{{ fmt(pill.count) }}</span>
          </button>
        </div>
      </div>

      <p v-if="filteredStocks.length > 300" class="cap-note">
        僅顯示前 300 筆（共 {{ filteredStocks.length.toLocaleString() }} 筆），請輸入關鍵字或點選狀態縮小範圍。
      </p>

      <div class="table-wrap stock-table">
        <table>
          <thead>
            <tr>
              <th>股票</th>
              <th>市場</th>
              <th>K 線狀態</th>
              <th>K 線區間</th>
              <th class="align-right">法人</th>
              <th class="align-right">集保期數</th>
              <th class="align-right">分點</th>
              <th class="align-right">ETF 持有</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in filteredStocks.slice(0, 300)" :key="row.stock_id">
              <td>
                <div class="stock-cell-head">
                  <span class="stock-cell-code">{{ row.stock_id }}</span>
                  <router-link :to="`/chart?stock_id=${row.stock_id}&auto=1`" class="stock-link">
                    {{ row.name || "—" }}
                  </router-link>
                </div>
              </td>
              <td>{{ marketLabel(row.type) }}</td>
              <td class="num">
                <span :class="['status-chip', row.kline_status]">{{ klineStatusText(row.kline_status) }}</span>
                <span class="kline-count">{{ fmt(row.kline_rows) }}</span>
              </td>
              <td class="num muted">{{ row.kline_first || "—" }} → {{ row.kline_latest || "—" }}</td>
              <td class="num align-right">{{ fmt(row.institutional_rows) }}</td>
              <td class="num align-right">{{ fmt(row.custodian_dates) }}</td>
              <td class="num align-right">{{ fmt(row.mainforce_rows) }}</td>
              <td class="num align-right">{{ fmt(row.etf_holder_count) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, shallowRef, watch } from "vue";
import { cachedFetch, fetchJson, invalidate, isStaticApiMode } from "../stores/apiCache";

const loading = ref(false);
const error = ref("");
const status = shallowRef(null);
const coverage = shallowRef(null);
const categoryGroup = ref("all");
const stockQuery = ref("");
const debouncedStockQuery = ref("");
const marketFilter = ref("all");
const klineFilter = ref("all");
const bars = ref(240);
const stockLimit = ref(0);
const maxWorkers = ref(6);
const jobs = ref([]);
let pollTimer = null;
let polling = false;
let searchDebounceTimer = null;
let unmounted = false;

const klineJobUrl = computed(() => {
  const qs = new URLSearchParams({
    bars: String(bars.value || 240),
    limit: String(stockLimit.value || 0),
    only_missing_or_partial: "true",
    max_workers: String(maxWorkers.value || 6),
  });
  return `/api/data/load-sinotrade-kline-job?${qs.toString()}`;
});

const statusFilterOptions = computed(() => [
  { value: "all", label: "全部", count: coverage.value?.total, tone: "" },
  { value: "ready", label: "已滿", count: coverage.value?.status_counts?.ready, tone: "ready" },
  { value: "partial", label: "不足", count: coverage.value?.status_counts?.partial, tone: "partial" },
  { value: "missing", label: "缺少", count: coverage.value?.status_counts?.missing, tone: "missing" },
  { value: "stale", label: "過期", count: coverage.value?.status_counts?.stale, tone: "stale" },
]);

const filteredCategories = computed(() => {
  const rows = status.value?.categories || [];
  if (categoryGroup.value === "all") return rows;
  return rows.filter((row) => row.group === categoryGroup.value);
});

const filteredStocks = computed(() => {
  const q = debouncedStockQuery.value.toLowerCase();
  return (coverage.value?.items || []).filter((row) => {
    const marketOk = marketFilter.value === "all" || row.type === marketFilter.value;
    const statusOk = klineFilter.value === "all" || row.kline_status === klineFilter.value;
    if (!marketOk || !statusOk) return false;
    if (!q) return true;
    const haystack = `${row.stock_id || ""} ${row.name || ""} ${row.industry || ""}`.toLowerCase();
    return haystack.includes(q);
  });
});

watch(stockQuery, (value) => {
  if (searchDebounceTimer != null) window.clearTimeout(searchDebounceTimer);
  searchDebounceTimer = window.setTimeout(() => {
    debouncedStockQuery.value = value;
    searchDebounceTimer = null;
  }, 150);
});

function fmt(v) {
  if (v === null || v === undefined || v === "" || typeof v === "boolean") return "—";
  if (typeof v === "number") return Number.isFinite(v) ? v.toLocaleString() : "—";
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString() : String(v);
}

function fmtBytes(v) {
  if (v === null || v === undefined || v === "") return "—";
  const n = Number(v);
  if (!Number.isFinite(n) || n <= 0) return "—";
  const units = ["B", "KB", "MB", "GB"];
  let cur = n;
  let idx = 0;
  while (cur >= 1024 && idx < units.length - 1) {
    cur /= 1024;
    idx += 1;
  }
  return `${cur.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
}

function marketLabel(type) {
  if (type === "twse") return "上市";
  if (type === "tpex") return "上櫃";
  return type || "—";
}

function klineStatusText(s) {
  return {
    ready: "已滿",
    partial: "不足",
    missing: "缺少",
    stale: "過期",
  }[s] || "—";
}

function jobStatusLabel(s) {
  return {
    pending: "排隊中",
    running: "執行中",
    completed: "已完成",
    failed: "失敗",
  }[s] || s;
}

function categoryState(row) {
  if (row.key === "kline") {
    return `已滿 ${fmt(row.ready_240_stocks)} / 缺 ${fmt(row.missing_stocks)}`;
  }
  if (row.key === "custodian") return row.can_compare ? "可算週變化" : "需兩期";
  if (row.key === "etf_holdings") return row.can_compare ? "可算進出" : "需兩期";
  if (row.key === "data_quality_audit") return `修復 ${fmt(row.fixed_count || 0)} / 異常 ${fmt(row.affected_count || 0)}`;
  return row.rows ? "有資料" : "無資料";
}

async function loadAll(force = false) {
  loading.value = true;
  error.value = "";
  try {
    if (force) {
      invalidate("/api/data/status");
      invalidate("/api/data/coverage/stocks?limit=5000&offset=0");
    }
    const [st, cov] = await Promise.all([
      cachedFetch("/api/data/status", () => fetchJson("/api/data/status", { force }), { force }),
      cachedFetch(
        "/api/data/coverage/stocks?limit=5000&offset=0",
        () => fetchJson("/api/data/coverage/stocks?limit=5000&offset=0", { force }),
        { force },
      ),
    ]);
    if (unmounted) return;
    status.value = st;
    coverage.value = cov;
  } catch (err) {
    if (!unmounted) error.value = err.message || "載入失敗";
  } finally {
    if (!unmounted) loading.value = false;
  }
}

function ensureJobPolling() {
  if (isStaticApiMode || pollTimer != null || unmounted) return;
  pollTimer = window.setInterval(pollJobs, 1200);
}

function stopJobPolling() {
  if (pollTimer != null) {
    window.clearInterval(pollTimer);
    pollTimer = null;
  }
}

async function startJob(label, url) {
  error.value = "";
  try {
    const res = await fetchJson(url, { method: "POST" });
    if (!res.job_id) throw new Error("後端未回傳工作編號");
    jobs.value.unshift({
      id: res.job_id,
      label,
      status: res.status || "pending",
      progress: 0,
      message: "已排入背景執行",
    });
    ensureJobPolling();
    await pollJobs();
  } catch (err) {
    error.value = err.message || "啟動背景工作失敗";
  }
}

async function pollJobs() {
  if (polling || unmounted) return;
  const hasActive = jobs.value.some((job) => !["completed", "failed"].includes(job.status));
  if (!hasActive) {
    stopJobPolling();
    return;
  }
  polling = true;
  try {
    const next = [];
    let completed = false;
    for (const job of jobs.value) {
      if (["completed", "failed"].includes(job.status)) {
        next.push(job);
        continue;
      }
      try {
        const fresh = await fetchJson(`/api/jobs/${job.id}`);
        const merged = { ...job, ...fresh, label: job.label };
        if (merged.status === "completed") completed = true;
        next.push(merged);
      } catch (err) {
        next.push({ ...job, status: "failed", error: err.message || "進度更新失敗" });
      }
    }
    if (unmounted) return;
    jobs.value = next.slice(0, 8);
    if (!jobs.value.some((job) => !["completed", "failed"].includes(job.status))) {
      stopJobPolling();
    }
    if (completed) await loadAll(true);
  } finally {
    polling = false;
  }
}

onMounted(() => {
  loadAll(false);
});

onUnmounted(() => {
  unmounted = true;
  stopJobPolling();
  if (searchDebounceTimer != null) window.clearTimeout(searchDebounceTimer);
});
</script>

<style scoped>
.data-manager { display: grid; gap: 1rem; min-width: 0; }
.data-manager > * { min-width: 0; margin-bottom: 0; }
.data-manager .page-head { margin-bottom: 0; }

.section-title,
.button-row,
.filters,
.job-head,
.job-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.7rem;
  flex-wrap: wrap;
}
.button-row,
.filters { justify-content: flex-start; }
h3 { margin: 0; font-size: 1.02rem; }
.align-right { text-align: right; white-space: nowrap; }

.metrics-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 0.8rem;
}
.metric {
  background: var(--card);
  border: 1px solid rgba(60, 60, 67, 0.06);
  border-radius: var(--radius);
  padding: 1rem 1.1rem;
  display: grid;
  gap: 0.3rem;
  box-shadow: var(--shadow);
}
.metric span { color: var(--muted); font-size: 0.8rem; font-weight: 600; }
.metric small { color: var(--muted); font-size: 0.78rem; }
.metric strong { font-size: 1.42rem; line-height: 1.2; }

.controls-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 0.75rem;
  margin: 0.85rem 0;
}
label {
  display: grid;
  gap: 0.3rem;
  color: var(--text-2);
  font-size: 0.84rem;
}

.jobs { display: grid; gap: 0.7rem; margin-top: 0.9rem; }
.job-row {
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 0.8rem;
  background: var(--panel);
}
.job-status {
  padding: 0.16rem 0.55rem;
  border-radius: 999px;
  background: var(--panel-2);
  color: var(--text-2);
  font-size: 0.76rem;
  font-weight: 600;
}
.job-status.completed { background: var(--positive-weak); color: var(--positive); }
.job-status.failed { background: var(--negative-weak); color: var(--negative); }
.progress-track {
  height: 7px;
  margin: 0.6rem 0 0.35rem;
  border-radius: 999px;
  background: var(--panel-3);
  overflow: hidden;
}
.progress-bar {
  height: 100%;
  border-radius: inherit;
  background: var(--accent);
  transition: width 0.2s ease;
}

.filters { margin-top: 0.8rem; }
.stock-filter-input { min-width: 210px; font-size: 0.86rem; padding: 0.38rem 0.65rem; }
.status-pills { display: flex; gap: 0.35rem; flex-wrap: wrap; }
.filter-pill {
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
  padding: 0.3rem 0.68rem;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--card);
  color: var(--text-2);
  font-size: 0.78rem;
  font-weight: 500;
}
.filter-pill:hover { background: var(--panel); color: var(--text); }
.filter-pill.active { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }
.filter-pill.ready.active { background: var(--positive); border-color: var(--positive); }
.filter-pill.partial.active,
.filter-pill.stale.active { background: var(--warn); border-color: var(--warn); }
.filter-pill.missing.active { background: var(--negative); border-color: var(--negative); }

.cap-note { margin: 0.65rem 0 0; font-size: 0.8rem; color: var(--muted); }
.table-wrap { margin-top: 0.75rem; }
.stock-table { max-height: 640px; }
th, td { white-space: nowrap; }

.status-chip {
  display: inline-flex;
  align-items: center;
  padding: 0.14rem 0.48rem;
  border-radius: 999px;
  background: var(--panel);
  color: var(--text-2);
  font-size: 0.74rem;
  font-weight: 600;
  margin-right: 0.35rem;
}
.status-chip.ready { background: var(--positive-weak); color: var(--positive); }
.status-chip.partial,
.status-chip.stale { background: var(--warn-weak); color: var(--warn); }
.status-chip.missing { background: var(--negative-weak); color: var(--negative); }
.kline-count { font-size: 0.86rem; }

@media (max-width: 900px) {
  .metrics-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 600px) {
  .metrics-grid { grid-template-columns: 1fr; }
  .filters input,
  .filters select { width: 100%; }
}
</style>
