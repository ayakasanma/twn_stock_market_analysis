<template>
  <div class="watchlist">
    <div class="card">
      <h2>自選股追蹤</h2>
      <p class="muted">
        可指定你要長期觀察的股票，並快速進入 K 線分析或執行分點歷史回補。
      </p>

      <form class="add-row" @submit.prevent="submitWatchlistInput">
        <StockSearch ref="watchlistSearch" v-model="newStockId" placeholder="輸入股票代號或名稱" @submit="addStock" />
        <button type="submit">加入自選</button>
      </form>

      <div class="tools-row">
        <button v-if="!isStaticApiMode" :disabled="historyLoading || !watchlist.length" @click="backfillWatchlist">
          {{ historyLoading ? "回補中..." : "回補自選股近 3 個月分點" }}
        </button>
        <button :disabled="scanLoading || !watchlist.length" @click="scanBuildCandidates">
          {{ scanLoading ? "掃描中..." : "快速建倉評估" }}
        </button>
        <button class="secondary" :disabled="!watchlist.length" @click="clearAll">
          清空自選
        </button>
      </div>

      <p v-if="error" class="error">{{ error }}</p>
      <p v-if="message" class="positive">{{ message }}</p>
    </div>

    <div class="card">
      <h2>快速建倉建議</h2>
      <p class="muted">以估值、價格位置、法人／ETF 與關鍵分點共同評分；分點資料不足會標示，不會直接排除。</p>
      <p v-if="watchlistHistoricalBanner" class="historical-banner" role="status">
        <strong>{{ watchlistHistoricalBanner.title }}</strong>
        <span>{{ watchlistHistoricalBanner.detail }}</span>
      </p>
      <div v-if="scanResult.length" class="table-wrap">
        <table>
          <thead>
          <tr>
            <th>標的</th>
            <th>建倉</th>
            <th>追價 / 回測</th>
            <th>估值</th>
            <th>分批計畫</th>
            <th>盤勢</th>
            <th>族群 / 題材</th>
            <th>分點</th>
            <th>判斷</th>
          </tr>
          </thead>
          <tbody>
          <tr v-for="r in scanResult" :key="r.stock_id">
            <td class="stock-cell">
              <strong>{{ r.stock_id }}</strong>
              <router-link :to="`/chart?stock_id=${r.stock_id}`" class="stock-link">{{ r.name || "-" }}</router-link>
            </td>
            <td class="setup-cell">
              <strong :class="r.setup_score >= 78 ? 'positive' : (r.setup_score >= 66 ? 'warn' : 'muted')">
                {{ r.setup_score?.toFixed(1) }}
              </strong>
              <span v-if="rowDateStatus(r).isHistorical" class="warn">歷史：{{ r.action }}</span>
              <span v-else>{{ r.action }}</span>
            </td>
            <td class="validation-cell">
              <template v-if="rowDateStatus(r).isHistorical">
                <strong class="warn">{{ r.strategy_validation?.is_active_signal === false ? "策略待更新" : "歷史訊號" }}</strong>
                <small class="warn">{{ rowDateStatus(r).detail }}</small>
              </template>
              <template v-else-if="!rowDateStatus(r).isConsistent && r.strategy_validation">
                <strong class="muted">{{ rowDateStatus(r).label || "日期未對齊" }}</strong>
                <small class="warn">{{ rowDateStatus(r).detail }}</small>
              </template>
              <strong v-else-if="hasExecutablePlan(r)" :class="chaseClass(r.chase)">{{ chaseLabel(r.chase) }}</strong>
              <strong v-else class="muted">目前無可執行進場計畫</strong>
              <template v-if="r.strategy_validation">
                <span>{{ strategyFamilyLabel(r.strategy_validation.family) }}</span>
                <small v-if="!rowDateStatus(r).isHistorical && rowDateStatus(r).strategyDate">策略日 {{ rowDateStatus(r).strategyDate }}</small>
                <small v-if="r.strategy_validation.is_active_signal === false" class="warn">目前未觸發，只顯示條件式歷史</small>
                <small>樣本外 n={{ fmtInt(r.strategy_validation.backtest?.walk_forward_market?.sample_count) }}</small>
                <small>{{ r.strategy_validation.family === "distribution_warning" ? "避跌效益" : "淨平均" }} <b :class="metricClass(r.strategy_validation.backtest?.walk_forward_market?.avg_return_pct)">{{ pct(r.strategy_validation.backtest?.walk_forward_market?.avg_return_pct) }}</b> · 勝率 {{ pct(r.strategy_validation.backtest?.walk_forward_market?.win_rate_pct) }}</small>
              </template>
              <small v-else>今日無經回測策略訊號，維持觀察</small>
            </td>
            <td class="valuation-cell">
              <span :class="tierClass(r.valuation_tier)">{{ r.valuation_tier || "-" }}</span>
              <small v-if="r.cycle_tier && r.cycle_tier !== r.valuation_tier">上緣 {{ r.cycle_tier }}</small>
              <small v-if="r.forecast_eps != null">前瞻 EPS {{ fmtNumber(r.forecast_eps) }}</small>
            </td>
            <td class="plan-cell">
              <template v-if="hasExecutablePlan(r)">
                <strong>{{ r.suggest_buy_range?.[0] }} - {{ r.suggest_buy_range?.[1] }}</strong>
                <span>{{ trancheLabel(r.entry_plan) }}</span>
                <small>風險停損 {{ r.suggest_stop_loss }}</small>
                <small v-if="r.exit_plan?.targets?.length || r.exit_plan?.time_stop_days">
                  <template v-if="r.exit_plan?.targets?.length">目標 {{ r.exit_plan.targets.join(" / ") }} · </template>時間出場 {{ r.exit_plan.time_stop_days || "-" }} 日
                </small>
              </template>
              <template v-else>
                <strong :class="rowDateStatus(r).isHistorical ? 'warn' : 'muted'">
                  {{ rowDateStatus(r).isHistorical ? "歷史訊號（不提供進場價）" : "不提供進場價" }}
                </strong>
                <small>{{ executionBlockReason(r) }}</small>
              </template>
            </td>
            <td class="market-cell">
              <span>當日 {{ signedPct(r.day_chg_pct) }}</span>
              <span>MA20 {{ signedPct(r.ma20_gap_pct) }}</span>
            </td>
            <td class="theme-cell">
              <strong>{{ r.precise_group || r.industry || "-" }}</strong>
              <span>{{ (r.hot_tags || []).slice(0, 3).join(" / ") || "-" }}</span>
            </td>
            <td class="branch-cell">
              <span>關鍵度 {{ r.key_branch?.key_score ?? "-" }}</span>
              <span>{{ r.branch_coverage_days ?? 0 }} 日覆蓋</span>
            </td>
            <td class="judgement-cell">
              <span>{{ (r.reasons || []).slice(0, 2).join("；") || "-" }}</span>
              <small v-if="r.risk_flags?.length" class="risk">{{ r.risk_flags.slice(0, 2).join("；") }}</small>
            </td>
          </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="muted">尚未掃描，請先按「快速建倉評估」。</p>
    </div>

    <div class="card">
      <h2>追蹤清單（{{ watchlist.length }} 檔）</h2>
      <div v-if="watchlist.length" class="table-wrap">
        <table>
          <thead>
          <tr>
            <th>股票代號</th>
            <th>股票名稱</th>
            <th>估值帶</th>
            <th>加入時間</th>
            <th>連結</th>
          </tr>
          </thead>
          <tbody>
          <tr v-for="item in watchlist" :key="item.stock_id">
            <td>{{ item.stock_id }}</td>
            <td>{{ item.name || "-" }}</td>
            <td :class="tierClass(item.valuation_tier)">{{ item.valuation_tier || "-" }}</td>
            <td>{{ formatTime(item.added_at) }}</td>
            <td class="ops">
              <router-link :to="`/chart?stock_id=${item.stock_id}`">K 線</router-link>
              <router-link :to="keyBranchLink(item.stock_id)">關鍵分點</router-link>
              <button class="danger" @click="removeStock(item.stock_id)">移除</button>
            </td>
          </tr>
          </tbody>
        </table>
      </div>
      <p v-else-if="isStaticApiMode" class="muted">這台裝置尚未加入自選股。</p>
      <p v-else class="muted">目前沒有自選股，先加入你想追蹤的股票代號。</p>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, shallowRef, onMounted } from "vue";
