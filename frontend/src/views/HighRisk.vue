<template>
  <div class="high-risk">
    <div class="card">
      <h2>高危險出貨股</h2>
      <p class="muted">四特徵至少三項：短線漲多、主力持續賣超、散戶持續買超、集保戶數大增。</p>
      <button :disabled="loading" @click="fetchData(true)">{{ loading ? "載入中…" : "重新載入" }}</button>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-else-if="asOf" class="muted">基準日：{{ asOf }}</p>
      <table v-if="items.length">
        <thead>
          <tr>
            <th>代碼</th>
            <th>名稱</th>
            <th>機會分數</th>
            <th>排序依據說明</th>
            <th>精細族群</th>
            <th>熱門標籤</th>
            <th>成交量</th>
            <th>近{{ lookback }}日漲幅%</th>
            <th>主力 1/5/10 日</th>
            <th>集保戶數</th>
            <th>週變化</th>
            <th>符合條件</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in items" :key="r.stock_id">
            <td>{{ r.stock_id }}</td>
            <td>
              <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name }}</router-link>
            </td>
            <td class="score">{{ r.ranking_score != null ? Number(r.ranking_score).toLocaleString() : "-" }}</td>
            <td class="reason">{{ r.ranking_reason || "-" }}</td>
            <td>{{ r.precise_group || r.industry || "-" }}</td>
            <td class="reason">{{ (r.hot_tags && r.hot_tags.length) ? r.hot_tags.join(" / ") : "-" }}</td>
            <td>{{ r.volume?.toLocaleString() }}</td>
            <td :class="r.rise_pct >= 20 ? 'negative' : ''">{{ r.rise_pct != null ? r.rise_pct.toFixed(1) : "-" }}</td>
            <td class="negative">{{ [r.main_1, r.main_5, r.main_10].filter(x => x != null).join(" / ") || "-" }}</td>
            <td>{{ r.custodian_people != null ? r.custodian_people.toLocaleString() : "-" }}</td>
            <td :class="r.custodian_change > 0 ? 'negative' : ''">{{ r.custodian_change != null ? (r.custodian_change > 0 ? '+' : '') + r.custodian_change.toLocaleString() : "-" }}</td>
            <td>
              <span v-if="r.cond_rise">漲多 </span>
              <span v-if="r.cond_main_sell">主力賣 </span>
              <span v-if="r.cond_cust_up">戶數增</span>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!loading && !error" class="muted">尚無符合條件的標的。</p>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from "vue";
import { cachedFetch, fetchJson } from "../stores/apiCache";

const loading = ref(false);
const error = ref("");
const asOf = ref("");
const items = ref([]);
const lookback = 5;
const riseThreshold = 10;
const url = `/api/screen/high-risk?lookback=${lookback}&rise_threshold=${riseThreshold}&min_volume=1000`;

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const data = await cachedFetch(url, () => fetchJson(url), { force });
    asOf.value = data.as_of;
    items.value = data.items || [];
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
.stock-link { color: #4ea1ff; text-decoration: none; }
.stock-link:hover { text-decoration: underline; }
.score { color: #e3b341; font-weight: 700; }
.reason { color: #8b949e; font-size: 0.82rem; max-width: 360px; white-space: normal; line-height: 1.4; }
</style>
