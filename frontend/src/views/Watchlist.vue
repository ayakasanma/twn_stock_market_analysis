<template>
  <div class="watchlist">
    <div class="card">
      <div class="page-head">
        <div>
          <h2>自選股追蹤</h2>
          <p class="muted subtitle">
            {{ isStaticApiMode ? "管理本機自選清單，快速查看 K 線分析與建倉評估。" : "管理追蹤清單，快速查看 K 線、建倉評估或回補分點歷史。" }}
          </p>
        </div>
        <div class="page-actions">
          <button :disabled="scanLoading || !watchlist.length" @click="scanBuildCandidates">
            {{ scanLoading ? "掃描中…" : "快速建倉評估" }}
          </button>
          <button v-if="!isStaticApiMode" class="secondary" :disabled="historyLoading || !watchlist.length" @click="backfillWatchlist">
            {{ historyLoading ? "回補中…" : "回補近 3 月分點" }}
          </button>
          <button class="secondary" :disabled="!watchlist.length" @click="clearAll">
            清空自選
          </button>
        </div>
      </div>

      <form class="add-row" @submit.prevent="submitWatchlistInput">
        <StockSearch ref="watchlistSearch" v-model="newStockId" placeholder="輸入股票代號或名稱，例如 2330、台積電" @submit="addStock" />
        <button type="submit">加入自選</button>
      </form>

      <p v-if="error" class="error feedback">{{ error }}</p>
      <p v-if="message" class="positive feedback">{{ message }}</p>
    </div>

    <div class="card">
      <div class="page-head">
        <div>
          <h2>快速建倉建議</h2>
          <p class="muted subtitle">結合估值、價格位置、法人／ETF 與關鍵分點評分；分點不足仍保留標示。</p>
        </div>
        <span v-if="scanResult.length && (scanAsOf || entrySignalsAsOf)" class="ui-pill muted num">
          基準日 {{ scanAsOf || entrySignalsAsOf }} · {{ scanResult.length }} 檔
        </span>
      </div>

      <p v-if="watchlistHistoricalBanner" class="historical-banner" role="status">
        <strong>{{ watchlistHistoricalBanner.title }}</strong>
        <span>{{ watchlistHistoricalBanner.detail }}</span>
      </p>

      <div v-if="scanResult.length" class="table-wrap">
        <table class="scan-table">
          <thead>
          <tr>
            <th>標的 / 族群</th>
            <th>建倉評分</th>
            <th>策略狀態 / 樣本外</th>
            <th>估值</th>
            <th>分批計畫</th>
            <th>盤勢</th>
            <th>10日分點分</th>
            <th>重點判斷</th>
          </tr>
          </thead>
          <tbody>
          <tr v-for="r in scanResult" :key="r.stock_id">
            <td class="stock-cell">
              <router-link :to="`/chart?stock_id=${r.stock_id}`" class="stock-link">
                <strong class="num">{{ r.stock_id }}</strong> {{ r.name || "-" }}
              </router-link>
              <span class="sub-meta">{{ r.precise_group || r.industry || "-" }}</span>
              <span v-if="r.hot_tags?.length" class="tag-line">{{ r.hot_tags.slice(0, 2).join(" · ") }}</span>
            </td>
            <td class="setup-cell">
              <strong class="num" :class="setupScoreClass(r)">
                {{ r.setup_score?.toFixed(1) }}
              </strong>
              <span :class="actionToneClass(r)">
                {{ rowDateStatus(r).isHistorical ? `歷史：${r.action}` : r.action }}
              </span>
            </td>
            <td class="validation-cell" :title="rowDateStatus(r).detail || rowBlockMeta(r).detailReason || ''">
              <template v-if="rowDateStatus(r).isHistorical">
                <span class="ui-pill warn">{{ r.strategy_validation?.is_active_signal === false ? "歷史・待更新" : "歷史訊號" }}</span>
                <small v-if="rowDateStatus(r).strategyDate" class="num">策略日 {{ rowDateStatus(r).strategyDate }}</small>
              </template>
              <template v-else-if="!rowDateStatus(r).isConsistent && r.strategy_validation">
                <span class="ui-pill muted">{{ rowDateStatus(r).label || "日期未對齊" }}</span>
                <small>{{ rowDateStatus(r).detail }}</small>
              </template>
              <span v-else-if="hasExecutablePlan(r)" :class="['ui-pill', r.chase === 'chase_allowed' ? 'pos' : 'warn']">{{ chaseLabel(r.chase) }}</span>
              <span v-else :class="['ui-pill', rowBlockMeta(r).badgeTone]">{{ rowBlockMeta(r).badgeLabel }}</span>
              <template v-if="r.strategy_validation">
                <span class="family-name">
                  {{ strategyFamilyLabel(r.strategy_validation.family) }}
                  <em v-if="r.strategy_validation.market_view" :class="['mv-mini', `mv-${rowMarketViewMeta(r).tone}`]">{{ rowMarketViewMeta(r).shortLabel }}</em>
                </span>
                <small v-if="!rowDateStatus(r).isHistorical && r.strategy_validation.is_active_signal === false" class="warn">未觸發（僅歷史統計）</small>
                <small class="num">
                  {{ r.strategy_validation.family === "distribution_warning" ? "避跌" : "淨均" }}
                  <b :class="metricClass(r.strategy_validation.backtest?.walk_forward_market?.avg_return_pct)">{{ pct(r.strategy_validation.backtest?.walk_forward_market?.avg_return_pct) }}</b>
                  · 勝率 {{ pct(r.strategy_validation.backtest?.walk_forward_market?.win_rate_pct) }}
                  · n={{ fmtInt(r.strategy_validation.backtest?.walk_forward_market?.sample_count) }}
                </small>
              </template>
              <small v-else>無策略訊號，維持觀察</small>
            </td>
            <td class="valuation-cell">
              <router-link :to="valuationLink(r.stock_id)" :class="['tier-text', 'val-inline-link', tierClass(r.valuation_tier)]">
                {{ r.valuation_tier || EM_DASH }}
              </router-link>
              <small v-if="r.val_is_ps" class="num"><span class="ps-tag">{{ r.val_multiple_label }}</span></small>
              <small v-else-if="r.val_is_pb" class="num"><span class="pb-tag">{{ r.val_multiple_label }}</span></small>
              <small v-else-if="r.val_multiple_label && r.val_multiple_label !== EM_DASH" class="num">PE {{ r.val_multiple_label }}</small>
              <small v-if="r.val_upside_pct != null" class="num">
                空間 <b :class="metricClass(r.val_upside_pct)">{{ formatSignedPercent(r.val_upside_pct, 1) }}</b>
              </small>
              <small v-if="r.cycle_tier && r.cycle_tier !== r.valuation_tier">上緣 {{ r.cycle_tier }}</small>
              <small v-if="!r.val_is_ps && !r.val_is_pb && r.val_status !== 'no_eps' && valuationFinite(r.forecast_eps) !== null" class="num">EPS {{ formatFixed(r.forecast_eps, 2) }}</small>
            </td>
            <td class="plan-cell" :title="hasExecutablePlan(r) ? '' : executionBlockReason(r)">
              <template v-if="hasExecutablePlan(r)">
                <strong class="num">{{ r.suggest_buy_range?.[0] }} – {{ r.suggest_buy_range?.[1] }}</strong>
                <span>{{ trancheLabel(r.entry_plan) }}</span>
                <small class="num">停損 {{ r.suggest_stop_loss }}</small>
                <small v-if="r.exit_plan?.targets?.length || r.exit_plan?.time_stop_days" class="num">
                  <template v-if="r.exit_plan?.targets?.length">目標 {{ r.exit_plan.targets.join(" / ") }} · </template>{{ r.exit_plan.time_stop_days || "-" }} 日出場
                </small>
              </template>
              <template v-else>
                <strong :class="rowDateStatus(r).isHistorical ? 'warn' : (rowBlockMeta(r).badgeTone === 'neg' ? 'negative' : 'muted')">
                  {{ rowDateStatus(r).isHistorical ? "歷史訊號・不提供價位" : "不提供進場價" }}
                </strong>
                <small>{{ shortExecutionBlockReason(r) }}</small>
              </template>
            </td>
            <td class="market-cell num">
              <span :class="metricClass(r.day_chg_pct)">日 {{ signedPct(r.day_chg_pct) }}</span>
              <span class="sub-meta">MA20 {{ signedPct(r.ma20_gap_pct) }}</span>
            </td>
            <td class="branch-cell num">
              <strong>{{ r.key_branch?.key_score ?? "-" }}</strong>
              <span class="sub-meta">180日覆蓋 {{ r.branch_coverage_days ?? 0 }} 日</span>
            </td>
            <td class="judgement-cell">
              <span>{{ (r.reasons || []).slice(0, 2).join("；") || "-" }}</span>
              <small v-if="r.risk_flags?.length" class="risk">{{ r.risk_flags.slice(0, 2).join("；") }}</small>
            </td>
          </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="muted empty-hint">
        {{ watchlist.length ? "按上方「快速建倉評估」即可一次掃描自選清單。" : "加入自選股後即可執行快速建倉評估。" }}
      </p>
    </div>

    <div class="card">
      <div class="page-head">
        <h2>追蹤清單（{{ watchlist.length }} 檔）</h2>
        <span v-if="isStaticApiMode" class="ui-pill muted">儲存於此裝置</span>
      </div>
      <div v-if="watchlist.length" class="table-wrap">
        <table class="list-table">
          <thead>
          <tr>
            <th>標的</th>
            <th>估值帶</th>
            <th>PE / P/B / P/S</th>
            <th>合理價空間</th>
            <th v-if="!isStaticApiMode">加入時間</th>
            <th>操作</th>
          </tr>
          </thead>
          <tbody>
          <tr v-for="item in watchlist" :key="item.stock_id">
            <td>
              <router-link :to="chartLink(item.stock_id)" class="stock-link">
                <strong class="num">{{ item.stock_id }}</strong> {{ item.name || EM_DASH }}
              </router-link>
            </td>
            <td>
              <router-link :to="valuationLink(item.stock_id)" :class="['tier-text', 'val-inline-link', tierClass(item.valuation_tier)]">
                {{ item.valuation_tier || EM_DASH }}
              </router-link>
            </td>
            <td class="num val-multiple-cell">
              <span v-if="item.is_ps" class="ps-tag">{{ item.multiple_label }}</span>
              <span v-else-if="item.is_pb" class="pb-tag">{{ item.multiple_label }}</span>
              <template v-else>{{ item.multiple_label }}</template>
            </td>
            <td class="num val-upside-cell">
              <strong :class="metricClass(item.upside_to_fair_pct)">{{ formatSignedPercent(item.upside_to_fair_pct, 1) }}</strong>
              <small v-if="item.fair_price != null" class="sub-meta">合理 {{ formatDynamicPrice(item.fair_price) }}</small>
            </td>
            <td v-if="!isStaticApiMode" class="num muted">{{ formatTime(item.added_at) }}</td>
            <td class="ops">
              <router-link :to="chartLink(item.stock_id)">K 線</router-link>
              <router-link :to="valuationLink(item.stock_id)">估值</router-link>
              <router-link :to="keyBranchLink(item.stock_id)">關鍵分點</router-link>
              <button class="danger" @click="removeStock(item.stock_id)">移除</button>
            </td>
          </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="muted empty-hint">
        {{ isStaticApiMode ? "這台裝置尚未加入自選股。" : "尚未加入任何自選股，先從上方搜尋框新增標的。" }}
      </p>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, shallowRef, onMounted, onBeforeUnmount } from "vue";
