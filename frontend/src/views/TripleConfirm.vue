<template>
  <div class="triple-confirm">
    <StrategyEvidence
      family="breakout"
      title="三重驗證：突破技術基線"
      note="最長十年的 K 線回測只驗證突破時機；投信剛介入與族群熱度是當期疊加確認，缺任一核心資料的股票不會假設為通過。"
    />
    <div class="card">
      <h2>三重驗證策略（全台股）</h2>
      <p class="muted">
        條件：技術面突破 + 投信剛介入 + 族群共識（同產業熱度）。
      </p>
      <div class="tools-row">
        <label>最低成交量(張)
          <input type="number" min="0" step="100" v-model.number="minVolume" :disabled="isStaticApiMode" />
        </label>
        <label>突破回看天數
          <input type="number" min="60" max="180" step="5" v-model.number="breakoutLookback" :disabled="isStaticApiMode" />
        </label>
        <label>族群熱度下限
          <input type="number" min="0.3" max="1" step="0.05" v-model.number="minIndustryBreadth" :disabled="isStaticApiMode" />
        </label>
        <button :disabled="loading" @click="fetchData(true)">{{ loading ? "載入中…" : "重新載入" }}</button>
      </div>
      <p v-if="isStaticApiMode" class="static-note">正式站使用每日預先計算的標準參數（成交量 1,500 張、回看 100 日、族群熱度 35%）；避免修改後請求不存在的靜態檔。</p>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-else-if="asOf" class="muted">基準日：{{ asOf }}（共 {{ items.length }} 檔）</p>

      <div v-if="items.length" class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>代碼</th>
            <th>名稱</th>
            <th>機會分數</th>
            <th>三重狀態</th>
            <th>排序依據說明</th>
            <th class="col-group">精細族群</th>
            <th class="col-tags">熱門標籤</th>
            <th>壓力突破價</th>
            <th>收盤</th>
            <th>量比</th>
            <th>投信近3日</th>
            <th>投信前7日</th>
            <th>月營收YOY%</th>
            <th>EPS</th>
            <th>族群熱度</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in items" :key="r.stock_id">
            <td>{{ r.stock_id }}</td>
            <td>
              <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name }}</router-link>
            </td>
            <td class="score">{{ r.ranking_score != null ? Number(r.ranking_score).toFixed(2) : "-" }}</td>
            <td><FactorStateBadges :items="tripleStates(r)" /></td>
            <td class="reason">{{ r.ranking_reason || "-" }}</td>
            <td class="col-group">{{ r.precise_group || "-" }}</td>
            <td class="reason col-tags">{{ (r.hot_tags && r.hot_tags.length) ? r.hot_tags.join(" / ") : "-" }}</td>
            <td>{{ r.pressure_break_price != null ? Number(r.pressure_break_price).toFixed(2) : "-" }}</td>
            <td>{{ r.close != null ? Number(r.close).toFixed(2) : "-" }}</td>
            <td>{{ r.volume_ratio != null ? Number(r.volume_ratio).toFixed(2) : "-" }}</td>
            <td class="positive">{{ r.trust_recent3_net != null ? Number(r.trust_recent3_net).toLocaleString() : "-" }}</td>
            <td :class="r.trust_prior7_net > 0 ? 'negative' : 'muted'">
              {{ r.trust_prior7_net != null ? Number(r.trust_prior7_net).toLocaleString() : "-" }}
            </td>
            <td :class="signedTone(r.fundamental_revenue_yoy)">
              {{ r.fundamental_revenue_yoy == null ? "-" : Number(r.fundamental_revenue_yoy).toFixed(1) }}
            </td>
            <td :class="signedTone(r.fundamental_eps_basic)">
              {{ r.fundamental_eps_basic == null ? "-" : Number(r.fundamental_eps_basic).toFixed(2) }}
            </td>
            <td>{{ r.industry_hot_count }}/{{ r.industry_total_count }}（{{ pct(r.industry_breadth) }}）</td>
          </tr>
        </tbody>
      </table>
      </div>
      <p v-else-if="!loading && !error" class="muted">尚無符合條件的標的。</p>
    </div>
  </div>
</template>

<script setup>
import { ref, shallowRef } from "vue";
import { cachedFetch, fetchJson, isStaticApiMode } from "../stores/apiCache";
import FactorStateBadges from "../components/FactorStateBadges.vue";
import StrategyEvidence from "../components/StrategyEvidence.vue";

const loading = ref(false);
const error = ref("");
const asOf = ref("");
const items = shallowRef([]);

const minVolume = ref(1500);
const breakoutLookback = ref(100);
const minIndustryBreadth = ref(0.35);

function signedTone(value) {
  if (value == null || value === "" || typeof value === "boolean") return "muted";
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "muted";
  return n > 0 ? "positive" : "negative";
}

function pct(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? `${(n * 100).toFixed(1)}%` : "-";
}

function tripleStates(row) {
  const breakoutAvailable = row.pressure_break_price != null && row.close != null;
  const trustAvailable = row.trust_recent3_net != null && row.trust_prior7_net != null;
  const breadthAvailable = row.industry_breadth != null;
  return [
    { id: "technical_breakout", state: !breakoutAvailable ? "unknown" : Number(row.close) >= Number(row.pressure_break_price) ? "pass" : "fail" },
    { id: "trust_new_entry", state: !trustAvailable ? "unknown" : Number(row.trust_recent3_net) > 0 && Number(row.trust_prior7_net) <= 0 ? "pass" : "fail" },
    { id: "industry_consensus", state: !breadthAvailable ? "unknown" : Number(row.industry_breadth) >= Number(minIndustryBreadth.value) ? "pass" : "fail" },
  ];
}

function apiUrl() {
  if (isStaticApiMode) {
    return "/api/screen/triple-confirm?min_volume=1500&breakout_lookback=100&min_industry_breadth=0.35";
  }
  const p = new URLSearchParams({
    min_volume: String(minVolume.value),
    breakout_lookback: String(breakoutLookback.value),
    min_industry_breadth: String(minIndustryBreadth.value),
  }).toString();
  return `/api/screen/triple-confirm?${p}`;
}

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const url = apiUrl();
    const data = await cachedFetch(`triple-confirm:${url}`, () => fetchJson(url, { force }), { force });
    asOf.value = data.as_of;
    items.value = data.items || [];
  } catch (e) {
    error.value = e.message || "載入失敗";
    items.value = [];
  } finally {
    loading.value = false;
  }
}

fetchData(false);
</script>

<style scoped>
.tools-row { display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; margin-bottom: .75rem; }
.tools-row label { font-size: .85rem; color: var(--muted); display: inline-flex; align-items: center; gap: .3rem; }
.tools-row input { width: 110px; }
.reason { max-width: 420px; }
.table-wrap { overflow-x: auto; }
table { min-width: 1500px; }
.col-group { min-width: 180px; white-space: normal; line-height: 1.45; }
.col-tags { min-width: 260px; white-space: normal; line-height: 1.45; }
.static-note { margin: .2rem 0 .75rem; padding: .5rem .65rem; border-radius: 8px; background: var(--accent-weak); color: var(--text-2); font-size: .78rem; line-height: 1.45; }
</style>
