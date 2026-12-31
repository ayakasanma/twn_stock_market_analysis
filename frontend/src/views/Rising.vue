<template>
  <div class="rising">
    <div class="card">
      <div class="page-head">
        <div class="page-head-main">
          <div class="page-meta">
            <span v-if="asOf" class="ui-pill accent num">基準日 {{ asOf }}</span>
            <span v-if="staleState.isStale" class="ui-pill warn num">{{ staleState.label }}</span>
            <span class="ui-pill muted num">
              {{ query ? `符合 ${filteredItems.length} / ${items.length} 檔` : `共 ${items.length} 檔` }}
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

      <details class="ui-disclosure">
        <summary>篩選條件與相關量價策略參考（非本籌碼篩選回測）</summary>
        <div class="ui-disclosure__body">
          <p class="criteria-line">
            主力 1 / 5 / 10 日皆買超且成交量 &gt; {{ minVolume.toLocaleString() }} 張，並檢視最大分點、前十大、投信量比／連買與集保集中（缺資料或過期不計為通過）。
          </p>
          <StrategyEvidence
            family="breakout"
            title="相關量價策略參考：量價突破（非本籌碼篩選回測）"
            note="本頁為當期主力與籌碼條件篩選；此處僅供對照獨立的 60 日量價突破歷史基線，不代表本頁籌碼條件已失敗或共享相同勝率。"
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
              <th>因子狀態</th>
              <th class="align-right">成交量 (張)</th>
              <th class="align-right">主力 1 / 5 / 10 日</th>
              <th class="align-right">集保週變化</th>
              <th>排序重點</th>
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
                    <span v-if="r.precise_group || r.industry">{{ r.precise_group || r.industry }}</span>
                    <span v-for="tag in topTags(r.hot_tags)" :key="tag" class="inline-tag">{{ tag }}</span>
                    <span v-if="(r.hot_tags?.length || 0) > 2" class="muted" :title="r.hot_tags.join(' / ')">+{{ r.hot_tags.length - 2 }}</span>
                  </div>
                </div>
              </td>
              <td class="num align-right score">{{ r.ranking_score != null ? Number(r.ranking_score).toLocaleString() : "—" }}</td>
              <td>
                <FactorStateBadges :items="r.factor_states" compact />
              </td>
              <td class="num align-right">{{ fmtInt(r.volume) }}</td>
              <td class="num align-right">
                <div class="positive">{{ formatMainTriple(r) }}</div>
                <span
                  v-if="r.main_is_proxy"
                  class="ui-pill warn proxy-tag"
                  title="分點資料不足，改以外資＋投信估算"
                >法人代理</span>
              </td>
              <td class="num align-right">
                <div :class="r.custodian_change != null && r.custodian_change < 0 ? 'positive' : (r.custodian_change > 0 ? 'negative' : 'muted')">
                  {{ fmtSignedInt(r.custodian_change) }}
                </div>
                <small v-if="r.custodian_people != null" class="cell-sub">{{ r.custodian_people.toLocaleString() }} 戶</small>
              </td>
              <td class="reason reason-clamp" :title="r.ranking_reason || ''">{{ r.ranking_reason || "—" }}</td>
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
import { computed, ref, shallowRef, onMounted } from "vue";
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
const minVolume = 1000;
const cacheKey = `rising?min_volume=${minVolume}`;
const staleState = computed(() => isScreenerStale(asOf.value, manifest.value));

const filteredItems = computed(() => {
  const q = query.value.toLowerCase();
  if (!q) return items.value;
  return items.value.filter((r) => {
    const hay = [r.stock_id, r.name, r.precise_group, r.industry, ...(r.hot_tags || [])].join(" ").toLowerCase();
    return hay.includes(q);
  });
});

function topTags(tags) {
  return Array.isArray(tags) ? tags.slice(0, 2) : [];
}
function fmtInt(value) {
  if (value == null || value === "") return "—";
  const n = Number(value);
  return Number.isFinite(n) ? Math.round(n).toLocaleString() : "—";
}
function fmtSignedInt(value) {
  if (value == null || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return `${n > 0 ? "+" : ""}${Math.round(n).toLocaleString()}`;
}
function formatMainTriple(row) {
  const vals = [row.main_1, row.main_5, row.main_10].filter((x) => x != null && Number.isFinite(Number(x)));
  if (!vals.length) return "—";
  return vals.map((v) => Math.round(Number(v)).toLocaleString()).join(" / ");
}

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const [data, m] = await Promise.all([
      cachedFetch(
        cacheKey,
        () => fetchJson("/api/screen/rising?min_volume=" + minVolume, { force }),
        { force }
      ),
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

onMounted(() => fetchData(false));
</script>

<style scoped>
.quick-filter { min-width: 210px; font-size: 0.84rem; padding: 0.36rem 0.65rem; }
.criteria-line { margin: 0 0 0.7rem; font-size: 0.84rem; color: var(--text-2); }
.align-right { text-align: right; white-space: nowrap; }
.cell-sub { display: block; margin-top: 0.15rem; color: var(--muted); font-size: 0.74rem; }
.proxy-tag { margin-top: 0.25rem; font-size: 0.74rem; padding: 0.1rem 0.45rem; }
.reason-clamp { max-width: 280px; }
.empty-copy { margin: 0.6rem 0 0; }
table { min-width: 820px; }
</style>