import { cachedFetch, fetchJson, fetchStaticManifest, invalidate, isStaticApiMode } from "../stores/apiCache";
import {
  assessWatchlistRowDate,
  describeWatchlistBlock,
  isWatchlistPlanExecutable,
  normalizeIsoDate,
  resolveManifestKlineDate,
} from "../models/chartModel.js";
import { describeMarketView, strategyFamilyLabel } from "../models/strategyEvidenceModel.js";
import {
  EM_DASH,
  WATCHLIST_STORAGE_KEY,
  computeFairPrice,
  computeRowPe,
  computeUpsidePct,
  formatDynamicPrice,
  formatFixed,
  formatRowMultiple,
  formatSignedPercent,
  isPbValuation,
  isPsValuation,
  normalizeWatchlistStockId,
  parseWatchlistStorage,
  serializeWatchlistStorage,
  valuationFinite,
} from "../models/valuationModel.js";
import StockSearch from "../components/StockSearch.vue";

const WATCHLIST_LEGACY_BACKUP_KEY = "chip_strategy_watchlist_v1_migrated_backup";
const VALUATION_LIST_URL = "/api/valuation?sort=stock_id&direction=asc&limit=5000";

const watchlist = ref([]);
const watchlistSearch = ref(null);
const newStockId = ref("");
const error = ref("");
const message = ref("");
const historyLoading = ref(false);
const scanLoading = ref(false);
const scanResult = shallowRef([]);
const entrySignals = shallowRef({});
const valuationMap = shallowRef({});
const entrySignalsAsOf = ref("");
const scanAsOf = ref("");
const manifest = shallowRef(null);
let unmounted = false;
onBeforeUnmount(() => {
  unmounted = true;
});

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

