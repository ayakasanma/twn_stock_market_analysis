<template>
  <div class="rising">
    <StrategyEvidence
      family="breakout"
      title="飆風向上股：最長十年技術基線"
      note="此處驗證量價突破的可還原技術基線；下方主力、投信、分點與集保確認只依實際覆蓋期使用，缺資料會明確標示。"
    />
    <div class="card">
      <h2>飆風向上股</h2>
      <p class="muted">條件：主力 1/5/10 日籌碼均為正、成交量 &gt; {{ minVolume }} 張，並檢查最大分點、前十大、投信量比／連買與集保集中。缺資料不會自動當作通過。</p>
      <button :disabled="loading" @click="fetchData(true)">{{ loading ? "載入中…" : "重新載入" }}</button>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-else-if="asOf" class="muted">基準日：{{ asOf }}</p>
      <table v-if="items.length">
        <thead>
          <tr>
            <th>代碼</th>
            <th>名稱</th>
            <th>機會分數</th>
            <th>因子完整性</th>
            <th>主力來源</th>
            <th>排序依據說明</th>
            <th>精細族群</th>
            <th>熱門標籤</th>
            <th>成交量</th>
            <th>主力 1 日</th>
            <th>主力 5 日</th>
            <th>主力 10 日</th>
            <th>集保戶數</th>
            <th>週變化</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in items" :key="r.stock_id">
            <td>{{ r.stock_id }}</td>
            <td>
              <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name }}</router-link>
            </td>
            <td class="score">{{ r.ranking_score != null ? Number(r.ranking_score).toLocaleString() : "-" }}</td>
            <td>
              <FactorStateBadges :items="r.factor_states" />
              <small class="coverage">通過 {{ r.factor_pass_count ?? "-" }} / 可用 {{ r.factor_available_count ?? "-" }}</small>
            </td>
            <td>
              <span :class="['source-badge', r.main_is_proxy && 'proxy']">{{ sourceLabel(r.main_source) }}</span>
              <small v-if="r.main_is_proxy" class="coverage">分點不足，改用外資＋投信</small>
            </td>
            <td class="reason">{{ r.ranking_reason || "-" }}</td>
            <td>{{ r.precise_group || r.industry || "-" }}</td>
            <td class="reason">{{ (r.hot_tags && r.hot_tags.length) ? r.hot_tags.join(" / ") : "-" }}</td>
            <td>{{ r.volume != null ? r.volume.toLocaleString() : "-" }}</td>
            <td class="positive">{{ r.main_1 != null ? r.main_1.toLocaleString() : "-" }}</td>
            <td class="positive">{{ r.main_5 != null ? r.main_5.toLocaleString() : "-" }}</td>
            <td class="positive">{{ r.main_10 != null ? r.main_10.toLocaleString() : "-" }}</td>
            <td>{{ r.custodian_people != null ? r.custodian_people.toLocaleString() : "-" }}</td>
            <td :class="r.custodian_change != null && r.custodian_change < 0 ? 'positive' : (r.custodian_change > 0 ? 'negative' : '')">
              {{ r.custodian_change != null ? (r.custodian_change > 0 ? '+' : '') + r.custodian_change.toLocaleString() : "-" }}
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!loading && !error" class="muted">尚無符合條件的標的，或請先載入 K 線與法人資料。</p>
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
const minVolume = 1000;
const cacheKey = `rising?min_volume=${minVolume}`;

function sourceLabel(value) {
  return value === "broker_branch" ? "分點主力" : value === "institutional_proxy" ? "法人代理" : "來源不明";
}

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const data = await cachedFetch(
      cacheKey,
      () => fetchJson("/api/screen/rising?min_volume=" + minVolume, { force }),
      { force }
    );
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
.reason { max-width: 340px; }
.rising > .card:last-child { overflow-x: auto; }
table { min-width: 1500px; }
.coverage { display: block; margin-top: .3rem; color: var(--muted); font-size: .68rem; line-height: 1.35; }
.source-badge { display: inline-block; padding: .18rem .45rem; border-radius: 999px; background: var(--positive-weak); color: var(--positive); font-size: .7rem; font-weight: 700; white-space: nowrap; }
.source-badge.proxy { background: var(--warn-weak); color: var(--warn); }
</style>
