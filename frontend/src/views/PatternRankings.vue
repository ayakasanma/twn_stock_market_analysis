<template>
  <div class="pattern-rankings">
    <StrategyEvidence
      family="boll_squeeze"
      title="技術型態：布林收斂突破證據"
      note="正式站顯示依個股實際資料、最長十年的成本後回測與 walk-forward 樣本外結果；下方型態排行仍是當日掃描，不代表所有型態共享相同勝率。"
    />
    <div class="card">
      <h2>技術型態篩選排行</h2>
      <p class="muted">
        每天依資料庫最新 K 線，掃描全台股日線 / 週線型態，列出各型態最符合的前 20 檔。
      </p>
      <div class="tools-row">
        <label>排行模式
          <select v-model="rankMode">
            <option value="pattern">各型態排行</option>
            <option value="weighted">總加權排行</option>
          </select>
        </label>
        <label>時間框架
          <select v-model="tfFilter">
            <option value="">全部</option>
            <option v-if="rankMode === 'weighted'" value="ALL">日+週合計</option>
            <option value="D">日線</option>
            <option value="W">週線</option>
          </select>
        </label>
        <label>方向
          <select v-model="dirFilter">
            <option value="">{{ rankMode === "weighted" ? "多空皆列" : "全部" }}</option>
            <option value="bullish">多方</option>
            <option value="bearish">空方</option>
            <option v-if="rankMode === 'pattern'" value="both">雙向</option>
          </select>
        </label>
        <label>最低成交量(張)
          <input type="number" min="0" step="100" v-model.number="minVolume" />
        </label>
        <button v-if="!isStaticApiMode" :disabled="loading" @click="load({ recompute: true, refreshCache: true })">{{ loading ? "重算中…" : "強制重算排行" }}</button>
        <button class="secondary" :disabled="loading" @click="load({ recompute: false, refreshCache: true })">重新載入</button>
      </div>

      <p v-if="error" class="error">{{ error }}</p>
      <div v-if="meta" class="status-grid">
        <span>今天：<b>{{ displayToday }}</b></span>
        <span v-if="!isStaticApiMode">是否交易日：<b>{{ meta.is_trading_day ? "是" : "否" }}</b></span>
        <span>排行基準日：<b>{{ meta.as_of || "-" }}</b></span>
        <span>資料是否當日：<b :class="displayDataIsToday ? 'positive' : 'negative'">{{ displayDataIsToday ? "是" : "否" }}</b></span>
        <span v-if="!isStaticApiMode">本次是否重算：<b>{{ meta.rebuilt ? "是" : "否（使用快取）" }}</b></span>
      </div>
      <p v-if="meta && !displayDataIsToday && (!isStaticApiMode ? meta.is_trading_day : true)" class="warn">
        {{ isStaticApiMode ? `排行基準日為 ${meta.as_of || "-"}（台北今日 ${displayToday}），尚未更新至今日盤後。` : `今天是交易日，但 K 線資料尚未更新到今天；排行先以資料庫最新日 ${meta.as_of} 為準。` }}
      </p>
      <p v-if="isStaticApiMode && meta" class="cache-note">
        正式站載入資料庫前 200 名母排行；成交量、週期與方向在瀏覽器即時篩選重排，不需等待伺服器重算。
      </p>
    </div>

    <div v-if="loading" class="card"><p class="muted">掃描全市場型態中，第一次建立快取會比較久…</p></div>
    <div v-if="!isStaticApiMode" class="card">
      <h3>一鍵型態回測</h3>
      <p class="muted">
        使用已保存的每日型態排行：隔日開盤進場，持有指定交易日後以收盤出場；空方型態以反向報酬計算。
      </p>
      <div class="tools-row">
        <label>起始排行日
          <input type="date" v-model="btStartDate" />
        </label>
        <label>結束排行日
          <input type="date" v-model="btEndDate" />
        </label>
        <label>持有交易日
          <input type="number" min="1" max="60" v-model.number="btHoldDays" />
        </label>
        <label>最低符合分數
          <input type="number" min="0" max="1" step="0.05" v-model.number="btMinScore" />
        </label>
        <label>每型態前幾名
          <input type="number" min="1" max="50" v-model.number="btRankLimit" />
        </label>
        <button :disabled="btLoading" @click="runBacktest">{{ btLoading ? "回測中…" : "一鍵回測" }}</button>
      </div>
      <p v-if="btError" class="error">{{ btError }}</p>
      <div v-if="btResult" class="bt-summary">
        <span>Run #<b>{{ btResult.run_id }}</b></span>
        <span>區間：<b>{{ btResult.params.start_date || "不限" }} ～ {{ btResult.params.end_date || "不限" }}</b></span>
        <span>樣本：<b>{{ btResult.summary.trade_count }}</b></span>
        <span>勝率：<b :class="btResult.summary.win_rate >= 0.5 ? 'positive' : 'negative'">{{ pct(btResult.summary.win_rate) }}</b></span>
        <span>平均報酬：<b :class="btResult.summary.avg_return_pct >= 0 ? 'positive' : 'negative'">{{ pctRaw(btResult.summary.avg_return_pct) }}</b></span>
        <span>中位數報酬：<b :class="btResult.summary.median_return_pct >= 0 ? 'positive' : 'negative'">{{ pctRaw(btResult.summary.median_return_pct) }}</b></span>
        <span>平均最大有利：<b class="positive">{{ pctRaw(btResult.summary.avg_mfe_pct) }}</b></span>
        <span>平均最大不利：<b class="negative">{{ pctRaw(btResult.summary.avg_mae_pct) }}</b></span>
        <span>未來資料不足：<b>{{ btResult.pending_no_future_data }}</b></span>
      </div>
      <div v-if="btResult?.groups?.length" class="table-wrap">
        <table class="bt-table">
          <thead>
            <tr>
              <th>週期</th>
              <th>方向</th>
              <th>型態</th>
              <th>樣本</th>
              <th>勝率</th>
              <th>平均報酬</th>
              <th>中位數</th>
              <th>平均MFE</th>
              <th>平均MAE</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="g in btResult.groups" :key="`${g.timeframe}-${g.direction}-${g.pattern_id}`">
              <td>{{ tfLabel(g.timeframe) }}</td>
              <td>{{ dirLabel(g.direction) }}</td>
              <td>{{ g.pattern_id }}</td>
              <td>{{ g.trade_count }}</td>
              <td>{{ pct(g.win_rate) }}</td>
              <td :class="g.avg_return_pct >= 0 ? 'positive' : 'negative'">{{ pctRaw(g.avg_return_pct) }}</td>
              <td :class="g.median_return_pct >= 0 ? 'positive' : 'negative'">{{ pctRaw(g.median_return_pct) }}</td>
              <td class="positive">{{ pctRaw(g.avg_mfe_pct) }}</td>
              <td class="negative">{{ pctRaw(g.avg_mae_pct) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <template v-if="rankMode === 'weighted'">
      <div v-for="s in filteredWeightedSections" :key="`weighted-${s.timeframe}-${s.direction}`" class="card section-card">
        <div class="section-head">
          <h3>{{ weightedTfLabel(s.timeframe) }}｜{{ dirLabel(s.direction) }}總加權排行</h3>
          <span class="muted">多方總分 - 空方總分；空方排行反向計算，共 {{ s.items.length }} 檔</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>排名</th>
                <th>代碼</th>
                <th>名稱</th>
                <th>淨加權分</th>
                <th>多方總分</th>
                <th>空方總分</th>
                <th>成交量</th>
                <th>多/空型態數</th>
                <th>主要貢獻型態</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(r, idx) in s.items" :key="`${s.timeframe}-${s.direction}-${r.stock_id}`">
                <td>{{ idx + 1 }}</td>
                <td>{{ r.stock_id }}</td>
                <td><router-link class="stock-link" :to="`/chart?stock_id=${r.stock_id}&tf=${chartTf(s.timeframe)}&auto=1`">{{ r.name || "-" }}</router-link></td>
                <td class="score">{{ scoreFmt(r.weighted_score) }}</td>
                <td class="positive">{{ scoreFmt(r.bullish_score) }}</td>
                <td class="negative">{{ scoreFmt(r.bearish_score) }}</td>
                <td>{{ fmtInt(r.volume) }}</td>
                <td>{{ r.bullish_count }} / {{ r.bearish_count }}</td>
                <td class="reason">{{ patternSummary(r.top_patterns) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <div v-if="!loading && meta && !filteredWeightedSections.length" class="card">
        <p class="muted">目前沒有符合篩選條件的總加權排行。</p>
      </div>
    </template>

    <template v-else>
    <div v-for="s in filteredSections" :key="sectionKey(s)" class="card section-card">
      <div class="section-head">
        <h3>{{ tfLabel(s.timeframe) }}｜{{ dirLabel(s.direction) }}｜{{ s.name_zh }}</h3>
        <span class="muted">{{ s.pattern_id }}，共 {{ s.items.length }} 檔</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>排名</th>
              <th>代碼</th>
               <th>名稱</th>
               <th>符合分數</th>
               <th>資料狀態</th>
               <th>信賴度</th>
              <th>型態日期</th>
              <th>收盤</th>
              <th>成交量</th>
              <th>進場</th>
              <th>滿足點</th>
              <th>停損</th>
              <th>量比</th>
              <th>量能</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in s.items" :key="`${s.pattern_id}-${r.stock_id}`">
              <td>{{ r.rank_no }}</td>
              <td>{{ r.stock_id }}</td>
               <td><router-link class="stock-link" :to="`/chart?stock_id=${r.stock_id}&tf=${s.timeframe}&auto=1`">{{ r.name || "-" }}</router-link></td>
               <td class="score">{{ pct(r.score) }}</td>
               <td><FactorStateBadges :items="patternStates(r)" /></td>
               <td>{{ pct(r.confidence) }}</td>
              <td>{{ r.last_anchor_date || "-" }}</td>
              <td>{{ fmt(r.close_price) }}</td>
              <td>{{ fmtInt(r.volume) }}</td>
              <td>{{ fmt(r.entry_price) }}</td>
              <td :class="targetClass(s.direction)">{{ fmt(r.target_price) }}</td>
              <td>{{ fmt(r.stop_loss) }}</td>
              <td>{{ r.volume_ratio == null ? "-" : Number(r.volume_ratio).toFixed(2) + "x" }}</td>
              <td :class="r.volume_confirmed ? 'positive' : 'muted'">{{ r.volume_confirmed ? "符合" : "未確認" }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
    <div v-if="!loading && meta && !filteredSections.length" class="card">
      <p class="muted">目前沒有符合篩選條件的型態排行。</p>
    </div>
    </template>
  </div>
</template>

<script setup>
import { computed, ref, shallowRef, watch } from "vue";
import { cachedFetch, fetchJson, invalidatePrefix, isStaticApiMode } from "../stores/apiCache";
import { taipeiDate } from "../utils/intradayBoard";
import FactorStateBadges from "../components/FactorStateBadges.vue";
import StrategyEvidence from "../components/StrategyEvidence.vue";

const FILTER_KEY = "patternRankings:filters";
const loading = ref(false);
const error = ref("");
const meta = ref(null);
const sections = shallowRef([]);
const weightedRankings = shallowRef([]);
const rankMode = ref("pattern");
const tfFilter = ref("");
const dirFilter = ref("");
const minVolume = ref(0);
const btStartDate = ref("");
const btEndDate = ref("");
const btHoldDays = ref(5);
const btMinScore = ref(0);
const btRankLimit = ref(20);
const btLoading = ref(false);
const btError = ref("");
const btResult = shallowRef(null);

const displayToday = computed(() => (isStaticApiMode ? taipeiDate() : (meta.value?.today || taipeiDate())));
const displayDataIsToday = computed(() => {
  if (!meta.value?.as_of) return false;
  return isStaticApiMode ? String(meta.value.as_of) === displayToday.value : Boolean(meta.value.data_is_today);
});

function tfLabel(tf) {
  return tf === "D" ? "日線" : tf === "W" ? "週線" : tf;
}

function weightedTfLabel(tf) {
  return tf === "ALL" ? "日+週合計" : tfLabel(tf);
}

function dirLabel(d) {
  return { bullish: "多方", bearish: "空方", both: "雙向" }[d] || d;
}

function sectionKey(s) {
  return `${s.timeframe}:${s.direction}:${s.pattern_id}`;
}

function pct(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? `${(n * 100).toFixed(1)}%` : "-";
}

function pctRaw(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? `${n.toFixed(2)}%` : "-";
}

function fmt(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? n.toFixed(2) : "-";
}

function fmtInt(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString() : "-";
}

function targetClass(direction) {
  return direction === "bearish" ? "negative" : direction === "bullish" ? "positive" : "";
}

function scoreFmt(v) {
  if (v == null || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? n.toFixed(3) : "-";
}

function chartTf(tf) {
  return tf === "W" ? "W" : "D";
}

function patternSummary(items) {
  if (!items?.length) return "-";
  return items.map((p) => `${tfLabel(p.timeframe)} ${p.name_zh || p.pattern_id}(${scoreFmt(p.score)})`).join(" / ");
}

function patternStates(row) {
  const plan = [row.entry_price, row.target_price, row.stop_loss];
  return [
    { id: "pattern_match", state: row.score == null ? "unknown" : "pass", value: row.score },
    { id: "trade_plan", state: plan.every((value) => value != null) ? "pass" : "unknown" },
    { id: "volume_confirmation", state: row.volume_ratio == null ? "unknown" : row.volume_confirmed ? "pass" : "fail", value: row.volume_ratio },
  ];
}

function loadSavedFilters() {
  try {
    const raw = localStorage.getItem(FILTER_KEY);
    if (!raw) return;
    const obj = JSON.parse(raw);
    if (["pattern", "weighted"].includes(obj?.rankMode)) rankMode.value = obj.rankMode;
    if (["", "ALL", "D", "W"].includes(obj?.tfFilter)) tfFilter.value = obj.tfFilter;
    if (["", "bullish", "bearish", "both"].includes(obj?.dirFilter)) dirFilter.value = obj.dirFilter;
    if (obj?.minVolume != null && !Number.isNaN(Number(obj.minVolume))) minVolume.value = Number(obj.minVolume);
  } catch (_) {}
}

function saveFilters() {
  try {
    localStorage.setItem(FILTER_KEY, JSON.stringify({
      rankMode: rankMode.value,
      tfFilter: tfFilter.value,
      dirFilter: dirFilter.value,
      minVolume: minVolume.value || 0,
    }));
  } catch (_) {}
}

const filteredSections = computed(() => {
  return sections.value.filter((s) => {
    if (tfFilter.value && s.timeframe !== tfFilter.value) return false;
    if (dirFilter.value && s.direction !== dirFilter.value) return false;
    return true;
  }).map((s) => ({
    ...s,
    items: (s.items || [])
      .filter((row) => Number(row.volume || 0) >= Number(minVolume.value || 0))
      .slice(0, 20)
      .map((row, index) => ({ ...row, rank_no: index + 1 })),
  })).filter((s) => s.items.length);
});

const filteredWeightedSections = computed(() => {
  return weightedRankings.value.filter((s) => {
    if (tfFilter.value && s.timeframe !== tfFilter.value) return false;
    if (dirFilter.value && s.direction !== dirFilter.value) return false;
    return true;
  }).map((s) => ({
    ...s,
    items: (s.items || [])
      .filter((row) => Number(row.volume || 0) >= Number(minVolume.value || 0))
      .slice(0, 20),
  })).filter((s) => s.items.length);
});

async function load(options = {}) {
  const { recompute = false, refreshCache = false } = typeof options === "boolean"
    ? { recompute: options, refreshCache: options }
    : options;
  loading.value = true;
  error.value = "";
  try {
    if (recompute) invalidatePrefix("/api/screen/pattern-rankings");
    const q = new URLSearchParams(isStaticApiMode ? {
      top_n: "200",
      force: "false",
      min_volume: "0",
    } : {
      top_n: "20",
      force: recompute ? "true" : "false",
      min_volume: String(minVolume.value || 0),
    });
    const url = `/api/screen/pattern-rankings?${q.toString()}`;
    const cacheKey = isStaticApiMode ? url : `/api/screen/pattern-rankings?top_n=20&min_volume=${minVolume.value || 0}`;
    const json = await cachedFetch(cacheKey, () => fetchJson(url, { force: refreshCache }), { force: refreshCache });
    meta.value = {
      as_of: json.as_of,
      today: json.today,
      is_trading_day: json.is_trading_day,
      data_is_today: json.data_is_today,
      rebuilt: json.rebuilt,
    };
    sections.value = json.sections || [];
    weightedRankings.value = json.weighted_rankings || [];
  } catch (e) {
    error.value = e.message || "載入失敗";
    sections.value = [];
    weightedRankings.value = [];
  } finally {
    loading.value = false;
  }
}

async function runBacktest() {
  btLoading.value = true;
  btError.value = "";
  try {
    const q = new URLSearchParams({
      hold_days: String(btHoldDays.value || 5),
      min_score: String(btMinScore.value || 0),
      rank_limit: String(btRankLimit.value || 20),
    });
    if (btStartDate.value) q.set("start_date", btStartDate.value);
    if (btEndDate.value) q.set("end_date", btEndDate.value);
    btResult.value = await fetchJson(`/api/screen/pattern-rankings/backtest?${q.toString()}`, { method: "POST" });
  } catch (e) {
    btError.value = e.message || "回測失敗";
    btResult.value = null;
  } finally {
    btLoading.value = false;
  }
}

watch([rankMode, tfFilter, dirFilter, minVolume], () => {
  if (rankMode.value === "pattern" && tfFilter.value === "ALL") tfFilter.value = "";
  if (rankMode.value === "weighted" && dirFilter.value === "both") dirFilter.value = "";
  saveFilters();
});

loadSavedFilters();
load({ recompute: false, refreshCache: false });
</script>

<style scoped>
.tools-row { display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; margin-bottom: .75rem; }
.tools-row label { color: var(--muted); display: inline-flex; align-items: center; gap: .35rem; }
.status-grid { display: flex; flex-wrap: wrap; gap: .75rem 1.25rem; color: var(--muted); }
.status-grid b { color: var(--text); }
.tools-row input { width: 90px; }
.bt-summary { display: flex; flex-wrap: wrap; gap: .75rem 1.25rem; color: var(--muted); margin: .75rem 0; }
.bt-summary b { color: var(--text); }
.section-card { overflow: hidden; }
.section-head { display: flex; align-items: baseline; justify-content: space-between; gap: 1rem; flex-wrap: wrap; }
.section-head h3 { margin: 0 0 .75rem; font-size: 1rem; }
.table-wrap { overflow-x: auto; }
table { min-width: 1120px; }
.bt-table { min-width: 860px; }
.reason { max-width: 520px; }
.cache-note { margin: .75rem 0 0; color: #006f5b; font-size: .88rem; }
</style>
