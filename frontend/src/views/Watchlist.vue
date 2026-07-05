<template>
  <div class="watchlist">
    <div class="card">
      <h2>自選股追蹤</h2>
      <p class="muted">
        可指定你要長期觀察的股票，並快速進入 K 線分析或執行分點歷史回補。
      </p>

      <form class="add-row" @submit.prevent="addStock">
        <input
          v-model.trim="newStockId"
          type="text"
          inputmode="numeric"
          placeholder="輸入股票代號（例如 2330）"
          maxlength="8"
        />
        <button type="submit">加入自選</button>
      </form>

      <div class="tools-row">
        <button :disabled="historyLoading || !watchlist.length" @click="backfillWatchlist">
          {{ historyLoading ? "回補中..." : "回補自選股近 3 個月分點" }}
        </button>
        <button :disabled="scanLoading || !watchlist.length" @click="scanBuildCandidates">
          {{ scanLoading ? "掃描中..." : "快速建倉掃描（權證小哥）" }}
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
      <p class="muted">依分點歷史（關鍵度、隔日沖率、勝率）+ 當日 K 線位置，輸出盤後補倉候選。</p>
      <table v-if="scanResult.length">
        <thead>
          <tr>
            <th>代碼</th>
            <th>名稱</th>
            <th>建倉分數</th>
            <th>建議</th>
            <th>盤後掛價</th>
            <th>停損</th>
            <th>當日漲跌%</th>
            <th>MA20乖離%</th>
            <th>精細族群</th>
            <th>熱門標籤</th>
            <th>分點關鍵度</th>
            <th>重點理由</th>
            <th>風險</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in scanResult" :key="r.stock_id">
            <td>{{ r.stock_id }}</td>
            <td>{{ r.name || "-" }}</td>
            <td :class="r.setup_score >= 78 ? 'positive' : (r.setup_score >= 66 ? 'warn' : 'muted')">
              {{ r.setup_score?.toFixed(1) }}
            </td>
            <td>{{ r.action }}</td>
            <td>{{ r.suggest_buy_range?.[0] }} ~ {{ r.suggest_buy_range?.[1] }}</td>
            <td>{{ r.suggest_stop_loss }}</td>
            <td>{{ r.day_chg_pct == null ? "-" : (r.day_chg_pct > 0 ? "+" : "") + r.day_chg_pct.toFixed(2) }}</td>
            <td>{{ r.ma20_gap_pct == null ? "-" : (r.ma20_gap_pct > 0 ? "+" : "") + r.ma20_gap_pct.toFixed(2) }}</td>
            <td>{{ r.precise_group || r.industry || "-" }}</td>
            <td class="reason">{{ (r.hot_tags && r.hot_tags.length) ? r.hot_tags.join(" / ") : "-" }}</td>
            <td>{{ r.key_branch?.key_score ?? "-" }}</td>
            <td class="reason">{{ (r.reasons || []).slice(0, 3).join("；") || "-" }}</td>
            <td class="risk">{{ (r.risk_flags || []).slice(0, 2).join("；") || "-" }}</td>
          </tr>
        </tbody>
      </table>
      <p v-else class="muted">尚未掃描，請先按「快速建倉掃描（權證小哥）」。</p>
    </div>

    <div class="card">
      <h2>追蹤清單（{{ watchlist.length }} 檔）</h2>
      <table v-if="watchlist.length">
        <thead>
          <tr>
            <th>股票代號</th>
            <th>股票名稱</th>
            <th>估值帶</th>
            <th>加入時間</th>
            <th>操作</th>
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
              <router-link :to="`/key-branch?tab=deep&stock_id=${item.stock_id}`">關鍵分點</router-link>
              <button class="danger" @click="removeStock(item.stock_id)">移除</button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="muted">目前沒有自選股，先加入你想追蹤的股票代號。</p>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from "vue";
import { cachedFetch, fetchJson } from "../stores/apiCache";

const WATCHLIST_KEY = "chip_strategy_watchlist_v1";
const WATCHLIST_LEGACY_BACKUP_KEY = "chip_strategy_watchlist_v1_migrated_backup";

const watchlist = ref([]);
const newStockId = ref("");
const error = ref("");
const message = ref("");
const historyLoading = ref(false);
const scanLoading = ref(false);
const scanResult = ref([]);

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

