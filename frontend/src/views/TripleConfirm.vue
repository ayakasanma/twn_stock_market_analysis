<template>
  <div class="triple-confirm">
    <div class="card">
      <div class="page-head">
        <div class="page-head-main">
          <div class="page-meta">
            <span v-if="asOf" class="ui-pill accent num">基準日 {{ asOf }}</span>
            <span v-if="staleState.isStale" class="ui-pill warn num">{{ staleState.label }}</span>
            <span class="ui-pill muted num">
              {{ query ? `符合 ${filteredItems.length} / ${items.length} 檔` : `共 ${items.length} 檔` }}
            </span>
            <span v-if="isStaticApiMode" class="ui-pill muted num">
              量 ≥ 1,500 張 · 100 日突破 · 族群熱度 ≥ 35%
            </span>
          </div>
        </div>
        <div class="page-actions">
          <input v-model.trim="query" type="search" class="quick-filter" placeholder="篩選代號、名稱或族群" />
          <button type="button" class="btn-ghost btn-sm" :disabled="loading" @click="fetchData(true)">
            {{ loading ? "載入中…" : "重新整理" }}
          </button>
        </div>
      </div>

      <div v-if="!isStaticApiMode" class="param-row">
        <label>最低成交量 (張)
          <input type="number" min="0" step="100" v-model.number="minVolume" />
        </label>
        <label>突破回看天數
          <input type="number" min="60" max="180" step="5" v-model.number="breakoutLookback" />
        </label>
        <label>族群熱度下限
          <input type="number" min="0.3" max="1" step="0.05" v-model.number="minIndustryBreadth" />
        </label>
        <button type="button" class="secondary btn-sm" :disabled="loading" @click="fetchData(true)">套用條件</button>
      </div>

      <details class="ui-disclosure">
        <summary>三重驗證條件與相關量價策略參考（非本籌碼篩選回測）</summary>
        <div class="ui-disclosure__body">
          <p class="criteria-line">
            同時符合三層條件：技術面突破壓力或均線放量轉強、投信近期初介入、同族群熱度達共識門檻且基本面營收 YoY &gt; 0、EPS &gt; 0。
          </p>
          <StrategyEvidence
            family="breakout"
            title="相關量價策略參考：量價突破（非本籌碼篩選回測）"
            note="本頁為當期技術＋投信＋族群與營收／EPS 交集篩選；此處僅供對照獨立的 60 日量價突破歷史基線，不代表本頁條件共享相同勝率。"
          />
        </div>
      </details>

      <p v-if="error" class="ui-note error">{{ error }}</p>

      <div v-if="filteredItems.length" class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>股票 / 族群</th>
              <th class="align-right">機會分數</th>
              <th>三重狀態</th>
              <th class="align-right">收盤 / 壓力價</th>
              <th class="align-right">量比</th>
              <th class="align-right">投信 3日 / 前7日</th>
              <th class="align-right">營收 YoY / EPS</th>
              <th>族群熱度與重點</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in filteredItems" :key="r.stock_id">
              <td>
                <div class="stock-cell">
                  <div class="stock-cell-head">
                    <span class="stock-cell-code">{{ r.stock_id }}</span>
                    <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name }}</router-link>
                  </div>
                  <div class="stock-cell-sub">
                    <span v-if="r.precise_group">{{ r.precise_group }}</span>
                    <span v-for="tag in topTags(r.hot_tags)" :key="tag" class="inline-tag">{{ tag }}</span>
                    <span v-if="(r.hot_tags?.length || 0) > 2" class="muted" :title="r.hot_tags.join(' / ')">+{{ r.hot_tags.length - 2 }}</span>
                  </div>
                </div>
              </td>
              <td class="num align-right score">{{ r.ranking_score != null ? Number(r.ranking_score).toFixed(2) : "—" }}</td>
              <td><FactorStateBadges :items="tripleStates(r)" /></td>
              <td class="num align-right">
                <div><strong>{{ r.close != null ? Number(r.close).toFixed(2) : "—" }}</strong></div>
                <small v-if="r.pressure_break_price != null" class="cell-sub">壓 {{ Number(r.pressure_break_price).toFixed(2) }}</small>
              </td>
              <td class="num align-right">{{ r.volume_ratio != null ? `${Number(r.volume_ratio).toFixed(2)}×` : "—" }}</td>
              <td class="num align-right">
                <div class="positive">{{ r.trust_recent3_net != null ? Number(r.trust_recent3_net).toLocaleString() : "—" }}</div>
                <small class="cell-sub">
                  前7日 {{ r.trust_prior7_net != null ? Number(r.trust_prior7_net).toLocaleString() : "—" }}
                </small>
              </td>
              <td class="num align-right">
                <div :class="signedTone(r.fundamental_revenue_yoy)">
                  {{ r.fundamental_revenue_yoy == null ? "—" : `${Number(r.fundamental_revenue_yoy) > 0 ? "+" : ""}${Number(r.fundamental_revenue_yoy).toFixed(1)}%` }}
                </div>
                <small :class="['cell-sub', signedTone(r.fundamental_eps_basic)]">
                  EPS {{ r.fundamental_eps_basic == null ? "—" : Number(r.fundamental_eps_basic).toFixed(2) }}
                </small>
              </td>
              <td class="focus-col">
                <div class="num breadth-line">{{ r.industry_hot_count }}/{{ r.industry_total_count }}（{{ pct(r.industry_breadth) }}）</div>
                <div v-if="r.ranking_reason" class="reason" :title="r.ranking_reason">{{ r.ranking_reason }}</div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else-if="!loading && !error" class="muted empty-copy">
        {{ items.length ? "查無符合篩選條件的股票。" : "尚無符合條件的標的。" }}
      </p>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, shallowRef } from "vue";
