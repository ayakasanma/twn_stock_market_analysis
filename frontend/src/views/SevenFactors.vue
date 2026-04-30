<template>
  <div class="seven-factors">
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
            <th>外資連</th>
            <th>投信連</th>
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
            <td>{{ r.f3_f_consec != null ? r.f3_f_consec : "-" }}</td>
            <td>{{ r.f4_t_consec != null ? r.f4_t_consec : "-" }}</td>
            <td>{{ r.kd || "-" }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!loading && !error" class="muted">尚無資料。</p>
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
const url = "/api/screen/seven-factors?min_volume=1000&min_bull=1";

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const data = await cachedFetch(url, () => fetchJson(url), { force });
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
.stock-link { color: #4ea1ff; text-decoration: none; }
.stock-link:hover { text-decoration: underline; }
</style>
