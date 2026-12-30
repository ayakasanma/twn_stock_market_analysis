<template>
  <div class="seven-factors">
    <div class="card">
      <div class="page-head">
        <div class="page-head-main">
          <div class="page-meta">
            <span v-if="asOf" class="ui-pill accent num">基準日 {{ asOf }}</span>
            <span class="ui-pill muted num">
              {{ isFiltered ? `符合 ${filteredItems.length} / ${items.length} 檔` : `共 ${items.length} 檔` }}
            </span>
          </div>
        </div>
        <div class="page-actions">
          <div class="bull-chips" role="group" aria-label="多頭門檻篩選">
            <button
              v-for="opt in bullOptions"
              :key="opt.value"
              type="button"
              :class="['chip-btn', { active: minBullFilter === opt.value }]"
              @click="minBullFilter = opt.value"
            >
              {{ opt.label }}
            </button>
          </div>
          <input v-model.trim="query" type="search" class="quick-filter" placeholder="篩選代號或名稱" />
          <button type="button" class="btn-ghost btn-sm" :disabled="loading" @click="fetchData(true)">
            {{ loading ? "載入中…" : "重新整理" }}
          </button>
        </div>
      </div>

      <details class="ui-disclosure">
        <summary>七因子組成與技術時機基線</summary>
        <div class="ui-disclosure__body">
          <p class="criteria-line">
            七項因子：最大主力分點、前十大主力平衡、外資連續、投信連續、外資轉向、投信轉向、KD 交叉。「—」代表該項目目前無資料。
          </p>
          <StrategyEvidence
            family="breakout"
            title="七因子模型：技術時機基線"
            note="技術回測僅驗證進場時機基線；表格依各因子實際歷史覆蓋顯示狀態。"
          />
        </div>
      </details>

      <p v-if="error" class="ui-note error">{{ error }}</p>

      <div v-if="filteredItems.length" class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>股票</th>
              <th class="align-right">多 / 空</th>
              <th>七因子總覽</th>
              <th>分點主力</th>
              <th>法人連買賣</th>
              <th>法人轉向</th>
              <th>KD</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in filteredItems" :key="r.stock_id">
              <td>
                <div class="stock-cell-head">
                  <span class="stock-cell-code">{{ r.stock_id }}</span>
                  <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name }}</router-link>
                </div>
              </td>
              <td class="num align-right">
                <div>
                  <strong class="positive">{{ r.count_bull }} 多</strong>
                  <span class="sep">/</span>
                  <span class="negative">{{ r.count_bear }} 空</span>
                </div>
                <small v-if="(r.available_count ?? 0) < 7" class="cell-sub">可用 {{ r.available_count ?? 0 }}/7</small>
              </td>
              <td>
                <FactorStateBadges :items="r.factor_states" compact />
              </td>
              <td class="num">
                <div :title="r.top_branch_ratio == null ? '缺資料' : ''">{{ branchState(r) }}</div>
                <small v-if="r.top10_balance_ratio != null" class="cell-sub">前十大 {{ Number(r.top10_balance_ratio).toFixed(2) }}</small>
              </td>
              <td class="num">
                <div class="pair-cell">
                  <span :class="consecClass(r, 2, r.f3_f_consec)" :title="factorAvailable(r, 2) ? '外資連續買賣日數' : '缺資料'">
                    外 {{ consecText(r, 2, r.f3_f_consec) }}
                  </span>
                  <span :class="consecClass(r, 3, r.f4_t_consec)" :title="factorAvailable(r, 3) ? '投信連續買賣日數' : '缺資料'">
                    投 {{ consecText(r, 3, r.f4_t_consec) }}
                  </span>
                </div>
              </td>
              <td>
                <div class="pair-cell">
                  <span :class="factorAvailable(r, 4) ? turnClass(r.f5_f_turn) : 'muted'" :title="factorAvailable(r, 4) ? '' : '缺資料'">
                    外 {{ factorAvailable(r, 4) ? turnLabel(r.f5_f_turn) : "—" }}
                  </span>
                  <span :class="factorAvailable(r, 5) ? turnClass(r.f6_t_turn) : 'muted'" :title="factorAvailable(r, 5) ? '' : '缺資料'">
                    投 {{ factorAvailable(r, 5) ? turnLabel(r.f6_t_turn) : "—" }}
                  </span>
                </div>
              </td>
              <td :class="kdClass(r)" :title="factorAvailable(r, 6) ? '' : '缺資料'">
                {{ factorAvailable(r, 6) ? (r.kd || "—") : "—" }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else-if="!loading && !error" class="muted empty-copy">
        {{ items.length ? "查無符合篩選條件的股票。" : "尚無資料。" }}
      </p>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, shallowRef, onMounted } from "vue";
