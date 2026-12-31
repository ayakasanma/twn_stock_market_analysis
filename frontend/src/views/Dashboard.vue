<template>
  <div class="dashboard">
    <div class="page-head">
      <div class="page-head-main">
        <div class="page-meta">
          <span v-if="asOf" class="ui-pill accent num">基準日 {{ asOf }}</span>
          <span v-if="staleState.isStale" class="ui-pill warn num">{{ staleState.label }}</span>
          <span v-if="catchUpMsg">{{ catchUpMsg }}</span>
        </div>
      </div>
      <div class="page-actions">
        <button
          v-if="!isStaticApiMode"
          type="button"
          class="secondary btn-sm"
          :disabled="catchingUp"
          title="補抓最新交易日 K 線與三大法人（盤後 14:00 後使用）"
          @click="catchUpLatest"
        >
          {{ catchingUp ? "補抓中…" : "更新 K 線至今日" }}
        </button>
        <button type="button" class="btn-ghost btn-sm" :disabled="loading" @click="fetchData(true)">
          {{ loading ? "載入中…" : "重新整理" }}
        </button>
      </div>
    </div>

    <p v-if="error" class="ui-note error">{{ error }}</p>

    <template v-if="data">
      <section class="kpi-strip" aria-label="策略訊號總覽">
        <button
          v-for="card in summaryCards"
          :key="card.key"
          type="button"
          :class="['kpi-tile', card.tone, { active: activeSection === card.key }]"
          @click="toggleSection(card.key)"
        >
          <span class="kpi-label">{{ card.label }}</span>
          <strong class="kpi-count num">{{ card.count }}</strong>
          <small class="kpi-sub">{{ activeSection === card.key ? "顯示全部清單" : card.hint }}</small>
        </button>
      </section>

      <div v-if="activeSection !== 'all'" class="filter-bar">
        <span class="muted">目前聚焦：<strong>{{ activeSummaryLabel }}</strong></span>
        <button type="button" class="btn-ghost btn-sm" @click="activeSection = 'all'">返回全部總覽</button>
      </div>

      <div :class="['overview-grid', { single: activeSection !== 'all' }]">
        <section v-if="showSection('rising')" class="card">
          <div class="card-head">
            <div>
              <h3>飆風向上股</h3>
              <span class="muted num">共 {{ risingList.length }} 檔</span>
            </div>
            <router-link to="/rising" class="more-link">完整列表 →</router-link>
          </div>
          <div v-if="risingList.length" class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>股票</th>
                  <th class="align-right">成交量</th>
                  <th class="align-right">主力 1 / 5 / 10 日</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in visibleRows('rising', risingList)" :key="r.stock_id">
                  <td>
                    <div class="stock-cell-head">
                      <span class="stock-cell-code">{{ r.stock_id }}</span>
                      <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link>
                      <span v-if="riskOverlapTag(r.stock_id)" :class="['ui-pill', riskOverlapTag(r.stock_id).tone]">{{ riskOverlapTag(r.stock_id).label }}</span>
                    </div>
                  </td>
                  <td class="num align-right">{{ fmtInt(r.volume) }}</td>
                  <td class="num align-right positive">{{ formatMainTriple(r) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="muted empty-copy">尚無符合條件的標的。</p>
          <button
            v-if="activeSection === 'all' && risingList.length > DEFAULT_PREVIEW"
            type="button"
            class="btn-ghost btn-sm expand-btn"
            @click="toggleExpand('rising')"
          >
            {{ expanded.rising ? "收合列表" : `展開全部（${risingList.length} 檔）` }}
          </button>
        </section>

        <section v-if="showSection('risk')" class="card">
          <div class="card-head">
            <div>
              <h3>高風險出貨股</h3>
              <span class="muted num">共 {{ riskList.length }} 檔</span>
            </div>
            <router-link to="/high-risk" class="more-link">完整列表 →</router-link>
          </div>
          <div v-if="riskList.length" class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>股票</th>
                  <th class="align-right">短線漲幅</th>
                  <th class="align-right">主力 1 / 5 / 10 日</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in visibleRows('risk', riskList)" :key="r.stock_id">
                  <td>
                    <div class="stock-cell-head">
                      <span class="stock-cell-code">{{ r.stock_id }}</span>
                      <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link>
                    </div>
                  </td>
                  <td :class="['num align-right', r.rise_pct >= 20 ? 'negative' : '']">{{ fmtSignedPct(r.rise_pct, 1) }}</td>
                  <td class="num align-right negative">{{ formatMainTriple(r) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="muted empty-copy">尚無符合條件的標的。</p>
          <button
            v-if="activeSection === 'all' && riskList.length > DEFAULT_PREVIEW"
            type="button"
            class="btn-ghost btn-sm expand-btn"
            @click="toggleExpand('risk')"
          >
            {{ expanded.risk ? "收合列表" : `展開全部（${riskList.length} 檔）` }}
          </button>
        </section>

        <section v-if="showSection('seven')" class="card">
          <div class="card-head">
            <div>
              <h3>七因子多頭</h3>
              <span class="muted num">共 {{ sevenList.length }} 檔</span>
            </div>
            <router-link to="/seven-factors" class="more-link">完整列表 →</router-link>
          </div>
          <div v-if="sevenList.length" class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>股票</th>
                  <th class="align-right">多頭因子</th>
                  <th class="align-right">空頭因子</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in visibleRows('seven', sevenList)" :key="r.stock_id">
                  <td>
                    <div class="stock-cell-head">
                      <span class="stock-cell-code">{{ r.stock_id }}</span>
                      <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link>
                      <span v-if="riskOverlapTag(r.stock_id)" :class="['ui-pill', riskOverlapTag(r.stock_id).tone]">{{ riskOverlapTag(r.stock_id).label }}</span>
                    </div>
                  </td>
                  <td class="num align-right positive"><strong>{{ r.count_bull }}</strong></td>
                  <td class="num align-right negative">{{ r.count_bear }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="muted empty-copy">尚無符合條件的標的。</p>
          <button
            v-if="activeSection === 'all' && sevenList.length > DEFAULT_PREVIEW"
            type="button"
            class="btn-ghost btn-sm expand-btn"
            @click="toggleExpand('seven')"
          >
            {{ expanded.seven ? "收合列表" : `展開全部（${sevenList.length} 檔）` }}
          </button>
        </section>

        <section v-if="showSection('swing')" class="card">
          <div class="card-head">
            <div>
              <h3>波段主力佈局</h3>
              <span class="muted">法人累積買超、站穩 MA20 且量能穩定</span>
            </div>
            <span class="ui-pill muted num">{{ swingList.length }} 檔</span>
          </div>
          <div v-if="swingList.length" class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>股票</th>
                  <th class="align-right">法人 {{ swingLookback }} 日淨買</th>
                  <th class="align-right">離 MA20</th>
                  <th class="align-right">量穩定度</th>
                  <th class="align-right">集保週變化</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in visibleRows('swing', swingList)" :key="r.stock_id">
                  <td>
                    <div class="stock-cell-head">
                      <span class="stock-cell-code">{{ r.stock_id }}</span>
                      <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link>
                      <span v-if="riskOverlapTag(r.stock_id)" :class="['ui-pill', riskOverlapTag(r.stock_id).tone]">{{ riskOverlapTag(r.stock_id).label }}</span>
                    </div>
                  </td>
                  <td class="num align-right positive">{{ fmtInt(r.net_20d ?? r.net_10d) }}</td>
                  <td class="num align-right">{{ fmtSignedPct(r.price_above_ma20_pct, 2) }}</td>
                  <td class="num align-right" title="數值越低代表成交量越穩定">{{ r.volume_stability != null ? r.volume_stability.toFixed(2) : "—" }}</td>
                  <td :class="['num align-right', r.custodian_change != null && r.custodian_change < 0 ? 'positive' : (r.custodian_change > 0 ? 'negative' : 'muted')]">
                    {{ fmtSignedInt(r.custodian_change) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="muted empty-copy">尚無符合條件的標的。</p>
          <button
            v-if="activeSection === 'all' && swingList.length > DEFAULT_PREVIEW"
            type="button"
            class="btn-ghost btn-sm expand-btn"
            @click="toggleExpand('swing')"
          >
            {{ expanded.swing ? "收合列表" : `展開全部（${swingList.length} 檔）` }}
          </button>
        </section>
      </div>

      <section v-if="showSection('pressure')" class="card">
        <div class="card-head">
          <div>
            <h3>隔日賣壓警訊</h3>
            <span class="muted">當日漲幅 ≥ 4% 且爆量收高或法人過熱</span>
          </div>
          <span class="ui-pill warn num">{{ pressureList.length }} 檔</span>
        </div>
        <div v-if="pressureList.length" class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>股票</th>
                <th class="align-right">漲幅</th>
                <th class="align-right">量比</th>
                <th class="align-right">收盤位置</th>
                <th class="align-right">法人淨買 (張)</th>
                <th>觸發訊號</th>
                <th class="align-right">分數</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in visibleRows('pressure', pressureList, 8)" :key="r.stock_id">
                <td>
                  <div class="stock-cell-head">
                    <span class="stock-cell-code">{{ r.stock_id }}</span>
                    <router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link>
                  </div>
                </td>
                <td class="num align-right positive">{{ fmtSignedPct(r.rise_pct, 2) }}</td>
                <td class="num align-right">{{ r.volume_ratio != null ? `${r.volume_ratio.toFixed(2)}×` : "—" }}</td>
                <td class="num align-right">{{ r.close_ratio != null ? `${(r.close_ratio * 100).toFixed(0)}%` : "—" }}</td>
                <td :class="['num align-right', r.net_buy > 0 ? 'positive' : (r.net_buy < 0 ? 'negative' : 'muted')]">{{ fmtSignedInt(r.net_buy) }}</td>
                <td>{{ r.top_trader_name || "—" }}</td>
                <td class="num align-right score">{{ r.score ?? "—" }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="muted empty-copy">尚無符合條件的標的。</p>
        <button
          v-if="activeSection === 'all' && pressureList.length > 8"
          type="button"
          class="btn-ghost btn-sm expand-btn"
          @click="toggleExpand('pressure')"
        >
          {{ expanded.pressure ? "收合列表" : `展開全部（${pressureList.length} 檔）` }}
        </button>
      </section>
    </template>
  </div>
</template>

<script setup>
import { computed, reactive, ref, shallowRef, onMounted } from "vue";
import { cachedFetch, fetchJson, fetchStaticManifest, invalidatePrefix, isStaticApiMode } from "../stores/apiCache";
import { isScreenerStale } from "../models/chartModel.js";

const DEFAULT_PREVIEW = 6;
const loading = ref(false);
const error = ref("");
const asOf = ref("");
const data = shallowRef(null);
const manifest = shallowRef(null);
const url = "/api/dashboard";

const catchingUp = ref(false);
const catchUpMsg = ref("");
const activeSection = ref("all");
const expanded = reactive({ rising: false, risk: false, seven: false, swing: false, pressure: false });

const risingList = computed(() => data.value?.rising_storm || []);
const riskList = computed(() => data.value?.high_risk || []);
const sevenList = computed(() => data.value?.seven_factors_top || []);
const pressureList = computed(() => data.value?.next_day_pressure || []);
const swingList = computed(() => data.value?.swing_main || []);
const swingLookback = computed(() => swingList.value[0]?.lookback || 20);
const staleState = computed(() => isScreenerStale(asOf.value, manifest.value));
const riskIds = computed(() => new Set(riskList.value.map((r) => String(r?.stock_id || "").trim()).filter(Boolean)));
const pressureIds = computed(() => new Set(pressureList.value.map((r) => String(r?.stock_id || "").trim()).filter(Boolean)));

function riskOverlapTag(stockId) {
  const sid = String(stockId || "").trim();
  if (!sid) return null;
  if (riskIds.value.has(sid)) return { label: "同列高風險", tone: "neg" };
  if (pressureIds.value.has(sid)) return { label: "同列賣壓", tone: "warn" };
  return null;
}

const summaryCards = computed(() => [
  { key: "rising", label: "飆風向上", count: risingList.value.length, tone: "pos", hint: "點擊聚焦" },
  { key: "risk", label: "高風險出貨", count: riskList.value.length, tone: "neg", hint: "點擊聚焦" },
  { key: "seven", label: "七因子多頭", count: sevenList.value.length, tone: "accent", hint: "點擊聚焦" },
  { key: "swing", label: "波段主力", count: swingList.value.length, tone: "pos", hint: "點擊聚焦" },
  { key: "pressure", label: "隔日賣壓", count: pressureList.value.length, tone: "warn", hint: "點擊聚焦" },
]);

const activeSummaryLabel = computed(() => summaryCards.value.find((c) => c.key === activeSection.value)?.label || "");

function toggleSection(key) {
  activeSection.value = activeSection.value === key ? "all" : key;
}
function showSection(key) {
  return activeSection.value === "all" || activeSection.value === key;
}
function toggleExpand(key) {
  expanded[key] = !expanded[key];
}
function visibleRows(key, list, previewCount = DEFAULT_PREVIEW) {
  if (activeSection.value === key || expanded[key]) return list;
  return list.slice(0, previewCount);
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
function fmtSignedPct(value, digits = 1) {
  if (value == null || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return `${n > 0 ? "+" : ""}${n.toFixed(digits)}%`;
}
function formatMainTriple(row) {
  const vals = [row.main_1, row.main_5, row.main_10].filter((x) => x != null && Number.isFinite(Number(x)));
  if (!vals.length) return "—";
  return vals.map((v) => Math.round(Number(v)).toLocaleString()).join(" / ");
}

async function catchUpLatest() {
  catchingUp.value = true;
  catchUpMsg.value = "正在補抓最新交易日資料…";
  try {
    const r = await fetchJson("/api/data/catch-up-latest", { method: "POST" });
    if (r.status === "already_latest") {
      catchUpMsg.value = `已是最新（${r.latest_in_db}）`;
    } else if (r.status === "catched_up") {
      catchUpMsg.value = `已更新至 ${r.latest_target}（${r.stocks_touched} 檔）`;
      invalidatePrefix("/api/");
      await fetchData(true);
    } else {
      catchUpMsg.value = r.message || "更新完成";
    }
  } catch (e) {
    catchUpMsg.value = `更新失敗：${e.message || e}`;
  } finally {
    catchingUp.value = false;
  }
}

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const [json, m] = await Promise.all([
      cachedFetch(url, () => fetchJson(url, { force }), { force }),
      isStaticApiMode ? fetchStaticManifest({ force }) : Promise.resolve(null),
    ]);
    asOf.value = json.as_of;
    data.value = json;
    if (m) manifest.value = m;
  } catch (e) {
    error.value = e.message || "載入失敗";
    data.value = null;
  } finally {
    loading.value = false;
  }
}

onMounted(() => fetchData(false));
</script>

<style scoped>
.dashboard { display: grid; gap: 1rem; min-width: 0; }
.dashboard .page-head { margin-bottom: 0; }
.kpi-strip {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 0.7rem;
}
.kpi-tile {
  display: grid;
  justify-items: start;
  gap: 0.2rem;
  padding: 0.85rem 1rem;
  border-radius: var(--radius);
  border: 1px solid var(--border);
  background: var(--card);
  color: var(--text);
  text-align: left;
  box-shadow: var(--shadow);
  transition: border-color 0.15s, transform 0.12s, background 0.15s;
}
.kpi-tile:hover { background: var(--card); border-color: var(--accent); transform: translateY(-1px); }
.kpi-tile.active { border-color: var(--accent); background: var(--accent-weak); }
.kpi-label { font-size: 0.8rem; font-weight: 600; color: var(--text-2); }
.kpi-count { font-size: 1.55rem; font-weight: 700; line-height: 1.15; }
.kpi-tile.pos .kpi-count { color: var(--positive); }
.kpi-tile.neg .kpi-count { color: var(--negative); }
.kpi-tile.warn .kpi-count { color: var(--warn); }
.kpi-tile.accent .kpi-count { color: var(--accent); }
.kpi-sub { font-size: 0.74rem; color: var(--muted); }

.filter-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  font-size: 0.85rem;
}
.overview-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 1rem;
}
.overview-grid.single { grid-template-columns: 1fr; }
.overview-grid > .card { margin-bottom: 0; min-width: 0; }

.card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.75rem;
  margin-bottom: 0.75rem;
}
.card-head h3 { margin: 0 0 0.15rem; font-size: 1.02rem; }
.card-head .muted { font-size: 0.8rem; }
.more-link { color: var(--accent); text-decoration: none; font-size: 0.82rem; font-weight: 600; white-space: nowrap; }
.more-link:hover { text-decoration: underline; }

.align-right { text-align: right; }
.empty-copy { margin: 0.4rem 0 0; font-size: 0.86rem; }
.expand-btn { margin-top: 0.75rem; }

@media (max-width: 1020px) {
  .overview-grid { grid-template-columns: 1fr; }
  .kpi-strip { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 600px) {
  .kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