async function loadWatchlistFromApi() {
  const data = await cachedFetch("/api/watchlist", () => fetchJson("/api/watchlist"));
  const items = data.items || [];
  if (!items.length) {
    watchlist.value = [];
    return;
  }
  const ids = items.map((x) => x.stock_id).join(",");
  try {
    const valUrl = `/api/valuation?stock_ids=${encodeURIComponent(ids)}&limit=50`;
    const val = await cachedFetch(valUrl, () => fetchJson(valUrl));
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

async function migrateLegacyWatchlistIfNeeded() {
  const legacyIds = readLegacyWatchlist();
  if (!legacyIds.length) return;
  try {
    const ids = legacyIds.join(",");
    await fetchJson(`/api/watchlist/import?stock_ids=${encodeURIComponent(ids)}`, { method: "POST" });
    localStorage.setItem(WATCHLIST_LEGACY_BACKUP_KEY, localStorage.getItem(WATCHLIST_KEY) || "[]");
    localStorage.removeItem(WATCHLIST_KEY);
    message.value = `已將舊版本機自選股匯入資料庫（${legacyIds.length} 檔）。`;
  } catch {
    // 保留舊資料，不中斷畫面
  }
}

async function initPage() {
  error.value = "";
  await migrateLegacyWatchlistIfNeeded();
  await loadWatchlistFromApi();
}

async function addStock() {
  error.value = "";
  message.value = "";
  const stockId = normalizeStockId(newStockId.value);
  if (!stockId) {
    error.value = "請先輸入股票代號。";
    return;
  }
  if (watchlist.value.some((x) => x.stock_id === stockId)) {
    error.value = `股票 ${stockId} 已在自選清單。`;
    return;
  }
  try {
    await fetchJson(`/api/watchlist/add?stock_id=${encodeURIComponent(stockId)}`, { method: "POST" });
    await loadWatchlistFromApi();
    newStockId.value = "";
    message.value = `已加入 ${stockId}。`;
  } catch (e) {
    error.value = e?.message || "加入失敗";
  }
}

async function removeStock(stockId) {
  error.value = "";
  message.value = "";
  try {
    await fetchJson(`/api/watchlist/remove?stock_id=${encodeURIComponent(stockId)}`, { method: "POST" });
    await loadWatchlistFromApi();
    message.value = `已移除 ${stockId}。`;
  } catch (e) {
    error.value = e?.message || "移除失敗";
  }
}

async function clearAll() {
  error.value = "";
  message.value = "";
  try {
    await fetchJson("/api/watchlist/clear", { method: "POST" });
    watchlist.value = [];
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
    const r = await fetch(
      `/api/data/load-sinotrade-mainforce-history-bulk?months=3&stock_ids=${encodeURIComponent(ids)}`,
      { method: "POST" }
    );
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data?.detail || "歷史回補失敗");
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
    const r = await fetch(
      `/api/watchlist/build-candidates?stock_ids=${encodeURIComponent(ids)}&lookback_days=180&limit=50`
    );
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data?.detail || "掃描失敗");
    scanResult.value = data.items || [];
    message.value = `掃描完成：${scanResult.value.length} 檔候選（基準日 ${data.as_of || "-"}）。`;
  } catch (e) {
    error.value = e?.message || "掃描失敗";
    scanResult.value = [];
  } finally {
    scanLoading.value = false;
  }
}

function formatTime(ts) {
  try {
    return new Date(ts).toLocaleString("zh-TW", { hour12: false });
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
.add-row {
  display: flex;
  gap: 0.5rem;
  margin: 0.5rem 0 0.75rem 0;
}
.add-row input {
  flex: 1;
  background: #0d1117;
  border: 1px solid #30363d;
  color: #e6edf3;
  border-radius: 6px;
  padding: 0.5rem 0.6rem;
}
.tools-row {
  display: flex;
  gap: 0.5rem;
  flex-wrap: wrap;
}
.reason {
  max-width: 280px;
  white-space: normal;
  color: #8b949e;
  font-size: 0.83rem;
}
.risk {
  max-width: 220px;
  white-space: normal;
  color: #f85149;
  font-size: 0.82rem;
}
button.secondary {
  background: #30363d;
}
button.secondary:hover {
  background: #3b434c;
}
.ops {
  display: flex;
  gap: 0.75rem;
  align-items: center;
  flex-wrap: wrap;
}
.ops a {
  color: #58a6ff;
  text-decoration: none;
}
button.danger {
  background: #b62324;
  padding: 0.3rem 0.65rem;
  font-size: 0.82rem;
}
button.danger:hover {
  background: #d73636;
}
</style>
