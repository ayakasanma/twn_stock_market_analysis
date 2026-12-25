<template>
  <div class="seven-factors">
    <StrategyEvidence
      family="breakout"
      title="七因子模型：技術時機基線"
      note="七因子本身需要外資、投信與分點歷史，不能用最長十年的 K 線冒充完整七因子回測；此證據只作入場技術基線，表格逐一標示七項資料是否可用。"
    />
    <div class="card">
      <h2>七因子篩選</h2>
      <p class="muted">因子：最大主力、前十大主力、外資連續、投信連續、外資轉向、投信轉向、KD 交叉。</p>
      <button :disabled="loading" @click="fetchData(true)">{{ loading ? "載入中…" : "重新載入" }}</button>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-else-if="asOf" class="muted">基準日：{{ asOf }}</p>
      <table v-if="items.length">
        <thead>
          <tr>
            <th>代碼</th>
            <th>名稱</th>
            <th>多頭數</th>
            <th>空頭數</th>
            <th>資料可用</th>
            <th>七因子狀態</th>
            <th>最大分點</th>
            <th>前十大平衡</th>
            <th>外資連</th>
            <th>投信連</th>
            <th>外資轉向</th>
            <th>投信轉向</th>
            <th>KD</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in items" :key="r.stock_id">
            <td>{{ r.stock_id }}</td>
            <td>
              <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name }}</router-link>
            </td>
            <td class="positive">{{ r.count_bull }}</td>
            <td class="negative">{{ r.count_bear }}</td>
            <td :class="r.available_count === 7 ? 'positive' : 'warn'">{{ r.available_count ?? 0 }} / 7</td>
            <td><FactorStateBadges :items="r.factor_states" /></td>
            <td>{{ branchState(r) }}</td>
            <td>{{ r.top10_balance_ratio != null ? Number(r.top10_balance_ratio).toFixed(2) : "缺資料" }}</td>
            <td>{{ factorValue(r, 2, r.f3_f_consec) }}</td>
            <td>{{ factorValue(r, 3, r.f4_t_consec) }}</td>
            <td :class="factorAvailable(r, 4) ? turnClass(r.f5_f_turn) : 'muted'">{{ factorAvailable(r, 4) ? turnLabel(r.f5_f_turn) : "缺資料" }}</td>
            <td :class="factorAvailable(r, 5) ? turnClass(r.f6_t_turn) : 'muted'">{{ factorAvailable(r, 5) ? turnLabel(r.f6_t_turn) : "缺資料" }}</td>
            <td>{{ factorAvailable(r, 6) ? (r.kd || "未交叉") : "缺資料" }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!loading && !error" class="muted">尚無資料。</p>
    </div>
  </div>
</template>

<script setup>
import { ref, shallowRef, onMounted } from "vue";
import { cachedFetch, fetchJson } from "../stores/apiCache";
import FactorStateBadges from "../components/FactorStateBadges.vue";
import StrategyEvidence from "../components/StrategyEvidence.vue";

const loading = ref(false);
const error = ref("");
const asOf = ref("");
const items = shallowRef([]);
const url = "/api/screen/seven-factors?min_volume=1000&min_bull=1";

function turnLabel(value) {
  return ({ buy: "轉買", sell: "轉賣", neutral: "未轉向" })[value] || "缺資料";
}

function turnClass(value) {
  return value === "buy" ? "positive" : value === "sell" ? "negative" : "muted";
}

function factorAvailable(row, index) {
  return Array.isArray(row.factor_available) && row.factor_available[index] === true;
}

function factorValue(row, index, value) {
  return factorAvailable(row, index) ? (value ?? 0) : "缺資料";
}

function branchState(row) {
  if (row.top_branch_ratio == null) return "缺資料";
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
.seven-factors > .card:last-child { overflow-x: auto; }
table { min-width: 1250px; }
</style>