function extractValuationSummary(valRow) {
  if (!valRow || typeof valRow !== "object") {
    return {
      tier: null,
      valuation_status: null,
      band_metric: null,
      is_ps: false,
      is_pb: false,
      current_pe: null,
      current_ps: null,
      multiple_label: EM_DASH,
      fair_price: null,
      upside_to_fair_pct: null,
      pb_ratio: null,
      dividend_yield: null,
    };
  }
  const status = typeof valRow.status === "string" ? valRow.status : null;
  const isNonOk = Boolean(status && !status.startsWith("ok_"));
  const isPs = !isNonOk && isPsValuation(valRow);
  const isPb = !isNonOk && !isPs && isPbValuation(valRow);
  const isNonPe = isPs || isPb;
  return {
    tier: valRow.tier || null,
    valuation_status: status,
    band_metric: valRow.band_metric || null,
    is_ps: isPs,
    is_pb: isPb,
    current_pe: (!isNonPe && !isNonOk) ? computeRowPe(valRow) : null,
    current_ps: isPs ? valuationFinite(valRow.current_ps) : null,
    multiple_label: isNonOk ? EM_DASH : formatRowMultiple(valRow),
    fair_price: isNonOk ? null : computeFairPrice(valRow),
    upside_to_fair_pct: isNonOk ? null : computeUpsidePct(valRow),
    pb_ratio: valuationFinite(valRow.pb_ratio),
    dividend_yield: valuationFinite(valRow.dividend_yield),
  };
}