import { cachedFetch, fetchJson, fetchStaticManifest, invalidate, isStaticApiMode } from "../stores/apiCache";
import {
  assessWatchlistRowDate,
  isWatchlistPlanExecutable,
  normalizeIsoDate,
  resolveManifestKlineDate,
} from "../models/chartModel.js";
import { strategyFamilyLabel } from "../models/strategyEvidenceModel.js";
import StockSearch from "../components/StockSearch.vue";

const WATCHLIST_KEY = "chip_strategy_watchlist_v1";
const WATCHLIST_LEGACY_BACKUP_KEY = "chip_strategy_watchlist_v1_migrated_backup";

const watchlist = ref([]);
const watchlistSearch = ref(null);
const newStockId = ref("");
const error = ref("");
const message = ref("");
const historyLoading = ref(false);
const scanLoading = ref(false);
const scanResult = shallowRef([]);
const entrySignals = shallowRef({});
const entrySignalsAsOf = ref("");
const scanAsOf = ref("");
const manifest = shallowRef(null);

const manifestKlineDate = computed(() => resolveManifestKlineDate(manifest.value));
const watchlistDateContext = computed(() => ({
  latestKlineDate: manifestKlineDate.value,
  payloadAsOf: scanAsOf.value || entrySignalsAsOf.value || null,
}));
const watchlistHistoricalBanner = computed(() => {
  const kDate = manifestKlineDate.value;
  const sDate = normalizeIsoDate(scanAsOf.value || entrySignalsAsOf.value);
  if (kDate && sDate && kDate > sDate) {
    return {
      title: `歷史訊號（策略日 ${sDate}，K 線已更新至 ${kDate}）`,
      detail: "最新收盤 K 線已更新，完整盤後建倉與策略資料尚未重算；以下舊日期訊號僅供歷史檢視，暫不顯示可執行進場價位。",
    };
  }
  const historicalRow = scanResult.value
    .map((row) => rowDateStatus(row))
    .find((status) => status.isHistorical);
  if (historicalRow) {
    return {
      title: historicalRow.detail || "歷史訊號提醒",
      detail: "部分標的的策略基準日落後於最新 K 線日；舊日期訊號僅供歷史檢視，已停用可執行進場價位。",
    };
  }
  return null;
});