import { cachedFetch, fetchJson } from "../stores/apiCache";
import FactorStateBadges from "../components/FactorStateBadges.vue";
import StrategyEvidence from "../components/StrategyEvidence.vue";

const loading = ref(false);
const error = ref("");
const asOf = ref("");
const items = shallowRef([]);
const query = ref("");
const minBullFilter = ref(1);
const url = "/api/screen/seven-factors?min_volume=1000&min_bull=1";

const bullOptions = [
  { label: "全部", value: 1 },
  { label: "≥ 3 多", value: 3 },
  { label: "≥ 4 多", value: 4 },
  { label: "≥ 5 多", value: 5 },
];

const isFiltered = computed(() => Boolean(query.value) || minBullFilter.value > 1);
const filteredItems = computed(() => {
  const q = query.value.toLowerCase();
  return items.value.filter((r) => {
    if ((r.count_bull || 0) < minBullFilter.value) return false;
    if (!q) return true;
    return `${r.stock_id || ""} ${r.name || ""}`.toLowerCase().includes(q);
  });
});

function turnLabel(value) {
  return ({ buy: "轉買", sell: "轉賣", neutral: "—" })[value] || "—";
}
function turnClass(value) {
  return value === "buy" ? "positive" : value === "sell" ? "negative" : "muted";
}
function factorAvailable(row, index) {
  return Array.isArray(row.factor_available) && row.factor_available[index] === true;
}
function consecText(row, index, value) {
  if (!factorAvailable(row, index)) return "—";
  const n = Number(value ?? 0);
  if (!Number.isFinite(n) || n === 0) return "0";
  return `${n > 0 ? "+" : ""}${n} 日`;
}
function consecClass(row, index, value) {
  if (!factorAvailable(row, index)) return "muted";
  const n = Number(value ?? 0);
  return n > 0 ? "positive" : n < 0 ? "negative" : "muted";
}
function kdClass(row) {
  if (!factorAvailable(row, 6) || !row.kd) return "muted";
  return String(row.kd).includes("黃金") ? "positive" : String(row.kd).includes("死亡") ? "negative" : "";
}
function branchState(row) {
  if (row.top_branch_ratio == null) return "—";
  const side = row.top_branch_side === "buy" ? "買" : row.top_branch_side === "sell" ? "賣" : "中性";
  return `${side} ${Number(row.top_branch_ratio * 100).toFixed(1)}%`;
}

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const data = await cachedFetch(url, () => fetchJson(url, { force }), { force });
    asOf.value = data.as_of;
    items.value = (data.items || []).slice().sort((a, b) => (b.count_bull || 0) - (a.count_bull || 0));
  } catch (e) {
    error.value = e.message || "載入失敗";
    items.value = [];
  } finally {
    loading.value = false;
  }
}

onMounted(() => fetchData(false));
</script>

<style scoped>
.quick-filter { min-width: 180px; font-size: 0.84rem; padding: 0.36rem 0.65rem; }
.bull-chips { display: inline-flex; gap: 0.3rem; flex-wrap: wrap; }
.chip-btn {
  padding: 0.32rem 0.7rem;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--card);
  color: var(--text-2);
  font-size: 0.8rem;
  font-weight: 500;
}
.chip-btn:hover { background: var(--panel); color: var(--text); }
.chip-btn.active { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }

.criteria-line { margin: 0 0 0.7rem; font-size: 0.84rem; color: var(--text-2); }
.align-right { text-align: right; white-space: nowrap; }
.sep { margin: 0 0.25rem; color: var(--muted); }
.cell-sub { display: block; margin-top: 0.16rem; color: var(--muted); font-size: 0.74rem; }
.pair-cell { display: flex; flex-direction: column; gap: 0.15rem; font-size: 0.84rem; white-space: nowrap; }
.empty-copy { margin: 0.6rem 0 0; }
table { min-width: 780px; }
</style>