import { cachedFetch, fetchJson, fetchStaticManifest, isStaticApiMode } from "../stores/apiCache";
import { isScreenerStale } from "../models/chartModel.js";
import FactorStateBadges from "../components/FactorStateBadges.vue";
import StrategyEvidence from "../components/StrategyEvidence.vue";

const loading = ref(false);
const error = ref("");
const asOf = ref("");
const items = shallowRef([]);
const manifest = shallowRef(null);
const query = ref("");

const minVolume = ref(1500);
const breakoutLookback = ref(100);
const minIndustryBreadth = ref(0.35);
const staleState = computed(() => isScreenerStale(asOf.value, manifest.value));

const filteredItems = computed(() => {
  const q = query.value.toLowerCase();
  if (!q) return items.value;
  return items.value.filter((r) => {
    const hay = [r.stock_id, r.name, r.precise_group, ...(r.hot_tags || [])].join(" ").toLowerCase();
    return hay.includes(q);
  });
});

function topTags(tags) {
  return Array.isArray(tags) ? tags.slice(0, 2) : [];
}
function signedTone(value) {
  if (value == null || value === "" || typeof value === "boolean") return "muted";
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "muted";
  return n > 0 ? "positive" : "negative";
}
function pct(v) {
  if (v == null || v === "") return "—";
  const n = Number(v);
  return Number.isFinite(n) ? `${(n * 100).toFixed(1)}%` : "—";
}
function tripleStates(row) {
  if (Array.isArray(row?.factor_states) && row.factor_states.length) {
    return row.factor_states;
  }
  const allThreeQualified = Number(row?.pillar_ok_count || 0) >= 3;
  const breakoutAvailable = row.pressure_break_price != null && row.close != null;
  const trustAvailable = row.trust_recent3_net != null && row.trust_prior7_net != null;
  const breadthAvailable = row.industry_breadth != null;
  const techPass = allThreeQualified
    || Number(row.close) >= Number(row.pressure_break_price) * 0.98
    || (row.ma20 != null && Number(row.close) >= Number(row.ma20) * 0.98 && Number(row.volume_ratio || 0) >= 1.2);
  const trustPass = allThreeQualified
    || (Number(row.trust_recent3_net) > 0 && Number(row.trust_prior7_net) <= 0);
  const breadthPass = allThreeQualified
    || Number(row.industry_breadth) >= Number(minIndustryBreadth.value);
  return [
    { id: "technical_breakout", state: !breakoutAvailable ? "unknown" : techPass ? "pass" : "fail" },
    { id: "trust_new_entry", state: !trustAvailable ? "unknown" : trustPass ? "pass" : "fail" },
    { id: "industry_consensus", state: !breadthAvailable ? "unknown" : breadthPass ? "pass" : "fail" },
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
    const [data, m] = await Promise.all([
      cachedFetch(`triple-confirm:${url}`, () => fetchJson(url, { force }), { force }),
      isStaticApiMode ? fetchStaticManifest({ force }) : Promise.resolve(null),
    ]);
    asOf.value = data.as_of;
    items.value = data.items || [];
    if (m) manifest.value = m;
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
.quick-filter { min-width: 210px; font-size: 0.84rem; padding: 0.36rem 0.65rem; }
.param-row {
  display: flex;
  gap: 0.65rem;
  align-items: center;
  flex-wrap: wrap;
  margin-bottom: 0.85rem;
  padding: 0.65rem 0.8rem;
  border-radius: var(--radius-sm);
  background: var(--panel);
}
.param-row label {
  font-size: 0.82rem;
  color: var(--text-2);
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
}
.param-row input { width: 96px; padding: 0.32rem 0.5rem; font-size: 0.84rem; }
.criteria-line { margin: 0 0 0.7rem; font-size: 0.84rem; color: var(--text-2); }
.align-right { text-align: right; white-space: nowrap; }
.cell-sub { display: block; margin-top: 0.16rem; color: var(--muted); font-size: 0.74rem; }
.focus-col { max-width: 280px; }
.breadth-line { font-size: 0.84rem; font-weight: 600; margin-bottom: 0.15rem; }
.empty-copy { margin: 0.6rem 0 0; }
table { min-width: 900px; }
</style>