function attachScanValuation(row, valRow) {
  const val = extractValuationSummary(valRow);
  const resolvedTier = (row?.valuation_tier && row.valuation_tier !== "未知")
    ? row.valuation_tier
    : (val.tier || row?.valuation_tier || null);
  return {
    ...row,
    valuation_tier: resolvedTier,
    val_status: val.valuation_status,
    val_is_ps: val.is_ps,
    val_is_pb: val.is_pb,
    val_multiple_label: val.multiple_label,
    val_fair_price: val.fair_price,
    val_upside_pct: val.upside_to_fair_pct,
  };
}

function readLegacyWatchlist() {
  try {
    return parseWatchlistStorage(localStorage.getItem(WATCHLIST_STORAGE_KEY));
  } catch {
    return [];
  }
}

function saveStaticWatchlist(ids) {
  try {
    localStorage.setItem(WATCHLIST_STORAGE_KEY, serializeWatchlistStorage(ids));
  } catch {
    // 忽略儲存空間受限或隱私模式例外
  }
}

async function loadEntrySignals(force = false) {
  const url = "/api/market/entry-signals?limit=5000";
  const payload = await cachedFetch(url, () => fetchJson(url, { force }), { force });
  if (unmounted) return entrySignals.value;
  entrySignalsAsOf.value = payload?.as_of || "";
  entrySignals.value = Object.fromEntries(
    (payload.items || []).map((item) => [String(item.stock_id), item])
  );
  return entrySignals.value;
}