function normalizeStockId(v) {
  return String(v || "")
    .trim()
    .toUpperCase()
    .replace(/[^0-9A-Z]/g, "");
}

function readLegacyWatchlist() {
  try {
    const raw = localStorage.getItem(WATCHLIST_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .map((x) => normalizeStockId(x?.stock_id || x))
      .filter((x) => !!x);
  } catch {
    return [];
  }
}

function saveStaticWatchlist(ids) {
  localStorage.setItem(WATCHLIST_KEY, JSON.stringify(ids.map((stock_id) => ({ stock_id }))));
}

async function loadEntrySignals(force = false) {
  const url = "/api/market/entry-signals?limit=5000";
  const payload = await cachedFetch(url, () => fetchJson(url, { force }), { force });
  entrySignalsAsOf.value = payload?.as_of || "";
  entrySignals.value = Object.fromEntries(
    (payload.items || []).map((item) => [String(item.stock_id), item])
  );
  return entrySignals.value;
}

async function loadWatchlistFromApi(force = false) {
  if (isStaticApiMode) {
    const ids = readLegacyWatchlist();
    watchlist.value = ids.map((stockId) => {
      const signal = entrySignals.value[stockId] || {};
      return {
        stock_id: stockId,
        name: signal.name || "",
        valuation_tier: signal.valuation_tier || null,
        added_at: "本機自選",
      };
    });
    return;
  }
  if (force) invalidate("/api/watchlist");
  const data = await cachedFetch("/api/watchlist", () => fetchJson("/api/watchlist", { force }), { force });
  const items = data.items || [];
  if (!items.length) {
    watchlist.value = [];
    return;
  }
  const ids = items.map((x) => x.stock_id).join(",");
  try {
    const valUrl = `/api/valuation?stock_ids=${encodeURIComponent(ids)}&limit=${Math.max(50, items.length)}`;
    const val = await cachedFetch(valUrl, () => fetchJson(valUrl, { force }), { force });
    const tierMap = Object.fromEntries(
      (val.items || []).map((v) => [v.stock_id, v.tier])
    );
    watchlist.value = items.map((x) => ({
      ...x,
      valuation_tier: tierMap[x.stock_id] || null,
    }));
  } catch {
    watchlist.value = items;
  }
}

function tierClass(tier) {
  if (!tier) return "muted";
  if (tier === "特價" || tier === "便宜") return "positive";
  if (tier === "昂貴" || tier === "瘋狂") return "negative";
  return "";
}

function keyBranchLink(stockId) {
  return `/key-branch?tab=deep&stock_id=${encodeURIComponent(stockId)}`;
}

async function migrateLegacyWatchlistIfNeeded() {
  if (isStaticApiMode) return;
  const legacyIds = readLegacyWatchlist();
  if (!legacyIds.length) return;
  try {
    const ids = legacyIds.join(",");
    await fetchJson(`/api/watchlist/import?stock_ids=${encodeURIComponent(ids)}`, { method: "POST" });
    invalidate("/api/watchlist");
    localStorage.setItem(WATCHLIST_LEGACY_BACKUP_KEY, localStorage.getItem(WATCHLIST_KEY) || "[]");
    localStorage.removeItem(WATCHLIST_KEY);
    message.value = `已將舊版本機自選股匯入資料庫（${legacyIds.length} 檔）。`;
  } catch {
    // 保留舊資料，不中斷畫面
  }
}

async function initPage() {
  error.value = "";
  if (isStaticApiMode) {
    const [signalsRes, manifestRes] = await Promise.allSettled([
      loadEntrySignals(),
      fetchStaticManifest(),
    ]);
    if (signalsRes.status === "rejected") {
      error.value = signalsRes.reason?.message || "載入全市場建倉資料失敗";
    }
    if (manifestRes.status === "fulfilled" && manifestRes.value) {
      manifest.value = manifestRes.value;
    }
  }
  await migrateLegacyWatchlistIfNeeded();
  await loadWatchlistFromApi(false);
}

function submitWatchlistInput() {
  if (newStockId.value.trim()) {
    addStock();
    return;
  }
  if (watchlistSearch.value?.submit() === false) {
    error.value = "請輸入完整代號或名稱，或從搜尋結果選擇股票。";
  }
}

async function addStock(selectedItem) {
  error.value = "";
  message.value = "";
  const stockId = normalizeStockId(selectedItem?.stock_id || newStockId.value);
  if (!stockId) {
    error.value = "請先輸入股票代號。";
    return;
  }
  if (watchlist.value.some((x) => x.stock_id === stockId)) {
    error.value = `股票 ${stockId} 已在自選清單。`;
    return;
  }
  if (isStaticApiMode) {
    if (!Object.keys(entrySignals.value).length) {
      try {
        await loadEntrySignals();
      } catch (e) {
        error.value = e?.message || "載入全市場建倉資料失敗";
        return;
      }
    }
    if (!entrySignals.value[stockId]) {
      error.value = `找不到 ${stockId} 的市場資料。`;
      return;
    }
    saveStaticWatchlist([...readLegacyWatchlist(), stockId]);
    await loadWatchlistFromApi(false);
    newStockId.value = "";
    watchlistSearch.value?.reset();
    message.value = `已加入 ${stockId}（儲存在這台裝置）。`;
    return;
  }
  try {
    await fetchJson(`/api/watchlist/add?stock_id=${encodeURIComponent(stockId)}`, { method: "POST" });
    invalidate("/api/watchlist");
    await loadWatchlistFromApi(true);
    newStockId.value = "";
    watchlistSearch.value?.reset();
    message.value = `已加入 ${stockId}。`;
  } catch (e) {
    error.value = e?.message || "加入失敗";
  }
}

async function removeStock(stockId) {
  error.value = "";
  message.value = "";
  if (isStaticApiMode) {
    saveStaticWatchlist(readLegacyWatchlist().filter((id) => id !== stockId));
    await loadWatchlistFromApi(false);
    message.value = `已移除 ${stockId}。`;
    return;
  }
  try {
    await fetchJson(`/api/watchlist/remove?stock_id=${encodeURIComponent(stockId)}`, { method: "POST" });
    invalidate("/api/watchlist");
    await loadWatchlistFromApi(true);
    message.value = `已移除 ${stockId}。`;
  } catch (e) {
    error.value = e?.message || "移除失敗";
  }
}

async function clearAll() {
  error.value = "";
  message.value = "";
  if (isStaticApiMode) {
    saveStaticWatchlist([]);
    watchlist.value = [];
    scanResult.value = [];
    message.value = "已清空本機自選股。";
    return;
  }
  try {
    await fetchJson("/api/watchlist/clear", { method: "POST" });
    invalidate("/api/watchlist");
    watchlist.value = [];
    scanResult.value = [];
    message.value = "已清空自選清單。";
  } catch (e) {
    error.value = e?.message || "清空失敗";
  }
}

async function backfillWatchlist() {
  if (!watchlist.value.length) return;
  historyLoading.value = true;
  error.value = "";
  message.value = "";
  try {
    const ids = watchlist.value.map((x) => x.stock_id).join(",");
    const data = await fetchJson(
      `/api/data/load-sinotrade-mainforce-history-bulk?months=3&stock_ids=${encodeURIComponent(ids)}`,
      { method: "POST" }
    );
    message.value = `回補完成：共載入 ${data.loaded_total ?? 0} 筆，交易日 ${data.days ?? 0} 天。`;
  } catch (e) {
    error.value = e?.message || "回補失敗";
  } finally {
    historyLoading.value = false;
  }
}

async function scanBuildCandidates() {
  if (!watchlist.value.length) return;
  scanLoading.value = true;
  error.value = "";
  message.value = "";
  try {
    const ids = watchlist.value.map((x) => x.stock_id).join(",");
    if (isStaticApiMode) {
      const tasks = [];
      if (!Object.keys(entrySignals.value).length) tasks.push(loadEntrySignals());
      if (!manifest.value) {
        tasks.push(fetchStaticManifest().then((m) => { if (m) manifest.value = m; }));
      }
      if (tasks.length) await Promise.all(tasks);
      scanAsOf.value = entrySignalsAsOf.value || "";
      scanResult.value = ids
        .split(",")
        .map((id) => entrySignals.value[id])
        .filter(Boolean)
        .sort((a, b) => Number(b.setup_score || 0) - Number(a.setup_score || 0));
      message.value = `評估完成：${scanResult.value.length} 檔候選（基準日 ${entrySignalsAsOf.value || "-"}，每日靜態快取更新）。`;
      return;
    }
    const data = await fetchJson(
      `/api/watchlist/build-candidates?stock_ids=${encodeURIComponent(ids)}&lookback_days=180&limit=${Math.max(50, watchlist.value.length)}`
    );
    scanAsOf.value = data.as_of || "";
    scanResult.value = data.items || [];
    message.value = `掃描完成：${scanResult.value.length} 檔候選（基準日 ${data.as_of || "-"}）。`;
  } catch (e) {
    error.value = e?.message || "掃描失敗";
    scanResult.value = [];
  } finally {
    scanLoading.value = false;
  }
}

function trancheLabel(plan) {
  const items = plan?.tranches || [];
  return items.map((x) => `${x.label} ${x.weight_pct}% @ ${x.limit_price}`).join("；") || "-";
}

function signedPct(value) {
  if (value == null || value === "" || typeof value === "boolean") return "-";
  const n = Number(value);
  return Number.isFinite(n) ? `${n > 0 ? "+" : ""}${n.toFixed(2)}%` : "-";
}

function fmtNumber(value) {
  if (value == null || value === "" || typeof value === "boolean") return "-";
  const n = Number(value);
  return Number.isFinite(n) ? n.toFixed(2) : "-";
}

function fmtInt(value) {
  if (value == null || value === "" || typeof value === "boolean") return "-";
  const n = Number(value);
  return Number.isFinite(n) ? Math.round(n).toLocaleString() : "-";
}

function pct(value) {
  if (value == null || value === "" || typeof value === "boolean") return "-";
  const n = Number(value);
  return Number.isFinite(n) ? `${n.toFixed(2)}%` : "-";
}

function metricClass(value) {
  if (value == null || value === "" || typeof value === "boolean") return "muted";
  const n = Number(value);
  return !Number.isFinite(n) ? "muted" : n > 0 ? "positive" : n < 0 ? "negative" : "";
}

function rowDateStatus(row) {
  return assessWatchlistRowDate(row, watchlistDateContext.value);
}

function hasExecutablePlan(row) {
  return isWatchlistPlanExecutable(row, watchlistDateContext.value);
}

function executionBlockReason(row) {
  if (!row?.strategy_validation) return "今日沒有經回測且已觸發的策略訊號";
  const dateStatus = rowDateStatus(row);
  if (dateStatus.isHistorical) {
    if (row.strategy_validation.is_active_signal === false) {
      return `盤後策略基準日 ${dateStatus.strategyDate}（K 線已更新至 ${dateStatus.latestKlineDate}），當日未觸發訊號`;
    }
    return dateStatus.detail || "歷史訊號，待完整盤後分析更新";
  }
  if (!dateStatus.isConsistent) {
    return dateStatus.detail || "策略與 K 線日期未對齊，暫不提供進場價";
  }
  if (row.strategy_validation.evidence_gate?.actionable !== true || row.strategy_validation.decision === "wait_backtest_evidence") {
    return "樣本外淨期望／PF 門檻尚未通過或未知";
  }
  return "訊號或確認條件尚未成立";
}

function chaseLabel(value) {
  return ({ chase_allowed: "突破初段可追", pullback_only: "只等回檔", do_not_chase: "暫不追高，等待條件" })[value] || "等待確認";
}

function chaseClass(value) {
  return value === "chase_allowed" ? "positive" : "warn";
}

function formatTime(ts) {
  try {
    const parsed = new Date(ts);
    return Number.isNaN(parsed.getTime()) ? (ts || "-") : parsed.toLocaleString("zh-TW", { hour12: false });
  } catch {
    return ts || "-";
  }
}

onMounted(initPage);
</script>

<style scoped>
.watchlist {
  display: flex;
  flex-direction: column;
  gap: 1rem;
}
.historical-banner {
  display: grid;
  gap: 0.2rem;
  margin: 0.65rem 0 0.85rem;
  padding: 0.6rem 0.75rem;
  border-left: 3px solid var(--warn);
  border-radius: 6px;
  background: var(--warn-weak);
  color: var(--warn);
  font-size: 0.82rem;
  line-height: 1.48;
}
.historical-banner span {
  color: var(--text-2);
  font-size: 0.76rem;
}
.watchlist table { min-width: 1320px; }
.table-wrap {
  overflow-x: auto;
  max-width: 100%;
  -webkit-overflow-scrolling: touch;
}
.add-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
  margin: 0.5rem 0 0.75rem 0;
}
.add-row :deep(.stock-search) {
  flex: 1 1 220px;
}
.add-row > button {
  flex: 0 0 auto;
  white-space: nowrap;
}
.tools-row {
  display: flex;
  gap: 0.5rem;
  flex-wrap: wrap;
}
@media (max-width: 520px) {
  .add-row > button {
    width: 100%;
  }
}
.stock-cell strong,
.stock-cell .stock-link,
.setup-cell strong,
.setup-cell span,
.validation-cell > *,
.valuation-cell > *,
.plan-cell > *,
.market-cell span,
.theme-cell > *,
.branch-cell span,
.judgement-cell > * { display: block; }
.setup-cell strong { font-size: 1rem; }
.setup-cell span,
.validation-cell span,
.validation-cell small,
.valuation-cell small,
.plan-cell small,
.market-cell span,
.theme-cell span,
.branch-cell span,
.judgement-cell small { color: var(--muted); font-size: 0.78rem; line-height: 1.45; }
.plan-cell { min-width: 220px; }
.validation-cell { min-width: 170px; }
.validation-cell strong,
.validation-cell span,
.validation-cell small { display: block; line-height: 1.45; }
.validation-cell small { color: var(--muted); font-size: .72rem; }
.plan-cell span,
.theme-cell span,
.judgement-cell span { font-size: 0.8rem; line-height: 1.45; white-space: normal; }
.market-cell { min-width: 92px; }
.branch-cell { min-width: 96px; }
.judgement-cell { min-width: 180px; max-width: 260px; }
.risk {
  white-space: normal;
  color: var(--negative);
  font-size: 0.82rem;
}
.ops {
  display: flex;
  gap: 0.75rem;
  align-items: center;
  flex-wrap: wrap;
}
.ops a {
  color: var(--accent);
  text-decoration: none;
}
.stock-link { color: var(--accent); text-decoration: none; font-weight: 700; }
.stock-link:hover { text-decoration: underline; }
button.danger {
  background: var(--negative);
  padding: 0.3rem 0.65rem;
  font-size: 0.82rem;
}
button.danger:hover {
  opacity: 0.85;
}
</style>
