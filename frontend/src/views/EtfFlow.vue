<template>
  <div class="etf-flow">
    <div class="card">
      <h2>ETF 每日持股進出</h2>
      <p class="muted">
        持股淨買賣＝該 ETF 當日增減持股估值（Σ 增減張數 × 當日收盤價，反映操作/換股）。
        主動式 ETF 每日揭露全部持股；被動 ETF 追蹤規模前 30 大。
      </p>
      <div class="toolbar">
        <button v-if="!isStaticApiMode" :disabled="loadingJob" @click="loadHoldings">
          {{ loadingJob ? jobMessage || "抓取中…" : "抓取最新持股快照" }}
        </button>
        <button :disabled="loading" class="secondary" @click="fetchAll(true)">重新整理</button>
        <span v-if="jobError" class="error">{{ jobError }}</span>
      </div>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-if="status.needs_load && !loadingJob" class="muted">
        資料庫尚無 ETF 持股快照，正在自動初始化…若久未出現請點「抓取最新持股快照」。
      </p>
      <p v-else-if="status.latest_date && !status.can_compare" class="muted">
        目前僅有 {{ status.snapshot_days }} 個快照日，正在回補歷史以計算每日加減倉…
      </p>
      <p v-else-if="status.can_compare" class="muted">
        已可計算每日加減倉（{{ status.snapshot_days }} 個快照日，最新 {{ status.latest_date }}）。
      </p>
    </div>

    <!-- 每日加減倉明細 -->
    <div class="card">
      <h2>每日 ETF 加減倉明細</h2>
      <p class="muted">各 ETF 相對前一快照日的持股增減（股數 × 收盤價估值）。</p>
      <div class="toolbar">
        <button v-if="!isStaticApiMode" :disabled="loadingHistory" class="secondary" @click="ensureHistory">
          {{ loadingHistory ? "回補中…" : "回補歷史快照" }}
        </button>
        <button :disabled="loading" class="secondary" @click="fetchDailyChanges(true)">重新整理</button>
        <span v-if="dailyChanges.as_of" class="muted">
          {{ dailyChanges.prev_date }} → {{ dailyChanges.as_of }}，共 {{ dailyChanges.count }} 筆異動
        </span>
      </div>
      <p v-if="dailyChanges.message" class="muted">{{ dailyChanges.message }}</p>
      <table v-else-if="dailyChanges.items && dailyChanges.items.length">
        <thead>
          <tr>
            <th>ETF</th><th>代碼</th><th>名稱</th><th>狀態</th>
            <th>增減股數</th><th>估值(元)</th><th>權重%</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in dailyChanges.items" :key="r.etf_id + '-' + r.stock_id">
            <td>
              <a href="#" class="stock-link" @click.prevent="showDiff(r.etf_id)">{{ r.etf_id }}</a>
            </td>
            <td>{{ r.stock_id }}</td>
            <td>
              <router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link>
            </td>
            <td><span :class="statusClass(r.status)">{{ statusLabel(r.status) }}</span></td>
            <td :class="r.change_shares > 0 ? 'positive' : (r.change_shares < 0 ? 'negative' : '')">
              {{ fmtShares(r.change_shares) }}
            </td>
            <td :class="r.change_value > 0 ? 'positive' : (r.change_value < 0 ? 'negative' : '')">
              {{ fmtValue(r.change_value) }}
            </td>
            <td>{{ r.cur_weight_pct ?? "-" }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 個股買賣超排行 -->
    <div class="card">
      <h2>個股買賣超排行（跨 ETF 合計）</h2>
      <div class="toolbar">
        <label>
          回看：
          <select v-model.number="rankDays" @change="fetchRanking(true)">
            <option :value="1">當日</option>
            <option :value="5">5 日</option>
            <option :value="20">20 日</option>
            <option :value="60">60 日</option>
          </select>
        </label>
        <label>
          <input type="checkbox" v-model="onlyActive" @change="fetchRanking(true)" />
          只看主動式 ETF
        </label>
        <span v-if="ranking.as_of" class="muted">基準日：{{ ranking.as_of }}</span>
      </div>
      <p v-if="ranking.message" class="muted">{{ ranking.message }}</p>
      <div v-else class="two-col">
        <div>
          <h3 class="positive">🔴 買超</h3>
          <table>
            <thead>
              <tr><th>代碼</th><th>名稱</th><th>估值(元)</th><th>張數</th><th>ETF 檔數</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in ranking.buys" :key="'b' + r.stock_id">
                <td>{{ r.stock_id }}</td>
                <td><router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link></td>
                <td class="positive">{{ fmtValue(r.total_value) }}</td>
                <td>{{ fmtShares(r.total_change_shares) }}</td>
                <td>{{ r.etf_count }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div>
          <h3 class="negative">🟢 賣超</h3>
          <table>
            <thead>
              <tr><th>代碼</th><th>名稱</th><th>估值(元)</th><th>張數</th><th>ETF 檔數</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in ranking.sells" :key="'s' + r.stock_id">
                <td>{{ r.stock_id }}</td>
                <td><router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link></td>
                <td class="negative">{{ fmtValue(r.total_value) }}</td>
                <td>{{ fmtShares(r.total_change_shares) }}</td>
                <td>{{ r.etf_count }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- 個股反查 -->
    <div class="card">
      <h2>用個股反查 ETF</h2>
      <div class="toolbar">
        <StockSearch v-model="lookupInput" placeholder="輸入股票代號或名稱" @submit="lookupStock(lookupInput)" />
        <button @click="lookupStock(lookupInput)">查詢</button>
      </div>
      <div v-if="lookup && lookup.stock_id">
        <p class="muted">{{ lookup.stock_id }} 被 {{ lookup.holder_count }} 檔 ETF 持有</p>
        <table v-if="lookup.items?.length">
          <thead>
            <tr><th>ETF</th><th>名稱</th><th>類型</th><th>持股日</th><th>權重%</th><th>持有股數</th><th>最近增減</th></tr>
          </thead>
          <tbody>
            <tr v-for="r in lookup.items" :key="r.etf_id">
              <td>{{ r.etf_id }}</td>
              <td><a href="#" class="stock-link" @click.prevent="showDiff(r.etf_id)">{{ r.etf_name }}</a></td>
              <td>{{ r.is_active ? "主動" : "被動" }}</td>
              <td>{{ r.as_of }}</td>
              <td>{{ r.weight_pct }}</td>
              <td>{{ fmtShares(r.shares, true) }}</td>
              <td :class="r.change_shares > 0 ? 'positive' : (r.change_shares < 0 ? 'negative' : '')">
                {{ r.change_shares != null ? fmtShares(r.change_shares) : "-" }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- ETF 卡片列表 -->
    <div class="card">
      <h2>ETF 卡片列表</h2>
      <div class="toolbar">
        <label>
          <select v-model="cardFilter" @change="fetchOverview(true)">
            <option value="">全部</option>
            <option value="active">主動式</option>
            <option value="passive">被動式</option>
          </select>
        </label>
      </div>
      <p v-if="loading && !overview.length" class="muted">載入 ETF 卡片中…</p>
      <p v-else-if="!overview.length && !loading" class="muted">
        尚無 ETF 持股資料。
        <button class="inline-btn" :disabled="loadingJob" @click="quickLoad">立即抓取（同步 10 檔）</button>
        或點上方「抓取最新持股快照」載入全部。
      </p>
      <div class="cards">
        <div v-for="e in overview" :key="e.etf_id" class="etf-card" @click="showDiff(e.etf_id)">
          <div class="etf-card-head">
            <strong>{{ e.etf_id }} {{ e.name }}</strong>
            <span class="tag" :class="e.is_active ? 'tag-active' : 'tag-passive'">
              {{ e.is_active ? "主動" : "被動" }}
            </span>
          </div>
          <p class="muted small">持股日：{{ e.as_of }}｜持股 {{ e.holdings_count }} 檔｜異動 {{ e.changed_count }} 筆</p>
          <template v-if="e.is_baseline">
            <p class="muted small">首日快照 — 重倉股（隔日可算進出）</p>
            <div class="small">
              <span v-for="t in e.top_holdings" :key="'th' + t.stock_id" class="chip chip-hold">
                {{ t.stock_name }} {{ t.weight_pct }}%
              </span>
            </div>
          </template>
          <template v-else>
            <p :class="e.net_buy_value > 0 ? 'positive' : (e.net_buy_value < 0 ? 'negative' : 'muted')">
              持股淨買賣：{{ fmtValue(e.net_buy_value) }}
            </p>
            <div class="small">
              <span v-for="t in e.top_buys" :key="'tb' + t.stock_id" class="chip chip-buy">
                {{ t.stock_name }} +{{ fmtValue(t.value) }}
              </span>
              <span v-for="t in e.top_sells" :key="'ts' + t.stock_id" class="chip chip-sell">
                {{ t.stock_name }} {{ fmtValue(t.value) }}
              </span>
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- 單一 ETF 持股增減明細 -->
    <div v-if="diff && diff.etf_id" class="card">
      <h2>{{ diff.etf_id }} 持股增減明細</h2>
      <p class="muted">
        快照日：{{ diff.as_of }}（vs {{ diff.prev_date || "無前一快照" }}）｜
        <template v-if="diff.is_baseline">首日快照，以下為重倉股清單</template>
        <template v-else>
          淨買賣估值：<span :class="diff.net_buy_value > 0 ? 'positive' : 'negative'">{{ fmtValue(diff.net_buy_value) }}</span>
        </template>
      </p>
      <table>
        <thead>
          <tr>
            <th>代碼</th><th>名稱</th><th>狀態</th><th>前次股數</th><th>目前股數</th>
            <th>增減股數</th><th>估值(元)</th><th>權重%</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in diffItemsShown" :key="r.stock_id">
            <td>{{ r.stock_id }}</td>
            <td><router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link></td>
            <td>
              <span :class="statusClass(r.status)">{{ statusLabel(r.status) }}</span>
            </td>
            <td>{{ fmtShares(r.prev_shares, true) }}</td>
            <td>{{ fmtShares(r.cur_shares, true) }}</td>
            <td :class="r.change_shares > 0 ? 'positive' : (r.change_shares < 0 ? 'negative' : '')">
              {{ fmtShares(r.change_shares) }}
            </td>
            <td :class="r.change_value > 0 ? 'positive' : (r.change_value < 0 ? 'negative' : '')">
              {{ fmtValue(r.change_value) }}
            </td>
            <td>{{ r.cur_weight_pct ?? "-" }}</td>
          </tr>
        </tbody>
      </table>
      <label class="muted small">
        <input type="checkbox" v-model="showUnchanged" /> 顯示未異動持股
      </label>
    </div>

    <!-- ETF 重倉股排行 -->
    <div class="card">
      <h2>📊 ETF 重倉股排行（被最多 ETF 持有）</h2>
      <table v-if="topHoldings.items && topHoldings.items.length">
        <thead>
          <tr><th>#</th><th>代碼</th><th>名稱</th><th>ETF 檔數</th><th>合計權重%</th><th>平均權重%</th></tr>
        </thead>
        <tbody>
          <tr v-for="(r, i) in topHoldings.items" :key="r.stock_id">
            <td>{{ i + 1 }}</td>
            <td>{{ r.stock_id }}</td>
            <td><router-link :to="chartLink(r.stock_id)" class="stock-link">{{ r.stock_name }}</router-link></td>
            <td>{{ r.etf_count }}</td>
            <td>{{ r.total_weight_pct }}</td>
            <td>{{ r.avg_weight_pct }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else class="muted">尚無資料。</p>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from "vue";
import { cachedFetch, fetchJson, invalidatePrefix, isStaticApiMode } from "../stores/apiCache";
import StockSearch from "../components/StockSearch.vue";

const loading = ref(false);
const error = ref("");
const loadingJob = ref(false);
const jobMessage = ref("");
const jobError = ref("");

const overview = ref([]);
const cardFilter = ref("");
const ranking = ref({});
const rankDays = ref(1);
const onlyActive = ref(true);
const topHoldings = ref({});
const lookup = ref(null);
const lookupInput = ref("");
const diff = ref(null);
const showUnchanged = ref(false);
const status = ref({ needs_load: false, can_compare: false });
const dailyChanges = ref({});
const loadingHistory = ref(false);

const diffItemsShown = computed(() => {
  if (!diff.value?.items) return [];
  if (diff.value.is_baseline) return diff.value.items;
  return showUnchanged.value
    ? diff.value.items
    : diff.value.items.filter((x) => x.status !== "unchanged");
});

function fmtValue(v) {
  if (v == null) return "-";
  const abs = Math.abs(v);
  const sign = v > 0 ? "+" : v < 0 ? "-" : "";
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)} 億`;
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(1)} 萬`;
  return `${sign}${abs.toLocaleString()}`;
}

function fmtShares(v, plain = false) {
  if (v == null) return "-";
  const lots = v / 1000;
  const sign = !plain && lots > 0 ? "+" : "";
  return `${sign}${lots.toLocaleString(undefined, { maximumFractionDigits: 1 })} 張`;
}

function statusLabel(s) {
  return { added: "新建倉", removed: "清倉", increased: "加碼", decreased: "減碼", unchanged: "持平", baseline: "首日快照" }[s] || s;
}

function statusClass(s) {
  if (s === "added" || s === "increased") return "positive";
  if (s === "removed" || s === "decreased") return "negative";
  return "muted";
}

function chartLink(stockId) {
  return `/chart?stock_id=${encodeURIComponent(stockId)}`;
}

async function fetchStatus() {
  try {
    status.value = await fetchJson("/api/etf/status");
  } catch {
    status.value = { needs_load: true, can_compare: false };
  }
}

async function fetchOverview(force = false) {
  const q = cardFilter.value === "active" ? "?only_active=true" : cardFilter.value === "passive" ? "?only_active=false" : "";
  const data = await cachedFetch(`etf/overview${q}`, () => fetchJson(`/api/etf/overview${q}`), { force });
  overview.value = data.items || [];
}

async function fetchRanking(force = false) {
  const q = `?days=${rankDays.value}&only_active=${onlyActive.value}`;
  ranking.value = await cachedFetch(`etf/flow-ranking${q}`, () => fetchJson(`/api/etf/flow-ranking${q}`), { force });
}

async function fetchTopHoldings(force = false) {
  topHoldings.value = await cachedFetch("etf/top-holdings", () => fetchJson("/api/etf/top-holdings"), { force });
}

async function fetchDailyChanges(force = false) {
  const q = `?only_active=${onlyActive.value}`;
  dailyChanges.value = await cachedFetch(
    `etf/daily-changes${q}`,
    () => fetchJson(`/api/etf/daily-changes${q}`),
    { force }
  );
}

async function ensureHistory() {
  loadingHistory.value = true;
  try {
    await fetchJson("/api/etf/ensure-history", { method: "POST" });
    await fetchStatus();
    invalidatePrefix("etf/");
    await fetchAll(true);
    await fetchDailyChanges(true);
  } catch (e) {
    error.value = e.message || "回補失敗";
  } finally {
    loadingHistory.value = false;
  }
}

async function fetchAll(force = false) {
  loading.value = true;
  error.value = "";
  try {
    if (force) invalidatePrefix("etf/");
    await Promise.all([
      fetchOverview(force),
      fetchRanking(force),
      fetchTopHoldings(force),
      fetchDailyChanges(force),
    ]);
  } catch (e) {
    error.value = e.message || "載入失敗";
  } finally {
    loading.value = false;
  }
}

async function lookupStock(sid) {
  const id = String(sid || "").trim();
  if (!id) return;
  lookupInput.value = id;
  try {
    const payload = await fetchJson(`/api/stocks/${encodeURIComponent(id)}/analysis`);
    lookup.value = payload?.etf || { stock_id: id, holder_count: 0, items: [] };
  } catch (e) {
    error.value = e.message || "查詢失敗";
  }
}

async function showDiff(etfId) {
  try {
    diff.value = await fetchJson(`/api/etf/${etfId}/diff`);
  } catch (e) {
    error.value = e.message || "查詢失敗";
  }
}

async function quickLoad() {
  loadingJob.value = true;
  jobError.value = "";
  try {
    await fetchJson("/api/etf/load-holdings-sync?limit=10", { method: "POST" });
    await fetchStatus();
    await fetchAll(true);
  } catch (e) {
    jobError.value = e.message || "快速載入失敗";
  } finally {
    loadingJob.value = false;
  }
}

async function loadHoldings() {
  loadingJob.value = true;
  jobError.value = "";
  jobMessage.value = "啟動中…";
  try {
    const { job_id } = await fetchJson("/api/etf/load-holdings", { method: "POST" });
    // 輪詢 job 進度
    for (;;) {
      await new Promise((r) => setTimeout(r, 2500));
      const job = await fetchJson(`/api/jobs/${job_id}`);
      jobMessage.value = job.message || "";
      if (job.status === "completed") {
        jobMessage.value = "";
        await fetchStatus();
        await fetchAll(true);
        break;
      }
      if (job.status === "failed") {
        jobError.value = job.error || "抓取失敗";
        break;
      }
    }
  } catch (e) {
    jobError.value = e.message || "抓取失敗";
  } finally {
    loadingJob.value = false;
  }
}

onMounted(async () => {
  await fetchStatus();
  if (isStaticApiMode) {
    await fetchAll(false);
    return;
  }
  if (!status.value.can_compare) {
    await ensureHistory();
  } else {
    await fetchAll(false);
    if (status.value.needs_load && !overview.value.length) {
      await quickLoad();
    }
  }
});
</script>

<style scoped>
.toolbar { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; margin-bottom: 0.75rem; }
.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; }
@media (max-width: 900px) { .two-col { grid-template-columns: 1fr; } }
.cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 0.75rem; }
.etf-card {
  background: var(--panel);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  padding: 0.85rem;
  cursor: pointer;
  transition: border-color 0.15s, transform 0.12s, box-shadow 0.15s;
}
.etf-card:hover { border-color: var(--accent); transform: translateY(-1px); box-shadow: var(--shadow); }
.etf-card-head { display: flex; justify-content: space-between; align-items: center; }
.tag { font-size: 0.72rem; padding: 0.12rem 0.55rem; border-radius: 999px; font-weight: 600; }
.tag-active { background: var(--accent-weak); color: var(--accent); }
.tag-passive { background: var(--panel-2); color: var(--muted); }
.chip { display: inline-block; font-size: 0.75rem; padding: 0.1rem 0.5rem; margin: 0.15rem 0.2rem 0 0; border-radius: 999px; font-weight: 500; }
.chip-buy { background: var(--positive-weak); color: var(--positive); }
.chip-sell { background: var(--negative-weak); color: var(--negative); }
.chip-hold { background: var(--accent-weak); color: var(--accent); }
.inline-btn {
  background: var(--panel-2); border: none; color: var(--accent);
  padding: 0.2rem 0.65rem; border-radius: 999px; cursor: pointer; font-size: 0.85rem; margin-left: 0.25rem;
}
.inline-btn:hover { background: var(--panel-3); }
.small { font-size: 0.82rem; }
h3 { margin: 0.25rem 0 0.5rem; font-size: 1rem; }
</style>