async function loadValuationSnapshotMap(force = false) {
  try {
    const payload = await cachedFetch(
      VALUATION_LIST_URL,
      () => fetchJson(VALUATION_LIST_URL, { force }),
      { force }
    );
    if (unmounted) return valuationMap.value;
    valuationMap.value = Object.fromEntries(
      (payload?.items || [])
        .filter((item) => item?.stock_id)
        .map((item) => [String(item.stock_id), item])
    );
  } catch {
    if (!unmounted && !Object.keys(valuationMap.value).length) {
      valuationMap.value = {};
    }
  }
  return valuationMap.value;
}

async function loadWatchlistFromApi(force = false) {
  if (isStaticApiMode) {
    const ids = readLegacyWatchlist();
    watchlist.value = ids.map((stockId) => {
      const signal = entrySignals.value[stockId] || {};
      const rawVal = valuationMap.value[stockId] || null;
      const val = extractValuationSummary(rawVal);
      const resolvedTier = (val.tier && val.tier !== "未知")
        ? val.tier
        : (signal.valuation_tier || val.tier || null);
      return {
        stock_id: stockId,
        name: signal.name || rawVal?.name || "",
        valuation_tier: resolvedTier,
        valuation_status: val.valuation_status,
        band_metric: val.band_metric,
        is_ps: val.is_ps,
        is_pb: val.is_pb,
        current_pe: val.current_pe,
        current_ps: val.current_ps,
        multiple_label: val.multiple_label,
        fair_price: val.fair_price,
        upside_to_fair_pct: val.upside_to_fair_pct,
        pb_ratio: val.pb_ratio,
        dividend_yield: val.dividend_yield,
        added_at: "本機自選",
      };
    });
    return;
  }
  if (force) invalidate("/api/watchlist");
  const data = await cachedFetch("/api/watchlist", () => fetchJson("/api/watchlist", { force }), { force });
  if (unmounted) return;
  const items = data.items || [];
  if (!items.length) {
    watchlist.value = [];
    return;
  }
  const ids = items.map((x) => x.stock_id).join(",");
  try {
    const valLimit = Math.min(5000, Math.max(50, items.length));
    const valUrl = `/api/valuation?stock_ids=${encodeURIComponent(ids)}&limit=${valLimit}`;
    const val = await cachedFetch(valUrl, () => fetchJson(valUrl, { force }), { force });
    if (unmounted) return;
    const vMap = Object.fromEntries(
      (val.items || [])
        .filter((v) => v?.stock_id)
        .map((v) => [String(v.stock_id), v])
    );
    valuationMap.value = vMap;
    watchlist.value = items.map((x) => {
      const summary = extractValuationSummary(vMap[String(x.stock_id)]);
      return {
        ...x,
        valuation_tier: summary.tier,
        valuation_status: summary.valuation_status,
        band_metric: summary.band_metric,
        is_ps: summary.is_ps,
        is_pb: summary.is_pb,
        current_pe: summary.current_pe,
        current_ps: summary.current_ps,
        multiple_label: summary.multiple_label,
        fair_price: summary.fair_price,
        upside_to_fair_pct: summary.upside_to_fair_pct,
        pb_ratio: summary.pb_ratio,
        dividend_yield: summary.dividend_yield,
      };
    });
  } catch {
    if (unmounted) return;
    const emptyVal = extractValuationSummary(null);
    watchlist.value = items.map((x) => ({
      ...x,
      valuation_tier: x.valuation_tier || null,
      ...emptyVal,
    }));
  }
}

function tierClass(tier) {
  if (!tier || tier === "未知") return "muted";
  if (tier === "特價" || tier === "便宜") return "positive";
  if (tier === "昂貴" || tier === "瘋狂") return "negative";
  return "";
}

function chartLink(stockId) {
  return { path: "/chart", query: { stock_id: String(stockId || "") } };
}

