<template>
  <div class="high-risk">
    <StrategyEvidence
      family="distribution_warning"
      title="出貨警示：最長十年技術基線"
      note="技術回測把警示視為『避開／減碼』，不把空手或未交易誤算成做空獲利；主力、散戶與集保因子僅依其實際歷史覆蓋判讀。"
    />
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
            <th>四因子完整性</th>
            <th>主力來源</th>
            <th>排序依據說明</th>
            <th>精細族群</th>
            <th>熱門標籤</th>
            <th>成交量</th>
            <th>近{{ lookback }}日漲幅%</th>
            <th>主力 1/5/10 日</th>
            <th>散戶變化</th>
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
              <small class="coverage">命中 {{ r.score ?? "-" }} / 固定門檻 {{ r.required ?? 3 }}；可用 {{ r.available_factor_count ?? "-" }} / 4</small>
            </td>
            <td>
              <span :class="['source-badge', r.main_is_proxy && 'proxy']">{{ sourceLabel(r.main_source) }}</span>
              <small v-if="r.main_is_proxy" class="coverage">分點不足，改用法人代理</small>
            </td>
            <td class="reason">{{ r.ranking_reason || "-" }}</td>
            <td>{{ r.precise_group || r.industry || "-" }}</td>
            <td class="reason">{{ (r.hot_tags && r.hot_tags.length) ? r.hot_tags.join(" / ") : "-" }}</td>
            <td>{{ r.volume?.toLocaleString() }}</td>
            <td :class="r.rise_pct >= 20 ? 'negative' : ''">{{ r.rise_pct != null ? r.rise_pct.toFixed(1) : "-" }}</td>
            <td class="negative">{{ [r.main_1, r.main_5, r.main_10].filter(x => x != null).join(" / ") || "-" }}</td>
            <td :class="r.cond_retail_buy === true ? 'negative' : (r.cond_retail_buy === false ? '' : 'warn')">
              {{ r.retail_people_change != null ? signed(r.retail_people_change) + " 人" : "缺資料" }}
              <small v-if="r.retail_percent_change != null" class="coverage">持股占比 {{ signed(r.retail_percent_change) }}%</small>
            </td>
            <td>{{ r.custodian_people != null ? r.custodian_people.toLocaleString() : "-" }}</td>
            <td :class="r.custodian_change > 0 ? 'negative' : ''">{{ r.custodian_change != null ? (r.custodian_change > 0 ? '+' : '') + r.custodian_change.toLocaleString() : "-" }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="!loading && !error" class="muted">尚無符合條件的標的。</p>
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
const lookback = 5;
const riseThreshold = 10;
const url = `/api/screen/high-risk?lookback=${lookback}&rise_threshold=${riseThreshold}&min_volume=1000`;

function sourceLabel(value) {
  return value === "broker_branch" ? "分點主力" : value === "institutional_proxy" ? "法人代理" : "來源不明";
}

function signed(value) {
  if (value == null || value === "" || typeof value === "boolean") return "-";
  const n = Number(value);
  return Number.isFinite(n) ? `${n > 0 ? "+" : ""}${n.toLocaleString(undefined, { maximumFractionDigits: 2 })}` : "-";
}

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const data = await cachedFetch(url, () => fetchJson(url, { force }), { force });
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
.reason { max-width: 360px; }
.high-risk > .card:last-child { overflow-x: auto; }
table { min-width: 1550px; }
.coverage { display: block; margin-top: .3rem; color: var(--muted); font-size: .68rem; line-height: 1.35; }
.source-badge { display: inline-block; padding: .18rem .45rem; border-radius: 999px; background: var(--positive-weak); color: var(--positive); font-size: .7rem; font-weight: 700; white-space: nowrap; }
.source-badge.proxy { background: var(--warn-weak); color: var(--warn); }
</style>
