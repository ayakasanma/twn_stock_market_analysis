<template>
  <div class="dashboard">
    <div class="card">
      <h2>全方位監控儀表板</h2>
      <div class="tools-row">
        <button :disabled="loading" @click="fetchData(true)">{{ loading ? "載入中…" : "重新載入" }}</button>
        <button v-if="!isStaticApiMode" :disabled="catchingUp" class="secondary" @click="catchUpLatest"
                title="抓取從資料庫最新日期 +1 到今天的 K 線（盤後 14:00 後使用）">
          {{ catchingUp ? "補抓中…" : "更新 K 線至今日" }}
        </button>
        <span v-if="catchUpMsg" class="muted">{{ catchUpMsg }}</span>
      </div>
      <p v-if="error" class="error">{{ error }}</p>
      <p v-else-if="asOf" class="muted">基準日：{{ asOf }}</p>
    </div>
    <template v-if="data">
      <div class="card">
        <h3>飆風向上股 (前20)</h3>
        <div v-if="data.rising_storm?.length" class="table-wrap">
          <table>
            <thead>
              <tr><th>代碼</th><th>名稱</th><th>成交量</th><th>主力 1/5/10</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in data.rising_storm" :key="r.stock_id">
                <td>{{ r.stock_id }}</td>
                <td><router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link></td>
                <td>{{ r.volume?.toLocaleString() }}</td>
                <td>{{ [r.main_1, r.main_5, r.main_10].filter(x => x != null).join(" / ") }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="muted">無資料</p>
      </div>
      <div class="card">
        <h3>高危險出貨股 (前20)</h3>
        <div v-if="data.high_risk?.length" class="table-wrap">
          <table>
            <thead>
              <tr><th>代碼</th><th>名稱</th><th>漲幅%</th><th>主力</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in data.high_risk" :key="r.stock_id">
                <td>{{ r.stock_id }}</td>
                <td><router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link></td>
                <td>{{ r.rise_pct?.toFixed(1) }}</td>
                <td>{{ [r.main_1, r.main_5, r.main_10].filter(x => x != null).join(" / ") }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="muted">無資料</p>
      </div>
      <div class="card">
        <h3>七因子多頭 (前15)</h3>
        <div v-if="data.seven_factors_top?.length" class="table-wrap">
          <table>
            <thead>
              <tr><th>代碼</th><th>名稱</th><th>多頭數</th><th>空頭數</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in data.seven_factors_top" :key="r.stock_id">
                <td>{{ r.stock_id }}</td>
                <td><router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link></td>
                <td class="positive">{{ r.count_bull }}</td>
                <td class="negative">{{ r.count_bear }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="muted">無資料</p>
      </div>
      <div class="card">
        <h3>隔日賣壓股</h3>
        <p class="muted small">訊號：當日漲幅≥4% + 爆量≥1.8× + 收高 / 法人過熱（至少 3/4）</p>
        <div v-if="data.next_day_pressure?.length" class="table-wrap">
          <table>
            <thead>
              <tr><th>代碼</th><th>名稱</th><th>漲幅%</th><th>量比</th><th>收盤位置</th><th>法人淨買(張)</th><th>訊號</th><th>分</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in data.next_day_pressure" :key="r.stock_id">
                <td>{{ r.stock_id }}</td>
                <td><router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link></td>
                <td class="positive">{{ r.rise_pct != null ? r.rise_pct.toFixed(2) : '-' }}</td>
                <td>{{ r.volume_ratio != null ? r.volume_ratio.toFixed(2) : '-' }}</td>
                <td>{{ r.close_ratio != null ? r.close_ratio.toFixed(2) : '-' }}</td>
                <td :class="r.net_buy > 0 ? 'positive' : (r.net_buy < 0 ? 'negative' : '')">{{ r.net_buy != null ? r.net_buy.toLocaleString() : '-' }}</td>
                <td>{{ r.top_trader_name }}</td>
                <td>{{ r.score }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="muted">尚無符合條件的標的</p>
      </div>
      <div class="card">
        <h3>波段主力佈局</h3>
        <p class="muted small">訊號：近 N 日法人累積淨買 + 收盤>MA20 + 量能穩定（低變動）</p>
        <div v-if="data.swing_main?.length" class="table-wrap">
          <table>
            <thead>
              <tr><th>代碼</th><th>名稱</th><th>法人{{ data.swing_main[0]?.lookback || 20 }}日淨買</th><th>離 MA20 %</th><th>量穩定度</th><th>集保週變化</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in data.swing_main" :key="r.stock_id">
                <td>{{ r.stock_id }}</td>
                <td><router-link :to="`/chart?stock_id=${r.stock_id}&auto=1`" class="stock-link">{{ r.name || r.stock_id }}</router-link></td>
                <td class="positive">{{ r.net_10d?.toLocaleString() }}</td>
                <td>{{ r.price_above_ma20_pct != null ? `${r.price_above_ma20_pct >= 0 ? '+' : ''}${r.price_above_ma20_pct.toFixed(2)}%` : '-' }}</td>
                <td>{{ r.volume_stability != null ? r.volume_stability.toFixed(2) : '-' }}</td>
                <td :class="r.custodian_change != null && r.custodian_change < 0 ? 'positive' : (r.custodian_change > 0 ? 'negative' : '')">
                  {{ r.custodian_change != null ? (r.custodian_change > 0 ? '+' : '') + r.custodian_change.toLocaleString() : '-' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="muted">尚無符合條件的標的</p>
      </div>
    </template>
  </div>
</template>

<script setup>
import { ref, shallowRef, onMounted } from "vue";
import { cachedFetch, fetchJson, invalidatePrefix, isStaticApiMode } from "../stores/apiCache";

const loading = ref(false);
const error = ref("");
const asOf = ref("");
const data = shallowRef(null);
const url = "/api/dashboard";

const catchingUp = ref(false);
const catchUpMsg = ref("");

async function catchUpLatest() {
  catchingUp.value = true;
  catchUpMsg.value = "正在從證交所公開 API 補抓 K 線與三大法人…";
  try {
    const r = await fetchJson("/api/data/catch-up-latest", { method: "POST" });
    if (r.status === "already_latest") {
      catchUpMsg.value = `資料庫已是最新（${r.latest_in_db}）`;
    } else if (r.status === "catched_up") {
      catchUpMsg.value = `補抓完成（TWSE/TPEX）：${r.latest_before} → ${r.latest_target}，K線 ${r.kline_upserted || 0} 筆、法人 ${r.institutional_upserted || 0} 筆，觸及 ${r.stocks_touched} 檔`;
      invalidatePrefix("/api/");
      await fetchData(true);
    } else {
      catchUpMsg.value = r.message || "完成";
    }
  } catch (e) {
    catchUpMsg.value = `補抓失敗：${e.message || e}`;
  } finally {
    catchingUp.value = false;
  }
}

async function fetchData(force = false) {
  loading.value = true;
  error.value = "";
  try {
    const json = await cachedFetch(url, () => fetchJson(url, { force }), { force });
    asOf.value = json.as_of;
    data.value = json;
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
  h3 { margin: 0 0 0.5rem 0; font-size: 1rem; }
  .small { font-size: 0.85rem; margin-top: -0.25rem; margin-bottom: 0.5rem; }
  .tools-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: .5rem; }
  .table-wrap { overflow-x: auto; max-width: 100%; -webkit-overflow-scrolling: touch; }
  .table-wrap table { min-width: 480px; }
</style>