function valuationLink(stockId) {
  return { path: "/valuation", query: { stock_id: String(stockId || "") } };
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
    localStorage.setItem(WATCHLIST_LEGACY_BACKUP_KEY, localStorage.getItem(WATCHLIST_STORAGE_KEY) || "[]");
    localStorage.removeItem(WATCHLIST_STORAGE_KEY);
    if (!unmounted) message.value = `已將舊版本機自選股匯入資料庫（${legacyIds.length} 檔）。`;
  } catch {
    // 保留舊資料，不中斷畫面
  }
}

async function initPage() {
  error.value = "";
  if (isStaticApiMode) {
    const [signalsRes, , manifestRes] = await Promise.allSettled([
      loadEntrySignals(),
      loadValuationSnapshotMap(),
      fetchStaticManifest(),
    ]);
    if (unmounted) return;
    if (signalsRes.status === "rejected") {
      error.value = signalsRes.reason?.message || "載入全市場建倉資料失敗";
    }
    if (manifestRes.status === "fulfilled" && manifestRes.value) {
      manifest.value = manifestRes.value;
    }
  }
  await migrateLegacyWatchlistIfNeeded();
  if (unmounted) return;
  await loadWatchlistFromApi(false);
  if (!unmounted && watchlist.value.length) {
    // 預熱估值表路由分塊，讓自選股點擊「估值」立即切換無延遲
    void import("./Valuation.vue").catch(() => {});
  }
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
  const stockId = normalizeWatchlistStockId(selectedItem?.stock_id || newStockId.value);
  if (!stockId) {
    error.value = "請先輸入股票代號。";
    return;
  }
  if (watchlist.value.some((x) => x.stock_id === stockId)) {
    error.value = `股票 ${stockId} 已在自選清單。`;
    return;
  }
  if (isStaticApiMode) {
    let signalsErr = null;
    const needSignals = !Object.keys(entrySignals.value).length;
    const needVal = !Object.keys(valuationMap.value).length;
    if (needSignals || needVal) {
      await Promise.all([
        needSignals ? loadEntrySignals().catch((e) => { signalsErr = e; }) : Promise.resolve(),
        needVal ? loadValuationSnapshotMap() : Promise.resolve(),
      ]);
      if (unmounted) return;
    }
    if (signalsErr && !Object.keys(entrySignals.value).length && !Object.keys(valuationMap.value).length) {
      error.value = signalsErr?.message || "載入全市場建倉資料失敗";
      return;
    }
    if (!entrySignals.value[stockId] && !valuationMap.value[stockId]) {
      error.value = `找不到 ${stockId} 的市場資料。`;
      return;
    }
    saveStaticWatchlist([...readLegacyWatchlist(), stockId]);
    await loadWatchlistFromApi(false);
    if (unmounted) return;
    newStockId.value = "";
    watchlistSearch.value?.reset();
    message.value = `已加入 ${stockId}（儲存在這台裝置）。`;
    return;
  }
  try {
    await fetchJson(`/api/watchlist/add?stock_id=${encodeURIComponent(stockId)}`, { method: "POST" });
    invalidate("/api/watchlist");
    await loadWatchlistFromApi(true);
    if (unmounted) return;
    newStockId.value = "";
    watchlistSearch.value?.reset();
    message.value = `已加入 ${stockId}。`;
  } catch (e) {
    if (!unmounted) error.value = e?.message || "加入失敗";
  }
}

async function removeStock(stockId) {
  error.value = "";
  message.value = "";
  if (isStaticApiMode) {
    saveStaticWatchlist(readLegacyWatchlist().filter((id) => id !== stockId));
    scanResult.value = scanResult.value.filter((r) => r.stock_id !== stockId);
    await loadWatchlistFromApi(false);
    if (!unmounted) message.value = `已移除 ${stockId}。`;
    return;
  }
  try {
    await fetchJson(`/api/watchlist/remove?stock_id=${encodeURIComponent(stockId)}`, { method: "POST" });
    invalidate("/api/watchlist");
    scanResult.value = scanResult.value.filter((r) => r.stock_id !== stockId);
    await loadWatchlistFromApi(true);
    if (!unmounted) message.value = `已移除 ${stockId}。`;
  } catch (e) {
    if (!unmounted) error.value = e?.message || "移除失敗";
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
      if (!Object.keys(valuationMap.value).length) tasks.push(loadValuationSnapshotMap());
      if (!manifest.value) {
        tasks.push(fetchStaticManifest().then((m) => { if (!unmounted && m) manifest.value = m; }));
      }
      if (tasks.length) await Promise.all(tasks);
      if (unmounted) return;
      scanAsOf.value = entrySignalsAsOf.value || "";
      scanResult.value = ids
        .split(",")
        .map((id) => entrySignals.value[id])
        .filter(Boolean)
        .map((row) => attachScanValuation(row, valuationMap.value[String(row.stock_id)]))
        .sort((a, b) => Number(b.setup_score || 0) - Number(a.setup_score || 0));
      message.value = `評估完成：${scanResult.value.length} 檔（基準日 ${entrySignalsAsOf.value || EM_DASH}）。`;
      return;
    }
    const scanLimit = Math.min(100, Math.max(50, watchlist.value.length));
    const data = await fetchJson(
      `/api/watchlist/build-candidates?stock_ids=${encodeURIComponent(ids)}&lookback_days=180&limit=${scanLimit}`
    );
    if (unmounted) return;
    scanAsOf.value = data.as_of || "";
    scanResult.value = (data.items || []).map((row) => (
      attachScanValuation(row, valuationMap.value[String(row.stock_id)])
    ));
    message.value = `掃描完成：${scanResult.value.length} 檔（基準日 ${data.as_of || EM_DASH}）。`;
  } catch (e) {
    if (!unmounted) {
      error.value = e?.message || "掃描失敗";
      scanResult.value = [];
    }
  } finally {
    if (!unmounted) scanLoading.value = false;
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

function rowBlockMeta(row) {
  return describeWatchlistBlock(row, watchlistDateContext.value);
}

function rowMarketViewMeta(row) {
  return describeMarketView(row?.strategy_validation?.market_view);
}

function hasExecutablePlan(row) {
  return isWatchlistPlanExecutable(row, watchlistDateContext.value);
}

function setupScoreClass(row) {
  const block = rowBlockMeta(row);
  if (block.code === "exit_alert" || block.code === "avoid_or_reduce") return "negative";
  if (!hasExecutablePlan(row) && !rowDateStatus(row).isHistorical) {
    return row.setup_score >= 78 ? "warn" : "muted";
  }
  return row.setup_score >= 78 ? "positive" : (row.setup_score >= 66 ? "warn" : "muted");
}

function actionToneClass(row) {
  if (rowDateStatus(row).isHistorical) return "warn";
  const block = rowBlockMeta(row);
  if (block.code === "exit_alert" || block.code === "avoid_or_reduce") return "negative";
  return "sub-meta";
}

function executionBlockReason(row) {
  return rowBlockMeta(row).detailReason;
}

function shortExecutionBlockReason(row) {
  return rowBlockMeta(row).shortReason;
}

function chaseLabel(value) {
  return ({ chase_allowed: "突破初段可追", pullback_only: "只等回檔", do_not_chase: "暫不追高" })[value] || "等待確認";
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
  min-width: 0;
}
.watchlist > .card {
  min-width: 0;
  max-width: 100%;
}
.subtitle {
  margin: 0.2rem 0 0;
  font-size: 0.85rem;
}
.feedback {
  margin: 0.5rem 0 0;
  font-size: 0.85rem;
}
.empty-hint {
  margin: 0.25rem 0 0;
  font-size: 0.88rem;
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
  font-size: 0.84rem;
  line-height: 1.48;
}
.historical-banner span {
  color: var(--text-2);
  font-size: 0.78rem;
}
.scan-table { min-width: 1040px; }
.list-table { min-width: 580px; }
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
  margin: 0.75rem 0 0;
}
.add-row :deep(.stock-search) {
  flex: 1 1 240px;
}
.add-row > button {
  flex: 0 0 auto;
  white-space: nowrap;
}
@media (max-width: 520px) {
  .add-row > button {
    width: 100%;
  }
}
.stock-cell .stock-link,
.stock-cell .sub-meta,
.stock-cell .tag-line,
.setup-cell strong,
.setup-cell span,
.validation-cell > *,
.valuation-cell > *,
.plan-cell > *,
.market-cell span,
.branch-cell strong,
.branch-cell span,
.judgement-cell > * { display: block; }
.stock-cell { min-width: 145px; }
.sub-meta { color: var(--muted); font-size: 0.78rem; line-height: 1.4; }
.tag-line { color: var(--text-2); font-size: 0.75rem; line-height: 1.35; }
.setup-cell { min-width: 84px; }
.setup-cell strong { font-size: 1.02rem; }
.validation-cell { min-width: 195px; }
.validation-cell .ui-pill { display: inline-flex; margin-bottom: 0.2rem; }
.validation-cell .family-name { color: var(--text-2); font-size: 0.8rem; font-weight: 600; line-height: 1.4; }
.validation-cell .mv-mini {
  display: inline-flex;
  align-items: center;
  margin-left: 0.3rem;
  padding: 0.05rem 0.35rem;
  border-radius: 4px;
  font-style: normal;
  font-size: 0.7rem;
  font-weight: 700;
  background: var(--panel);
  color: var(--muted);
}
.validation-cell .mv-mini.mv-bullish { background: var(--positive-weak); color: var(--positive); }
.validation-cell .mv-mini.mv-bearish { background: var(--negative-weak); color: var(--negative); }
.validation-cell .mv-mini.mv-quarantined { background: var(--warn-weak); color: var(--warn); }
.validation-cell small,
.valuation-cell small,
.plan-cell small,
.judgement-cell small { color: var(--muted); font-size: 0.76rem; line-height: 1.45; }
.tier-text { font-weight: 700; font-size: 0.86rem; }
.plan-cell { min-width: 185px; }
.plan-cell strong { font-size: 0.84rem; line-height: 1.4; }
.plan-cell span,
.judgement-cell span { font-size: 0.82rem; line-height: 1.45; white-space: normal; }
.market-cell { min-width: 96px; font-size: 0.82rem; line-height: 1.45; }
.branch-cell { min-width: 82px; }
.branch-cell strong { font-size: 0.9rem; }
.judgement-cell { min-width: 180px; max-width: 260px; }
.risk {
  white-space: normal;
  color: var(--negative);
  font-size: 0.78rem;
  margin-top: 0.15rem;
}
.ps-tag,
.pb-tag {
  display: inline-flex;
  align-items: center;
  border-radius: 6px;
  padding: 0.14rem 0.42rem;
  font-weight: 700;
  font-size: 0.74rem;
  white-space: nowrap;
}
.ps-tag {
  color: var(--warn);
  background: var(--warn-weak);
}
.pb-tag {
  color: var(--accent);
  background: var(--accent-weak);
}
.val-multiple-cell { white-space: nowrap; }
.val-upside-cell strong,
.val-upside-cell small { display: block; white-space: nowrap; }
.val-inline-link { text-decoration: none; }
.val-inline-link:hover { text-decoration: underline; }
.ops {
  display: flex;
  gap: 0.45rem 0.7rem;
  align-items: center;
  flex-wrap: wrap;
}
.ops a {
  color: var(--accent);
  text-decoration: none;
  font-size: 0.86rem;
  white-space: nowrap;
}
.ops a:hover { text-decoration: underline; }
.stock-link { color: var(--accent); text-decoration: none; font-weight: 600; }
.stock-link:hover { text-decoration: underline; }
button.danger {
  background: var(--negative);
  padding: 0.3rem 0.65rem;
  font-size: 0.8rem;
}
button.danger:hover {
  opacity: 0.85;
}
@media (max-width: 640px) {
  .list-table { min-width: 520px; }
  .list-table th,
  .list-table td { padding: 0.45rem 0.5rem; }
}
</style>
